using Npgsql;
using System.Text.Json;

record Work(Guid Id, Guid Lease, string Spec, string Dataset);

sealed class Registry(NpgsqlDataSource pool, QueueGate gate)
{
    NpgsqlCommand Query(string sql, params object[] values)
    {
        var cmd = pool.CreateCommand(sql);
        foreach (var arg in values) cmd.Parameters.AddWithValue(arg);
        return cmd;
    }
    public async Task<string> Verify(string database, bool requireTemp)
    {
        try
        {
            await using var db = await pool.OpenConnectionAsync();
            return await RegistryAccess.Check(db, database, requireWrites: true, requireTemp: requireTemp);
        }
        catch (Exception ex) when (ex is NpgsqlException or IOException or TimeoutException or InvalidOperationException)
        {
            return "REGISTRY_UNAVAILABLE";
        }
    }
    public Task<List<RunInfo>> List() => ReadJobs(null);
    public async Task<RunInfo?> Find(Guid id) => (await ReadJobs(id)).SingleOrDefault();

    async Task<List<RunInfo>> ReadJobs(Guid? id)
    {
        const string fields = """
            select j.id,j.state,j.spec::text,j.created_at,j.updated_at,j.progress,j.attempts,
                   j.error,j.dataset,r.variants,r.digest,r.fingerprint
            from search_job j left join search_result r using (fingerprint)
            """;
        await using var cmd = id.HasValue
            ? Query(fields + " where j.id=$1", id.Value)
            : Query(fields + " order by j.created_at desc limit 100");
        await using var reader = await cmd.ExecuteReaderAsync();
        var rows = new List<RunInfo>();
        while (await reader.ReadAsync())
            rows.Add(new RunInfo(reader.GetGuid(0), reader.GetString(1),
                JsonSerializer.Deserialize<JsonElement>(reader.GetString(2)),
                reader.GetDateTime(3), reader.GetDateTime(4), reader.GetInt32(5), reader.GetInt32(6),
                reader.IsDBNull(7) ? null : reader.GetString(7), reader.GetString(8),
                reader.IsDBNull(9) ? 0 : reader.GetInt32(9), reader.IsDBNull(10) ? null : reader.GetString(10),
                reader.IsDBNull(11) ? null : reader.GetString(11)));
        return rows;
    }
    public async Task<bool> Enqueue(Request request, string dataset, Action<DateTime>? onCreated = null)
    {
        using var admission = await gate.Enter();
        if (admission.Length != 0) return false;
        var json = JsonSerializer.Serialize(request.Spec, JsonSerializerOptions.Web);
        await using var add = Query("""
            insert into search_job(id,spec,dataset) values ($1,$2::jsonb,$3)
            on conflict do nothing returning created_at
            """, request.Id, json, dataset);
        if (await add.ExecuteScalarAsync() is DateTime created)
        {
            onCreated?.Invoke(created);
            return true;
        }
        await using var check = Query("select spec=$2::jsonb from search_job where id=$1", request.Id, json);
        return await check.ExecuteScalarAsync() is true;
    }
    public async Task<bool> Cancel(Guid id)
    {
        await using var cmd = Query("""
            update search_job set state='cancelled',updated_at=now(),lease=null
            where id=$1 and state in ('queued','running')
            """, id);
        return await cmd.ExecuteNonQueryAsync() == 1;
    }
    public async Task<string?> State(Guid id)
    {
        await using var query = Query("select state from search_job where id=$1", id);
        return await query.ExecuteScalarAsync() as string;
    }

