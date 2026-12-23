static class WorkerError
{
    // Drain stderr concurrently but retain only its tail. A discarded prefix
    // must not turn a suffix of an oversized warning into a diagnostic code.
    internal static async Task<string> ReadTail(StreamReader input, CancellationToken token)
    {
        var current = new char[4096];
        var prior = new char[current.Length];
        int kept = 0;
        bool partial = false;
        while (true)
        {
            int read = await input.ReadBlockAsync(current, token);
            if (read < current.Length)
            {
                string tail = string.Concat(prior.AsSpan(0, kept), current.AsSpan(0, read));
                if (!partial) return tail;
                int firstEnd = tail.IndexOfAny(['\r', '\n']);
                return firstEnd < 0 ? "" : tail[(firstEnd + 1)..];
            }
            partial = kept != 0 && prior[^1] is not ('\r' or '\n');
            (current, prior) = (prior, current);
            kept = read;
        }
    }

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
