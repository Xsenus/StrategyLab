static class WorkerError
{
    // Only search.py's handled errors (exit 3) end with a diagnostic code.
    // Libraries may print unrelated warnings first. Do not retain arbitrary stderr.
    internal static string Classify(int exitCode, string stderr)
    {
        if (exitCode != 3) return "CALCULATION";
        var line = stderr.Split(['\r', '\n'], StringSplitOptions.TrimEntries |
                                StringSplitOptions.RemoveEmptyEntries).LastOrDefault();
        return line switch
        {
            "DISK_LIMIT" or "DISK_CONFIG" or "DISK_BUSY" or "POOL_EXHAUSTED" or "CHECKPOINT_INVALID" => line,
            "DIGEST_MISMATCH" => "DATA_CHANGED",
            { } s when s.StartsWith("DIGEST_MISMATCH ", StringComparison.Ordinal) => "DATA_CHANGED",
            { } s when s.StartsWith("AUDIT_", StringComparison.Ordinal) => "AUDIT_FAILED",
            _ => "CALCULATION"
        };
    }
}
