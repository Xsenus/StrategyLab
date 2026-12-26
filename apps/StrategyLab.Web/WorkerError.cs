static class WorkerError
{
    // Only the start of the last nonblank line matters to Classify. Preserve
    // it across arbitrary blank lines without buffering whole diagnostics.
    internal static async Task<string> ReadTail(StreamReader input, CancellationToken token)
    {
        var block = new char[4096];
        var line = new char[65];
        int used = 0, end = 0;
        bool start = true;
        while (true)
        {
            int read = await input.ReadAsync(block, token);
            if (read == 0) return new string(line, 0, end);
            for (int i = 0; i < read; i++)
            {
                char c = block[i];
                if (c is '\r' or '\n')
                {
                    start = true;
                    continue;
                }
                bool blank = char.IsWhiteSpace(c);
                if (start)
                {
                    if (blank) continue;
                    start = false;
                    used = 0;
                }
                if (used < line.Length) line[used++] = c;
                // Keep one nonblank overflow character so trimming a long
                // gap cannot turn "DISK_LIMIT ... x" into an exact code.
                else if (!blank) line[^1] = c;
                if (!blank) end = used;
            }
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
