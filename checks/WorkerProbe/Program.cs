using System.Diagnostics;

// Test-only host. Forwards a JSON job or an empty stream for a synthetic probe.
Environment.SetEnvironmentVariable("STRATEGYLAB_PYTHON", args[0]);
var start = WorkerProcess.Create(args[1]);
using var worker = Process.Start(start) ?? throw new IOException();
var report = worker.StandardOutput.ReadToEndAsync();
var error = worker.StandardError.ReadToEndAsync();
await worker.StandardInput.WriteAsync(await Console.In.ReadToEndAsync());
worker.StandardInput.Close();
if (!worker.WaitForExit(20000))
{
    worker.Kill(entireProcessTree: true);
    return 2;
}
if (worker.ExitCode == 0) Console.Write(await report);
else Console.Error.Write(await error);
return worker.ExitCode;
