using System.Globalization;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Npgsql;

// Observations from exactly one app login. No owner credentials or migration execution.
static class RegistryEvidence
{
    sealed record Inventory(int jobs, int results, string sha256);

    static string Utc() => DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.ffffff'Z'", CultureInfo.InvariantCulture);

    static string Digest(Stream stream)
    {
        using (stream) return Convert.ToHexStringLower(SHA256.HashData(stream));
    }

    static object Build()
    {
        var assembly = typeof(RegistryEvidence).Assembly;
        string Embedded(string file) => Digest(
            assembly.GetManifestResourceStream(file) ?? throw new InvalidDataException());
        var revision = assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>()
            ?.InformationalVersion.Split('+').Last();
        return new
        {
            commit = revision is { Length: 40 } && revision.All(char.IsAsciiHexDigitLower) ? revision : null,
            assemblySha256 = Digest(File.OpenRead(assembly.Location)),
            accessSha256 = Embedded("registry-access.sql"),
            structureSha256 = Embedded("registry-schema.sql"),
            migrationSha256 = Embedded("schema.sql")
        };
    }

    public static async Task<int> Run(NpgsqlConnectionStringBuilder config, string operation)
    {
        try
        {
            var database = config.Database;
            var test = database == "strategylab_test";
            var before = operation == "before";
            var drill = operation == "drill";
            if (database is not ("strategylab_dev" or "strategylab_test") ||
                (operation != "check" && !(test && (before || drill))) ||
                config.Username != database + "_app" || config.Host != "127.0.0.1" || config.Port != 5433)
                throw new InvalidDataException();

            var build = Build();
            string input = "", expected = "", archiveHash = "";
            if (drill)
            {
                using var bytes = new MemoryStream();
                await Console.OpenStandardInput().CopyToAsync(bytes);
                var raw = bytes.ToArray();
                archiveHash = Convert.ToHexStringLower(SHA256.HashData(raw));
                input = new UTF8Encoding(false, true).GetString(raw);
                expected = RegistryCopy.Prepare(input);
            }

            var startedUtc = Utc();
            await using var db = new NpgsqlConnection(config.ConnectionString);
            await db.OpenAsync();
            await using var tx = await db.BeginTransactionAsync();
            async Task Execute(string sql)
            {
                await using var command = new NpgsqlCommand(sql, db, tx);
                await command.ExecuteNonQueryAsync();
            }
            async Task<T> Read<T>(string sql) where T : class
            {
                await using var command = new NpgsqlCommand(sql, db, tx);
                var text = await command.ExecuteScalarAsync() as string ?? throw new InvalidDataException();
                return JsonSerializer.Deserialize<T>(text) ?? throw new InvalidDataException();
            }

            await Execute(drill ? "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" :
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY");
            await Execute("SET LOCAL TIME ZONE 'UTC'");
            // A baseline may predate a schema fix. Only that operation permits
            // read-only table grants and skips the current structure check.
            var access = await RegistryAccess.Check(db, database, requireWrites: !before,
                requireTemp: test && !before, transaction: tx);
            if (access != RegistryAccess.Success)
            {
                Console.Error.WriteLine(access);
                return 3;
            }
            var ids = await Read<uint[]>("""
                SELECT json_build_array(current_setting('server_version_num')::integer,
                    (SELECT oid::bigint FROM pg_catalog.pg_database WHERE datname = 'strategylab_dev'),
                    (SELECT oid::bigint FROM pg_catalog.pg_database WHERE datname = 'strategylab_test'),
                    (SELECT oid::bigint FROM pg_catalog.pg_roles WHERE rolname = 'strategylab_dev_app'),
                    (SELECT oid::bigint FROM pg_catalog.pg_roles WHERE rolname = 'strategylab_test_app'))::text
                """);
            if (ids.Length != 5 || ids[0] is < 170000 or >= 180000 || ids.Contains(0u) ||
                ids[1] == ids[2] || ids[3] == ids[4]) throw new InvalidDataException();
            Inventory? permanent = null, restored = null;
            if (test)
            {
                // Fail if RLS would filter the snapshot. Only counts and one
                // digest of the permanent rows leave the server.
                await Execute("SET LOCAL row_security = off");
                permanent = await Read<Inventory>($"""
                    WITH state(doc) AS MATERIALIZED ({RegistryCopy.Snapshot(false, canonical: true)})
                    SELECT json_build_object('jobs', jsonb_array_length(doc -> 'jobs'),
                        'results', jsonb_array_length(doc -> 'results'),
                        'sha256', encode(sha256(convert_to(doc::text, 'UTF8')), 'hex'))::text FROM state
                    """);
                if (permanent.jobs < 0 || permanent.results < 0 || permanent.sha256 is not { Length: 64 }
                    || !permanent.sha256.All(char.IsAsciiHexDigitLower)) throw new InvalidDataException();
            }
            if (drill)
            {
                var inserted = await RegistryCopy.Drill(db, tx, input, expected);
                restored = new(inserted.jobs, inserted.results, archiveHash);
            }
            await tx.RollbackAsync();
            Console.Write(JsonSerializer.Serialize(new
            {
                schema = "registry-evidence-v1", operation,
                status = before ? "BASELINE_READ" : drill ? "ROLLED_BACK" : RegistryAccess.Success,
                database, login = config.Username, serverVersionNum = ids[0],
                oids = new { dev = ids[1], test = ids[2], devLogin = ids[3], testLogin = ids[4] },
                startedUtc, finishedUtc = Utc(), build, permanent, restored
            }));
            return 0;
        }
        catch (Exception)
        {
            // Never propagate connection details, row values or driver diagnostics.
            Console.Error.WriteLine("REGISTRY_EVIDENCE_FAILED");
            return 3;
        }
    }
}
