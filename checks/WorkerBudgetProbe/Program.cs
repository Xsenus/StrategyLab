using System.Diagnostics;

// Test host only. Production always uses the fixed four-GiB limit.
var argsIn = await Console.In.ReadToEndAsync();
var start = new ProcessStartInfo(args[0])
{
    RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
    UseShellExecute = false, CreateNoWindow = true,
    ArgumentList = { "-B", "-E", "-s", "-X", "utf8", "src/search.py", "worker", "--root", args[1] }
};
start.Environment.Clear();
foreach (var key in new[] { "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR" })
    if (Environment.GetEnvironmentVariable(key) is { } value) start.Environment[key] = value;
start.Environment["OPENBLAS_NUM_THREADS"] = "1";
long bytes = args.Length > 2 ? long.Parse(args[2]) << 20 : WorkerBudget.DefaultBytes;
using var budget = WorkerBudget.Prepare(start, bytes);
using var worker = Process.Start(start) ?? throw new IOException();
using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(60));
try
{
    var stderr = worker.StandardError.ReadToEndAsync(timeout.Token);
    await worker.StandardInput.WriteAsync(argsIn);
    worker.StandardInput.Close();
    if (args.Length == 4 && args[3] == "abandon")
    {
        if (await worker.StandardOutput.ReadLineAsync(timeout.Token) != "child-ready") return 2;
        // Exit this host without disposing the job or killing any worker explicitly.
        Environment.Exit(0);
    }
    var stdout = worker.StandardOutput.ReadToEndAsync(timeout.Token);
    await worker.WaitForExitAsync(timeout.Token);
    string? failure = budget?.Failure(worker.ExitCode);
    Console.Write(await stdout);
    if (failure != null)
    {
        Console.Error.WriteLine(failure);
        return 3;
    }
    Console.Error.Write(await stderr);
    return worker.ExitCode;
}
finally
{
    if (!worker.HasExited) worker.Kill(entireProcessTree: true);
}
