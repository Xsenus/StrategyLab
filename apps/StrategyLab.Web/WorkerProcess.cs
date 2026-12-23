using System.Diagnostics;

internal static class WorkerProcess
{
    internal static ProcessStartInfo Create(string root)
    {
        var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python")
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardError = true,
            RedirectStandardOutput = true,
            ArgumentList = { "-B", "-E", "-s", "-X", "utf8", "src/search.py", "worker", "--root", root }
        };

        // This worker needs neither the web process's secrets nor user Python hooks.
        // Keep the module directory on sys.path for the project's own imports.
        start.Environment.Clear();
        foreach (var name in new[] {
            "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR",
            "STRATEGYLAB_SEARCH_MIB", "STRATEGYLAB_RESERVE_MIB"
        })
        {
            if (Environment.GetEnvironmentVariable(name) is { } value)
                start.Environment[name] = value;
        }
        start.Environment["OPENBLAS_NUM_THREADS"] = "1";
        return start;
    }
}
