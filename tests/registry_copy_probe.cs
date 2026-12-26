// Minimal Npgsql surface for the real RegistryCopy export path. The access
// predicates themselves run against synthetic grants in test_registry_access.py.
namespace Npgsql;

sealed class NpgsqlException : Exception;

sealed class NpgsqlConnectionStringBuilder(string policy)
{
    public string Host => "127.0.0.1";
    public int Port => 5433;
    public string Database => "strategylab_dev";
    public string Username => Database + "_app";
    public string ConnectionString => policy;
}

sealed class NpgsqlConnection(string policy) : IAsyncDisposable
{
    public string Policy => policy;
    public NpgsqlTransaction Transaction { get; } = new();
    public Task OpenAsync() => Task.CompletedTask;
    public Task<NpgsqlTransaction> BeginTransactionAsync() => Task.FromResult(Transaction);
    public ValueTask DisposeAsync() => ValueTask.CompletedTask;
}

sealed class NpgsqlTransaction : IAsyncDisposable
{
    public bool ReadOnly, Checked, FailOnPolicy;
    public Task RollbackAsync() => Task.CompletedTask;
    public ValueTask DisposeAsync() => ValueTask.CompletedTask;
}

sealed class NpgsqlCommand(string sql, NpgsqlConnection db, NpgsqlTransaction? transaction) : IAsyncDisposable
{
    readonly NpgsqlTransaction tx = transaction == db.Transaction ? transaction : throw new Exception("Wrong transaction");
    public NpgsqlCommand Parameters => this;
    public void AddWithValue(object value) { }
    public ValueTask DisposeAsync() => ValueTask.CompletedTask;

    public Task<int> ExecuteNonQueryAsync()
    {
        switch (sql)
        {
            case "SET TRANSACTION READ ONLY": tx.ReadOnly = true; break;
            case "SET LOCAL TIME ZONE 'UTC'": break;
            case "SET LOCAL row_security = off": tx.FailOnPolicy = true; break;
            default: throw new Exception("Unexpected export command");
        }
        return Task.FromResult(0);
    }

    public Task<object?> ExecuteScalarAsync()
    {
        if (!tx.ReadOnly) throw new Exception("Expected read-only export");
        if (sql.Contains("REGISTRY_ROW_VISIBILITY"))
        {
            tx.Checked = db.Policy != "active";
            return Task.FromResult<object?>(tx.Checked ? "REGISTRY_OK" : "REGISTRY_ROW_VISIBILITY");
        }
        if (!tx.Checked || !sql.Contains("FROM public.search_job") || !sql.Contains("FROM public.search_result"))
            throw new Exception("Unexpected export query");
        if (db.Policy == "changed" && tx.FailOnPolicy) throw new NpgsqlException();
        return Task.FromResult<object?>(db.Policy == "changed" ? "partial" : "complete");
    }
}
