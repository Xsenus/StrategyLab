using Npgsql;
using System.Text.Json;

record Work(Guid Id, Guid Lease, string Spec, string Dataset);

sealed class Registry(NpgsqlDataSource pool, QueueGate gate)
{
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
    const string Fields = """
        select j.id,j.state,j.spec::text,j.created_at,j.updated_at,j.progress,j.attempts,
               j.error,j.dataset,r.variants,r.digest,r.fingerprint
        from search_job j left join search_result r using (fingerprint)
        """;

    static RunInfo ReadRun(System.Data.Common.DbDataReader reader) =>
        new RunInfo(reader.GetGuid(0), reader.GetString(1),
            JsonSerializer.Deserialize<JsonElement>(reader.GetString(2)),
            reader.GetDateTime(3), reader.GetDateTime(4), reader.GetInt32(5), reader.GetInt32(6),
            reader.IsDBNull(7) ? null : reader.GetString(7), reader.GetString(8),
            reader.IsDBNull(9) ? 0 : reader.GetInt32(9), reader.IsDBNull(10) ? null : reader.GetString(10),
            reader.IsDBNull(11) ? null : reader.GetString(11));

    public Task<List<RunInfo>> List() => ReadJobs(null);
    public async Task<RunInfo?> Find(Guid id, CancellationToken token = default) =>
        (await ReadJobs(id, token)).SingleOrDefault();

    async Task<List<RunInfo>> ReadJobs(Guid? id, CancellationToken token = default)
    {
        await using var db = await OpenForAttempt(token);
        var filter = id.HasValue ? " where j.id=$1" : " order by j.created_at desc limit 100";
        await using var cmd = new NpgsqlCommand(Fields + filter, db);
        if (id.HasValue) cmd.Parameters.AddWithValue(id.Value);
        await using var reader = await cmd.ExecuteReaderAsync(token);
        var rows = new List<RunInfo>();
        while (await reader.ReadAsync(token))
            rows.Add(ReadRun(reader));
        return rows;
    }

    public async Task<bool> Enqueue(Request request, string dataset, Action<DateTime>? onCreated = null,
                                    CancellationToken token = default)
    {
        using var admission = await gate.Enter(token);
        if (admission.Length != 0) return false;
        var json = JsonSerializer.Serialize(request.Spec, JsonSerializerOptions.Web);
        await using var db = await OpenForAttempt(token);
        await using var tx = await db.BeginTransactionAsync(token);
        await using var add = new NpgsqlCommand("""
            insert into search_job(id,spec,dataset) values ($1,$2::jsonb,$3)
            on conflict do nothing returning created_at
            """, db, tx);
        add.Parameters.AddWithValue(request.Id);
        add.Parameters.AddWithValue(json);
        add.Parameters.AddWithValue(dataset);
        if (await add.ExecuteScalarAsync(token) is DateTime created)
        {
            // Keep the gate until the write settles. Record even a late commit
            // so that a retry never attributes this job to a different launch.
            token.ThrowIfCancellationRequested();
            await tx.CommitAsync(CancellationToken.None);
            onCreated?.Invoke(created);
            return true;
        }
        await using var check = new NpgsqlCommand("select spec=$2::jsonb from search_job where id=$1", db, tx);
        check.Parameters.AddWithValue(request.Id);
        check.Parameters.AddWithValue(json);
        return await check.ExecuteScalarAsync(token) is true;
    }
    public async Task<bool> Cancel(Guid id)
    {
        await using var cmd = pool.CreateCommand("""
            update search_job set state='cancelled',updated_at=clock_timestamp(),lease=null
            where id=$1 and state in ('queued','running')
            """);
        cmd.Parameters.AddWithValue(id);
        return await cmd.ExecuteNonQueryAsync() == 1;
    }
    public async Task<string?> State(Guid id, CancellationToken token = default)
    {
        await using var db = await OpenForAttempt(token);
        await using var query = new NpgsqlCommand("select state from search_job where id=$1", db);
        query.Parameters.AddWithValue(id);
        return await query.ExecuteScalarAsync(token) as string;
    }

