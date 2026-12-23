using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

static class Nightly
{
    // Fixed project clock (Novosibirsk) independent of locale or PostgreSQL settings.
    public static string Today() => DateTimeOffset.UtcNow.ToOffset(TimeSpan.FromHours(7))
        .ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);

    public static Request ForDay(string day)
    {
        byte[] hash = SHA256.HashData(Encoding.UTF8.GetBytes($"StrategyLab/night-v1/{day}"));
        return new Request(new Guid(hash.AsSpan(0, 16)), new Spec("research", "ALL", "combined", 5, 120, 1, day));
    }

    // The console can finish this day's job even when the web server is down.
    // Claim() in the web server and here compete for the same fenced lease.
    public static async Task<int> Run(Registry db, Storage storage, Runner worker, QueueGate gate)
    {
        var request = ForDay(Today());
        using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(33));
        var token = timeout.Token;
        while (!token.IsCancellationRequested)
        {
            var state = await db.State(request.Id);
            if (state is "completed" or "cancelled")
            {
                if (state == "completed")
                {
                    var digest = await db.Digest(request.Id) ?? throw new InvalidDataException();
                    using var doc = JsonDocument.Parse(storage.Summary(digest));
                    var m = doc.RootElement;
                    var stats = m.GetProperty("research").GetProperty("arms");
                    Console.WriteLine(JsonSerializer.Serialize(new { state, request.Id, digest, stats }));
                }
                else Console.WriteLine("cancelled");
                return 0;
            }
            if (state == "failed") { Console.Error.WriteLine("Research failed, see the registry."); return 3; }
            if (await gate.IsStopped()) { Console.Error.WriteLine("Queue stopped."); return 6; }
            if (state == null)
            {
                var dataset = storage.Latest("explore");
                if (dataset == null) { Console.Error.WriteLine("Missing development snapshot."); return 4; }
                await db.Enqueue(request, dataset, created =>
                    NightOrigin.Record(request.Id, dataset, created));
            }
            var job = await db.Claim();
            if (job != null) await worker.Execute(job, token);
            else await Task.Delay(1500, token);
        }
        return 5;
    }
}