    // A silent peer can delay cancellation during connection negotiation. Bound only
    // acquisition here. No SQL or transaction can outlive the caller through this path.
    async Task<NpgsqlConnection> OpenForAttempt(CancellationToken cancellation)
    {
        cancellation.ThrowIfCancellationRequested();
        var opening = pool.OpenConnectionAsync(cancellation).AsTask();
        try { return await opening.WaitAsync(cancellation); }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested)
        {
            // The caller never received ownership, even if opening won a race with cancellation.
            _ = ReleaseLateConnection(opening);
            throw;
        }
    }

    static async Task ReleaseLateConnection(Task<NpgsqlConnection> opening)
    {
        try { await using var unused = await opening; }
        catch (Exception) { /* Observe any late connection error after the attempt was cancelled. */ }
    }

    public async Task<string[]> Previous(Storage storage, string day, CancellationToken cancellation)
    {
        await using var db = await OpenForAttempt(cancellation);
        await using var query = new NpgsqlCommand("""
            select distinct r.digest from search_job j join search_result r using (fingerprint)
            where j.state='completed' and j.spec->>'mode'='research' and j.spec->>'day'<$1
            """, db);
        query.Parameters.AddWithValue(day);
        await using var reader = await query.ExecuteReaderAsync(cancellation);
        var keys = new HashSet<string>(StringComparer.Ordinal);
        while (await reader.ReadAsync(cancellation))
        {
            cancellation.ThrowIfCancellationRequested();
            using var doc = JsonDocument.Parse(storage.Summary(reader.GetString(0)));
            foreach (var row in doc.RootElement.GetProperty("rows").EnumerateArray())
                keys.Add(row.GetProperty("id").GetString()!);
        }
        return keys.Order(StringComparer.Ordinal).ToArray();
    }
    public async Task<string?> Digest(Guid id)
    {
        await using var cmd = Query("""
            select r.digest from search_job j join search_result r using (fingerprint)
            where j.id=$1 and j.state='completed'
            """, id);
        return await cmd.ExecuteScalarAsync() as string;
    }
    public async Task<Work?> Claim()
    {
        using var admission = await gate.Enter();
        if (admission.Length != 0) return null;
        await using var recover = Query("""
            update search_job set state=case when attempts>=3 then 'failed' else 'queued' end,
            updated_at=now(),lease=null,error=case when attempts>=3 then 'INTERRUPTED' end
            where state='running' and updated_at<now()-interval '30 seconds'
            """);
        await recover.ExecuteNonQueryAsync();
        var lease = Guid.NewGuid();
        await using var cmd = Query("""
            update search_job set state='running',lease=$1,attempts=attempts+1,progress=1,updated_at=now()
            where state='queued' returning id,spec::text,dataset
            """, lease);
        await using var r = await cmd.ExecuteReaderAsync();
        return await r.ReadAsync() ? new Work(r.GetGuid(0), lease, r.GetString(1), r.GetString(2)) : null;
    }
    public async Task<bool> Pulse(Work job, int progress, CancellationToken cancellation)
    {
        await using var cmd = Query("""
            update search_job set progress=$3,updated_at=now() where id=$1 and lease=$2 and state='running'
            """, job.Id, job.Lease, progress);
        return await cmd.ExecuteNonQueryAsync(cancellation) == 1;
    }
    public async Task Fail(Work job, string code, CancellationToken cancellation)
    {
        await using var cmd = Query("""
            update search_job set state='failed',updated_at=now(),error=$3,lease=null
            where id=$1 and lease=$2 and state='running'
            """, job.Id, job.Lease, code);
        await cmd.ExecuteNonQueryAsync(cancellation);
    }
    public async Task Complete(Work job, string fingerprint, string digest, int count, CancellationToken cancellation)
    {
        await using var db = await OpenForAttempt(cancellation);
        await using var tx = await db.BeginTransactionAsync(cancellation);
        await using var result = new NpgsqlCommand("""
            insert into search_result(fingerprint,digest,variants) values ($1,$2,$3) on conflict do nothing
            """, db, tx);
        result.Parameters.AddWithValue(fingerprint);
        result.Parameters.AddWithValue(digest);
        result.Parameters.AddWithValue(count);
        await result.ExecuteNonQueryAsync(cancellation);
        await using var finish = new NpgsqlCommand("""
            update search_job set state='completed',fingerprint=$3,progress=100,updated_at=now(),lease=null
            where id=$1 and lease=$2 and state='running'
            and exists(select 1 from search_result where fingerprint=$3 and digest=$4 and variants=$5)
            """, db, tx);
        foreach (var value in new object[] { job.Id, job.Lease, fingerprint, digest, count })
            finish.Parameters.AddWithValue(value);
        if (await finish.ExecuteNonQueryAsync(cancellation) != 1) throw new InvalidDataException();
        // After COMMIT is sent, cancellation cannot establish whether the write took effect.
        cancellation.ThrowIfCancellationRequested();
        await tx.CommitAsync(CancellationToken.None);
    }
}
