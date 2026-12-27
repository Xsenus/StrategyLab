// A deterministic in-memory Npgsql surface. No connection string, sockets or database.
using System.Text.Json;
namespace Npgsql;

static class Probe
{
    public static Task<int> Main(string[] args)
    {
        if (args is not ["--registry-evidence", var action]) return Task.FromResult(2);
        var config = new NpgsqlConnectionStringBuilder(Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE")!,
            action, Environment.GetEnvironmentVariable("STRATEGYLAB_PASSWORD")!);
        return RegistryEvidence.Run(config, action);
    }
}

sealed class NpgsqlException : Exception;

sealed record NpgsqlConnectionStringBuilder(string Database, string Action, string Scenario)
{
    public string Host => "127.0.0.1";
    public int Port => 5433;
    public string Username => Database + "_app";
    public NpgsqlConnectionStringBuilder ConnectionString => this;
}

sealed class NpgsqlConnection(NpgsqlConnectionStringBuilder config) : IAsyncDisposable
{
    public NpgsqlConnectionStringBuilder Config => config;
    public NpgsqlTransaction Transaction { get; } = new(config);
    public Task OpenAsync() => Task.CompletedTask;
    public Task<NpgsqlTransaction> BeginTransactionAsync() => Task.FromResult(Transaction);
    public ValueTask DisposeAsync() => ValueTask.CompletedTask;
}

sealed class NpgsqlTransaction(NpgsqlConnectionStringBuilder config) : IAsyncDisposable
{
    readonly Queue<string> expected = new((config.Action switch
    {
        "before" => "readonly utc access identity rls permanent",
        "check" when config.Database == "strategylab_dev" => "readonly utc access schema identity",
        "check" => "readonly utc access schema identity rls permanent",
        "drill" => "transaction utc access schema identity rls permanent clone results jobs compare",
        _ => throw new Exception()
    }).Split(' '));

    public void Step(string step)
    {
        if (expected.Dequeue() != step) throw new Exception(step);
    }

    public Task RollbackAsync()
    {
        if (expected.Count != 0 || config.Scenario == "bad-rollback") throw new NpgsqlException();
        return Task.CompletedTask;
    }
    public ValueTask DisposeAsync() => ValueTask.CompletedTask;
}

sealed class NpgsqlCommand(string sql, NpgsqlConnection db, NpgsqlTransaction? transaction) : IAsyncDisposable
{
    readonly NpgsqlTransaction tx = transaction == db.Transaction ? transaction : throw new Exception();
    readonly List<object> values = [];
    public NpgsqlCommand Parameters => this;
    public void AddWithValue(object value) => values.Add(value);
    public ValueTask DisposeAsync() => ValueTask.CompletedTask;

    public Task<int> ExecuteNonQueryAsync()
    {
        var step = sql switch
        {
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY" => "readonly",
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" => "transaction",
            "SET LOCAL TIME ZONE 'UTC'" => "utc",
            "SET LOCAL row_security = off" => "rls",
            _ when sql.StartsWith("CREATE TEMP TABLE search_result") &&
                   sql.Contains("ALTER TABLE pg_temp.search_job ADD FOREIGN KEY") => "clone",
            _ when sql.StartsWith("INSERT INTO pg_temp.search_result") => "results",
            _ when sql.StartsWith("INSERT INTO pg_temp.search_job") => "jobs",
            _ => throw new Exception()
        };
        tx.Step(step);
        if (step is not ("jobs" or "results")) return Task.FromResult(0);
        using var doc = JsonDocument.Parse((string)values.Single());
        return Task.FromResult(doc.RootElement.GetProperty(step).GetArrayLength());
    }

    public Task<object?> ExecuteScalarAsync()
    {
        var conf = db.Config;
        object Answer()
        {
            if (sql.Contains("REGISTRY_ROW_VISIBILITY"))
            {
                tx.Step("access");
                var peer = conf.Database == "strategylab_dev" ? "strategylab_test" : "strategylab_dev";
                if (!values.SequenceEqual([conf.Database, conf.Username, peer, peer + "_app",
                        conf.Action != "before", conf.Database == "strategylab_test" && conf.Action != "before"]))
                    throw new Exception();
                return conf.Scenario == "bad-permissions" ? "REGISTRY_ISOLATION" : "REGISTRY_OK";
            }
            if (sql.Contains("REGISTRY_UNIQUENESS"))
            {
                tx.Step("schema");
                return conf.Scenario == "bad-schema" ? "REGISTRY_COLUMNS" : "REGISTRY_OK";
            }
            if (sql.Contains("server_version_num"))
            {
                tx.Step("identity");
                return "[170008, 301, 302, 401, 402]";
            }
            if (sql.Contains("FROM public.search_job") && sql.Contains("FROM public.search_result") &&
                sql.Contains("ORDER BY fingerprint COLLATE \"C\"") && sql.Contains("sha256(convert_to(doc::text"))
            {
                tx.Step("permanent");
                if (conf.Scenario == "policy-changed") throw new NpgsqlException();
                int n = conf.Scenario == "empty" ? 0 : 2;
                return JsonSerializer.Serialize(new {jobs = n, results = n, sha256 = new string('b', 64)});
            }
            if (!sql.Contains("FROM pg_temp.search_job") || !sql.EndsWith(" = $1::jsonb")) throw new Exception();
            tx.Step("compare");
            return conf.Scenario != "bad-copy";
        }
        return Task.FromResult<object?>(Answer());
    }
}
