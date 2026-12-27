// Disposable console with the production Nightly and QueueGate. No DB, scheduler or worker.
using System.Text.Json;

string phase = Probe.Exercise ?? args.Single();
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
    if (Probe.Exercise != null) Console.WriteLine($"delays={Probe.Delays} firstClaimMs={Probe.FirstClaimMs}");
}
catch (OperationCanceledException) { Console.WriteLine("uncaught cancellation"); }
catch (TimeoutException) { Console.WriteLine("wait outlived deadline"); }

static class Probe
{
    internal static readonly CancellationTokenSource Timer = new();
    internal static int Inserts, Claims, Runs;
    internal static readonly string? Exercise = Environment.GetEnvironmentVariable("LAB_HANDOFF_TEST");
    internal static readonly ManualClock Clock = new();
    internal static int Delays;
    internal static long FirstClaimMs = -1;
    internal static readonly TimeSpan InsertAt = TimeSpan.FromSeconds(19);
    internal sealed class ManualClock { internal TimeSpan Elapsed; }

    internal static async Task Delay(int milliseconds, CancellationToken token)
    {
        if (Exercise == null)
        {
            await Task.Delay(milliseconds, token);
            return;
        }
        if (milliseconds != 1500 || ++Delays > 2) throw new Exception("Unexpected poll");
        // The panel may re-acquire during the entire grace period. Check
        // one tick before expiry and at the exact fallback boundary.
        Clock.Elapsed = InsertAt + TimeSpan.FromSeconds(90) - TimeSpan.FromTicks(2 - Delays);
        if (Exercise == "stop") await new QueueGate("fixture").SetStopped(true);
        if (Exercise == "deadline") Timer.Cancel();
        token.ThrowIfCancellationRequested();
    }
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
        if (Probe.Exercise != null)
        {
            if (Probe.Runs > 0) return Task.FromResult<string?>("completed");
            if (phase == "existing") return Task.FromResult<string?>("running");
            if (Probe.Inserts == 0) return Task.FromResult<string?>(null);
            if (phase is "completed" or "cancelled" or "failed") return Task.FromResult<string?>(phase);
            return Task.FromResult<string?>(phase == "running" ? "running" : "queued");
        }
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
        if (Probe.Exercise != null)
        {
            Probe.Clock.Elapsed = Probe.InsertAt;
            if (phase != "replay") created(DateTime.UtcNow);
        }
        if (phase == "insert") Probe.Timer.Cancel();
        return Task.FromResult(true);
    }

    public Task<Work?> Claim(CancellationToken token = default)
    {
        Probe.Claims++;
        if (Probe.Exercise != null)
        {
            var since = Probe.Inserts == 0 ? TimeSpan.Zero : Probe.InsertAt;
            Probe.FirstClaimMs = (long)(Probe.Clock.Elapsed - since).TotalMilliseconds;
            return Task.FromResult<Work?>(new Work("fixture"));
        }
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
