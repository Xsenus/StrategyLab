using Npgsql;

internal static class RegistryAccess
{
    internal const string Success = "REGISTRY_OK";

    // Read one snapshot of effective privileges on the connection being checked.
    // Backups never need write access to permanent tables.
    internal static async Task<string> Check(NpgsqlConnection db, string database,
        bool requireWrites, bool requireTemp, NpgsqlTransaction? transaction = null)
    {
        var peer = database switch
        {
            "strategylab_dev" => "strategylab_test",
            "strategylab_test" => "strategylab_dev",
            _ => throw new InvalidDataException()
        };
        using var sql = new StreamReader(typeof(RegistryAccess).Assembly
            .GetManifestResourceStream("registry-access.sql") ?? throw new InvalidDataException());
        await using var cmd = new NpgsqlCommand(sql.ReadToEnd(), db, transaction);
        cmd.Parameters.AddWithValue(database);
        cmd.Parameters.AddWithValue(database + "_app");
        cmd.Parameters.AddWithValue(peer);
        cmd.Parameters.AddWithValue(peer + "_app");
        cmd.Parameters.AddWithValue(requireWrites);
        cmd.Parameters.AddWithValue(requireTemp);
        var access = await cmd.ExecuteScalarAsync() as string ?? "REGISTRY_ISOLATION";
        // Keep read-only export available for recovery. A drill must check the
        // source schema before LIKE copies its constraints to temporary tables.
        if (access != Success || (!requireWrites && !requireTemp)) return access;
        using var schema = new StreamReader(typeof(RegistryAccess).Assembly
            .GetManifestResourceStream("registry-schema.sql") ?? throw new InvalidDataException());
        await using var verify = new NpgsqlCommand(schema.ReadToEnd(), db, transaction);
        return await verify.ExecuteScalarAsync() as string ?? "REGISTRY_TABLES";
    }
}
