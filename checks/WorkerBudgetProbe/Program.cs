using System.Diagnostics;

if (args is ["--model-owner"]) return await ModelProfiles.OwnAsync();

// Test host only. Production always uses the fixed four-GiB limit.
var argsIn = await Console.In.ReadToEndAsync();
Environment.SetEnvironmentVariable("STRATEGYLAB_PYTHON", args[0]);
var start = WorkerProcess.Create(args[1]);
long bytes = args.Length > 2 ? long.Parse(args[2]) << 20 : WorkerBudget.DefaultBytes;
bool isolatedResearch = args.Length == 4 && args[3] is "research" or "research-controls";
await using var research = isolatedResearch ? ModelProfiles.PrepareResearch(start) : null;
bool confirmProfiles = isolatedResearch || (args.Length == 4 && args[3] is "check-model" or "check-controls" or "check-grid");
await using var profiles = confirmProfiles || (args.Length == 4 && args[3] is "model" or "stop-model")
    ? ModelProfiles.Prepare(start, grid: args[3] == "check-grid") : null;
using var budget = WorkerBudget.Prepare(start, bytes);
using var worker = Process.Start(start) ?? throw new IOException();
using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(profiles == null ? 60 : 300));
try
{
    var stderr = worker.StandardError.ReadToEndAsync(timeout.Token);
    if (args.Length == 4 && args[3] is "timeout" or "revoke" or "slow-pulse" or "late-ack")
    {
        if (await worker.StandardOutput.ReadLineAsync(timeout.Token) != "ready") return 2;
        int pulses = 0;
        async Task<bool> Pulse(CancellationToken cancellation)
        {
            if (cancellation != timeout.Token) throw new InvalidOperationException("Missing attempt token");
            pulses++;
            if (args[3] == "slow-pulse") await Task.Delay(TimeSpan.FromSeconds(15), cancellation);
            if (args[3] == "late-ack") await Task.Delay(TimeSpan.FromSeconds(15));
            return pulses < 2 || args[3] != "revoke";
        }
        timeout.CancelAfter(TimeSpan.FromSeconds(2));
        Task pending = args[1] == "stall-exit" ? worker.WaitForExitAsync()
            : WorkerPipe.Send(worker, new string('x', 1024 * 1024));
        try
        {
            if (await WorkerPipe.Wait(pending, Pulse, timeout.Token)) return 2;
            Console.WriteLine($"revoked {pulses}");
        }
        catch (OperationCanceledException) when (timeout.IsCancellationRequested)
        {
            if (pulses == 0) return 2;
            if (args[3] is "slow-pulse" or "late-ack") Console.WriteLine($"interrupted {pulses}");
            else Console.WriteLine("timeout");
        }
        return 0;
    }
    if (!await WorkerPipe.Send(worker, argsIn)) return 2;
    if (args.Length == 4 && args[3] == "stop-model")
    {
        if (await worker.StandardOutput.ReadLineAsync(timeout.Token) != "model-ready") return 2;
        worker.Kill(entireProcessTree: true);
        await worker.WaitForExitAsync(timeout.Token);
        Console.WriteLine("stopped");
        return 0;
    }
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
    if (worker.ExitCode == 0 && confirmProfiles &&
        ((isolatedResearch && (research == null || !await research.ConfirmAsync(true, timeout.Token))) ||
         profiles == null || !await profiles.ConfirmAsync(args[3] is not ("check-controls" or "research-controls"), timeout.Token)))
    {
        Console.Error.WriteLine("AUDIT_FAILED");
        return 4;
    }
    return worker.ExitCode;
}
finally
{
    if (!worker.HasExited) worker.Kill(entireProcessTree: true);
}
