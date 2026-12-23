using System.Text.Json;
using Npgsql;

static class RegistryCopy
{
    // One statement gives both tables the same snapshot. No SQL comes from the archive.
    static string Snapshot(bool drill)
    {
        var prefix = drill ? "pg_temp" : "public";
        return $"""
            SELECT jsonb_build_object('schema', 1,
                'results', coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY fingerprint)
                    FROM {prefix}.search_result r), '[]'::jsonb),
                'jobs', coalesce((SELECT jsonb_agg(to_jsonb(j) ORDER BY id)
                    FROM {prefix}.search_job j), '[]'::jsonb))
            """;
    }

    static void CheckArchive(JsonElement root)
    {
        // jsonb normalizes numeric spellings. Validate the original tokens first.
        if (root.ValueKind != JsonValueKind.Object ||
            !root.TryGetProperty("schema", out var schema) || schema.GetRawText() != "1" ||
            !root.TryGetProperty("jobs", out var jobs) || jobs.ValueKind != JsonValueKind.Array)
            throw new JsonException();
        foreach (var job in jobs.EnumerateArray())
        {
            if (job.ValueKind != JsonValueKind.Object ||
                !job.TryGetProperty("spec", out var spec) || spec.ValueKind != JsonValueKind.Object)
                throw new JsonException();
            foreach (var field in new[] { "min", "max", "step" })
                if (!spec.TryGetProperty(field, out var value) ||
                    value.ValueKind != JsonValueKind.Number || !value.TryGetInt32(out _))
                    throw new JsonException();
        }
    }

    public static async Task<int> Run(NpgsqlConnectionStringBuilder config, bool drill)
    {
        try
        {
            string database = drill ? "strategylab_test" : "strategylab_dev";
            if (config.Database != database || config.Username != database + "_app" ||
                config.Host != "127.0.0.1" || config.Port != 5433)
                throw new InvalidDataException();
            var data = drill ? await Console.In.ReadToEndAsync() : "";
            if (drill)
            {
                using var document = JsonDocument.Parse(data, new JsonDocumentOptions { AllowDuplicateProperties = false });
                CheckArchive(document.RootElement);
            }
            await using var db = new NpgsqlConnection(config.ConnectionString);
            await db.OpenAsync();
            await using var tx = await db.BeginTransactionAsync();
            async Task Execute(string sql)
            {
                await using var cmd = new NpgsqlCommand(sql, db, tx);
                await cmd.ExecuteNonQueryAsync();
            }
            if (!drill) await Execute("SET TRANSACTION READ ONLY");
            await Execute("SET LOCAL TIME ZONE 'UTC'");
            await using var guard = new NpgsqlCommand("""
                SELECT current_database()=$1 AND current_user=$2
                   AND host(inet_server_addr())='127.0.0.1' AND inet_server_port()=5433
                   AND current_setting('server_version_num')::integer BETWEEN 170000 AND 179999
                   AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
                FROM pg_catalog.pg_roles WHERE rolname=current_user
                """, db, tx);
            guard.Parameters.AddWithValue(database);
            guard.Parameters.AddWithValue(database + "_app");
            if (await guard.ExecuteScalarAsync() is not true)
                throw new InvalidDataException();

            if (!drill)
            {
                await using var export = new NpgsqlCommand(Snapshot(false) + "::text", db, tx);
                var result = (string?)await export.ExecuteScalarAsync() ?? throw new InvalidDataException();
                await tx.RollbackAsync();
                Console.Write(result);
                return 0;
            }

            // Session-local clones. LIKE does not copy foreign keys.
            await Execute("""
                CREATE TEMP TABLE search_result (LIKE public.search_result INCLUDING ALL) ON COMMIT DROP;
                CREATE TEMP TABLE search_job (LIKE public.search_job INCLUDING ALL) ON COMMIT DROP;
                ALTER TABLE pg_temp.search_job ADD FOREIGN KEY (fingerprint)
                    REFERENCES pg_temp.search_result(fingerprint)
                """);
            foreach (var (table, key) in new[] { ("search_result", "results"), ("search_job", "jobs") })
            {
                await using var insert = new NpgsqlCommand($"""
                    INSERT INTO pg_temp.{table}
                    SELECT * FROM jsonb_populate_recordset(NULL::pg_temp.{table}, $1::jsonb -> '{key}')
                    """, db, tx);
                insert.Parameters.AddWithValue(data);
                if (await insert.ExecuteNonQueryAsync() < 1) throw new InvalidDataException();
            }
            await using var compare = new NpgsqlCommand(Snapshot(true) + " = $1::jsonb", db, tx);
            compare.Parameters.AddWithValue(data);
            if (await compare.ExecuteScalarAsync() is not true)
                throw new InvalidDataException();
            await tx.RollbackAsync();
            Console.Write("ROLLED_BACK");
            return 0;
        }
        catch (JsonException)
        {
            Console.Error.WriteLine("REGISTRY_SCHEMA");
            return 3;
        }
        catch (Exception ex) when (ex is NpgsqlException or IOException or InvalidDataException
                                   or InvalidOperationException or TimeoutException)
        {
            Console.Error.WriteLine("REGISTRY_COPY_FAILED");
            return 3;
        }
    }
}
