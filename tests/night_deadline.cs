// Disposable console with the production Nightly and QueueGate. No DB, scheduler or worker.
using System.Text.Json;

string phase = args.Single();
var gate = new QueueGate("fixture");
if (phase == "stopped") await gate.SetStopped(true);
using var held = phase == "gate" ? await gate.Enter() : null;
try
{
    var pending = Nightly.Run(new Registry(phase), new Storage(phase), new Runner(phase), gate);
    // All substitutes return synchronously until the exact suspension point.
    if (phase is "idle" or "gate") Probe.Timer.Cancel();
    int code = await pending.WaitAsync(TimeSpan.FromSeconds(3));
    Console.WriteLine($"exit={code} inserts={Probe.Inserts} claims={Probe.Claims} runs={Probe.Runs}");
}
catch (OperationCanceledException) { Console.WriteLine("uncaught cancellation"); }
catch (TimeoutException) { Console.WriteLine("wait outlived deadline"); }

static class Probe
{
    internal static readonly CancellationTokenSource Timer = new();
    internal static int Inserts, Claims, Runs;
}

sealed record Spec(string Day)
{
    internal static Spec Research(string day) => new(day);
}

sealed record Request(Guid Id, Spec Spec)
{
    internal static Guid ResearchId(string day) => Guid.Empty;
}

sealed record Work(string Digest);
sealed class Storage(string phase)
{
    public string? Latest(string mode)
    {
        if (phase == "snapshot") Probe.Timer.Cancel();
        return phase == "missing" ? null : "fixture";
    }
}

sealed class Registry(string phase)
{
    public Task<string?> State(Guid id, CancellationToken token = default)
    {
        if (phase == "foreign") throw new OperationCanceledException();
        if (phase == "late-cancelled") Probe.Timer.Cancel();
        return Task.FromResult<string?>(phase switch
        {
            "cancelled" or "late-cancelled" => "cancelled",
            "report" or "completed" => "completed",
            "failed" => "failed",
            "missing" or "snapshot" or "insert" => null,
            _ => "running"
        });
    }

    public Task<Work?> Find(Guid id, CancellationToken token = default)
    {
        if (phase == "report") Probe.Timer.Cancel();
        return Task.FromResult<Work?>(new Work("fixture"));
    }

    public Task<bool> Enqueue(Request request, string dataset, Action<DateTime> created,
                              CancellationToken token = default)
    {
        Probe.Inserts++;
        if (phase == "insert") Probe.Timer.Cancel();
        return Task.FromResult(true);
    }

    public Task<Work?> Claim(CancellationToken token = default)
    {
        Probe.Claims++;
        if (phase == "claim") Probe.Timer.Cancel();
        return Task.FromResult<Work?>(phase is "worker" or "claim" ? new Work("fixture") : null);
    }
}

sealed class Runner(string phase)
{
    public Task Execute(Work job, CancellationToken token)
    {
        Probe.Runs++;
        if (phase == "worker") Probe.Timer.Cancel();
        token.ThrowIfCancellationRequested();
        return Task.CompletedTask;
    }
}

sealed class ReportFiles
{
    public static ReportFiles Published(Storage storage, Work work) => new();
    public void CheckVariants(CancellationToken token) { }
    public JsonElement Summary => JsonSerializer.SerializeToElement(new { research = new { arms = "ok" } });
}

static class NightOrigin
{
    public static void Record(Guid id, string dataset, DateTime created) { }
}