    // A silent peer can delay cancellation during connection negotiation. Bound only
    // acquisition here. No SQL or transaction can outlive the caller through this path.
    async Task<NpgsqlConnection> OpenForAttempt(CancellationToken cancellation)
    {
        cancellation.ThrowIfCancellationRequested();
        var opening = pool.OpenConnectionAsync(cancellation).AsTask();
        try
        {
            var connection = await opening.WaitAsync(cancellation);
            // WaitAsync can return an already completed task even if the
            // deadline expired during checkout. Do not start a command then.
            cancellation.ThrowIfCancellationRequested();
            return connection;
        }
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
        // A damaged last passport can lack both mode and day. Do not select
        // by either field, or drop an orphaned job with an inner join.
        var runs = new List<RunInfo>();
        await using (var db = await OpenForAttempt(cancellation))
        await using (var query = new NpgsqlCommand(Fields + " where j.state='completed'", db))
        await using (var reader = await query.ExecuteReaderAsync(cancellation))
        {
            while (await reader.ReadAsync(cancellation)) runs.Add(ReadRun(reader));
        }
        // Release the connection before opening files or renewing the lease.
        return ReportFiles.Previous(storage, runs, day, cancellation);
    }

    // now() is the start of the transaction. A result insert can wait until
    // the lease expires, so check the database clock at the guarded update.
    // Exactly 30 seconds still belongs to the original worker.
    const string ActiveLease = """
        where id=$1 and lease=$2 and state='running'
        and updated_at>=clock_timestamp()-interval '30 seconds'
        """;

    public async Task<Work?> Claim(CancellationToken token)
    {
        using var admission = await gate.Enter(token);
        if (admission.Length != 0) return null;
        await using var db = await OpenForAttempt(token);
        await using var tx = await db.BeginTransactionAsync(token);
        await using var recover = new NpgsqlCommand("""
            update search_job set state=case when attempts>=3 then 'failed' else 'queued' end,
            updated_at=clock_timestamp(),lease=null,error=case when attempts>=3 then 'INTERRUPTED' end
            where state='running' and updated_at<clock_timestamp()-interval '30 seconds'
            """, db, tx);
        await recover.ExecuteNonQueryAsync(token);
        var lease = Guid.NewGuid();
        await using var cmd = new NpgsqlCommand("""
            update search_job set state='running',lease=$1,attempts=attempts+1,progress=1,updated_at=clock_timestamp()
            where state='queued' returning id,spec::text,dataset
            """, db, tx);
        cmd.Parameters.AddWithValue(lease);
        Work? job;
        await using (var reader = await cmd.ExecuteReaderAsync(token))
            job = await reader.ReadAsync(token) ? new Work(reader.GetGuid(0), lease, reader.GetString(1), reader.GetString(2)) : null;
        // Recovery and claim are one decision, including recovery to failed
        // without a new lease. Never detach a pending write from the gate.
        token.ThrowIfCancellationRequested();
        await tx.CommitAsync(CancellationToken.None);
        return job;
    }
    async Task<int> UpdateAttempt(Work job, string sql, object value, CancellationToken cancellation)
    {
        // Acquire separately: an implicit open in ExecuteNonQueryAsync can
        // still be negotiating the connection after the caller cancelled.
        await using var db = await OpenForAttempt(cancellation);
        await using var cmd = new NpgsqlCommand(sql, db);
        cmd.Parameters.AddWithValue(job.Id);
        cmd.Parameters.AddWithValue(job.Lease);
        cmd.Parameters.AddWithValue(value);
        return await cmd.ExecuteNonQueryAsync(cancellation);
    }

    public async Task<bool> Pulse(Work job, int progress, CancellationToken cancellation) =>
        await UpdateAttempt(job, $"""
            update search_job set progress=$3,updated_at=clock_timestamp()
            {ActiveLease}
            """, progress, cancellation) == 1;

    public async Task Fail(Work job, string code, CancellationToken cancellation)
    {
        await UpdateAttempt(job, $"""
            update search_job set state='failed',updated_at=clock_timestamp(),error=$3,lease=null
            {ActiveLease}
            """, code, cancellation);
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
        await using var finish = new NpgsqlCommand($"""
            update search_job set state='completed',fingerprint=$3,progress=100,updated_at=clock_timestamp(),lease=null
            {ActiveLease}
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
