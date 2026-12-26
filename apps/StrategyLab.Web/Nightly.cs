using System.Globalization;
using System.Text.Json;

static class Nightly
{
    // Fixed project clock (Novosibirsk) independent of locale or PostgreSQL settings.
    public static string Today() => DateTimeOffset.UtcNow.ToOffset(TimeSpan.FromHours(7))
        .ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);

    public static Request ForDay(string day) => new(Request.ResearchId(day), Spec.Research(day));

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
                await db.Enqueue(request, dataset, created =>
                    NightOrigin.Record(request.Id, dataset, created), token);
            }
            token.ThrowIfCancellationRequested();
            var job = await db.Claim(token);
            token.ThrowIfCancellationRequested();
            if (job != null) await worker.Execute(job, token);
            else await Task.Delay(1500, token);
        }
    }
}
