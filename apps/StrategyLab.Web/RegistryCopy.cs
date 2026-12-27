using System.Text.Json;
using Npgsql;

static class RegistryCopy
{
    // One statement gives both tables the same snapshot. No SQL comes from the archive.
    internal static string Snapshot(bool drill, bool canonical = false)
    {
        var prefix = drill ? "pg_temp" : "public";
        var resultOrder = drill || canonical ? "fingerprint COLLATE \"C\"" : "fingerprint";
        return $"""
            SELECT jsonb_build_object('schema', 1,
                'results', coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY {resultOrder})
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

    internal static string Prepare(string data)
    {
        using var document = JsonDocument.Parse(data, new JsonDocumentOptions { AllowDuplicateProperties = false });
        CheckArchive(document.RootElement);
        return RegistryComparison.Ordered(document.RootElement);
    }

    internal static async Task<(int jobs, int results)> Drill(
        NpgsqlConnection db, NpgsqlTransaction tx, string data, string expected)
    {
        // Session-local clones. LIKE does not copy foreign keys.
        await using (var create = new NpgsqlCommand("""
            CREATE TEMP TABLE search_result (LIKE public.search_result INCLUDING ALL) ON COMMIT DROP;
            CREATE TEMP TABLE search_job (LIKE public.search_job INCLUDING ALL) ON COMMIT DROP;
            ALTER TABLE pg_temp.search_job ADD FOREIGN KEY (fingerprint)
                REFERENCES pg_temp.search_result(fingerprint)
            """, db, tx))
            await create.ExecuteNonQueryAsync();
        var inserted = new Dictionary<string, int>();
        foreach (var (table, key) in new[] { ("search_result", "results"), ("search_job", "jobs") })
        {
            await using var insert = new NpgsqlCommand($"""
                INSERT INTO pg_temp.{table}
                SELECT * FROM jsonb_populate_recordset(NULL::pg_temp.{table}, $1::jsonb -> '{key}')
                """, db, tx);
            insert.Parameters.AddWithValue(data);
            inserted[key] = await insert.ExecuteNonQueryAsync();
            if (inserted[key] < 1) throw new InvalidDataException();
        }
        await using var compare = new NpgsqlCommand(Snapshot(true) + " = $1::jsonb", db, tx);
        compare.Parameters.AddWithValue(expected);
        if (await compare.ExecuteScalarAsync() is not true)
            throw new InvalidDataException();
        return (inserted["jobs"], inserted["results"]);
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
            var expected = drill ? Prepare(data) : "";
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
            var access = await RegistryAccess.Check(db, database,
                requireWrites: false, requireTemp: drill, transaction: tx);
            if (access != RegistryAccess.Success)
            {
                Console.Error.WriteLine(access);
                return 3;
            }

            if (!drill)
            {
                // Like pg_dump, fail if a policy would filter the snapshot, even
                // if enabled after the preflight. This grants no bypass privilege.
                await Execute("SET LOCAL row_security = off");
                await using var export = new NpgsqlCommand(Snapshot(false) + "::text", db, tx);
                var result = (string?)await export.ExecuteScalarAsync() ?? throw new InvalidDataException();
                await tx.RollbackAsync();
                Console.Write(result);
                return 0;
            }

            await Drill(db, tx, data, expected);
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
