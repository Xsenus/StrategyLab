using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using StrategyLab.Data;

static class Nightly
{
    // Fixed project clock (Novosibirsk) independent of locale or PostgreSQL settings.
    public static string Today() => DateTimeOffset.UtcNow.ToOffset(TimeSpan.FromHours(7))
        .ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);

    public static Request ForDay(string day) => new(Request.ResearchId(day), Spec.Research(day));

    // A dated opt-in for the operator's restart exercise. Never consume,
    // create or repair a marker. An invalid one leaves normal polling intact.
    static bool PreferPanel(string day)
    {
        if (Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") != "strategylab_dev") return false;
        const FileAttributes indirect = FileAttributes.Directory | FileAttributes.ReparsePoint | FileAttributes.Device;
        var directory = Path.Combine("runs", "night-handoff");
        var path = Path.Combine(directory, day + ".ready");
        try
        {
            if ((File.GetAttributes("runs") & indirect) != FileAttributes.Directory ||
                (File.GetAttributes(directory) & indirect) != FileAttributes.Directory ||
                (File.GetAttributes(path) & indirect) != 0) return false;
            // Read-only open of a Unix FIFO could stall the whole console.
            using var marker = File.OpenHandle(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None);
            return SnapshotFiles.IsSingleRegularFile(marker) && RandomAccess.GetLength(marker) == 0
                && (File.GetAttributes(path) & indirect) == 0;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException
                                   or DllNotFoundException or EntryPointNotFoundException)
        { return false; }
    }

    // The console can finish this day's job even when the web server is down.
    // Claim() in the web server and here compete for the same fenced lease.
    public static async Task<int> Run(Registry db, Storage storage, Runner worker, QueueGate gate)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(33));
        try { return await Poll(ForDay(Today()), db, storage, worker, gate, timeout.Token); }
        catch (OperationCanceledException) when (timeout.IsCancellationRequested)
        {
            Console.Error.WriteLine("Nightly time limit reached.");
            return 5;
        }
    }

    static async Task<int> Poll(Request request, Registry db, Storage storage, Runner worker,
                                QueueGate gate, CancellationToken token)
    {
        var elapsed = Stopwatch.StartNew();
        var claimAfter = TimeSpan.Zero;
        while (true)
        {
            token.ThrowIfCancellationRequested();
            var state = await db.State(request.Id, token);
            token.ThrowIfCancellationRequested();
            if (state is "completed" or "cancelled")
            {
                if (state == "completed")
                {
                    var run = await db.Find(request.Id, token) ?? throw new InvalidDataException();
                    token.ThrowIfCancellationRequested();
                    var report = ReportFiles.Published(storage, run);
                    report.CheckVariants(token);
                    var stats = report.Summary.GetProperty("research").GetProperty("arms");
                    var output = JsonSerializer.Serialize(new { state, request.Id, digest = run.Digest, stats });
                    token.ThrowIfCancellationRequested();
                    Console.WriteLine(output);
                }
                else Console.WriteLine("cancelled");
                return 0;
            }
            if (state == "failed") { Console.Error.WriteLine("Research failed, see the registry."); return 3; }
            if (await gate.IsStopped(token)) { Console.Error.WriteLine("Queue stopped."); return 6; }
            if (state == null)
            {
                var dataset = storage.Latest("explore");
                token.ThrowIfCancellationRequested();
                if (dataset == null) { Console.Error.WriteLine("Missing development snapshot."); return 4; }
                // Only the INSERT callback identifies our own new admission.
                // A replay can also return true. Never start a new wait for it.
                TimeSpan? inserted = null;
                await db.Enqueue(request, dataset, created =>
                {
                    var start = elapsed.Elapsed;
                    if (NightOrigin.Record(request.Id, dataset, created)) inserted = start;
                }, token);
                token.ThrowIfCancellationRequested();
                if (inserted is TimeSpan at && request.Spec.Day is string day && PreferPanel(day))
                    claimAfter = at + TimeSpan.FromSeconds(90);
            }
            token.ThrowIfCancellationRequested();
            // Defer both the first claim and lease recovery. The panel must
            // obtain a real lease through the shared registry, even on retry.
            if (elapsed.Elapsed < claimAfter)
            {
                await Task.Delay(1500, token);
                continue;
            }
            var job = await db.Claim(token);
            token.ThrowIfCancellationRequested();
            if (job != null) await worker.Execute(job, token);
            else await Task.Delay(1500, token);
        }
    }
}
