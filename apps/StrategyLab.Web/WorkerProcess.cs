using System.Diagnostics;

internal static class WorkerProcess
{
    // The .NET owner and both Python interpreters must agree even if the
    // account has configured different TMP, TEMP and TMPDIR values.
    internal static string WindowsTempDirectory(bool launchingWorker)
    {
        string? temp = Environment.GetEnvironmentVariable("TMP");
        if (string.IsNullOrEmpty(temp)) temp = Environment.GetEnvironmentVariable("TEMP");
        if (string.IsNullOrWhiteSpace(temp) || !Path.IsPathFullyQualified(temp) || temp[1] != ':')
            throw new System.ComponentModel.Win32Exception(3); // ERROR_PATH_NOT_FOUND

        // Process.Start can stall in the parent when resolving a long Windows
        // temp path for redirected pipes. Changing only the child cannot help.
        // Direct allocation has no such limit and does not call GetTempPath.
        if (launchingWorker && temp.Length > 260)
            throw new System.ComponentModel.Win32Exception(206); // ERROR_FILENAME_EXCED_RANGE
        string full = Path.GetFullPath(temp);
        if (!Directory.Exists(full)) throw new System.ComponentModel.Win32Exception(3);
        return full;
    }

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
        if (OperatingSystem.IsWindows())
        {
            string temp = WindowsTempDirectory(launchingWorker: true);
            foreach (var key in new[] { "TMP", "TEMP", "TMPDIR" }) start.Environment[key] = temp;
        }
        start.Environment["OPENBLAS_NUM_THREADS"] = "1";
        return start;
    }
}
