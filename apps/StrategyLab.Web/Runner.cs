using System.Diagnostics;
using System.Text.Json;

sealed class Runner(Registry db, Storage storage, ILogger<Runner> log) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        while (!stoppingToken.IsCancellationRequested)
        {
            try
            {
                var job = await db.Claim();
                if (job != null) await Execute(job, stoppingToken);
                else await Task.Delay(800, stoppingToken);
            }
            catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested) { return; }
            catch (Exception e)
            {
                log.LogWarning("Registry unavailable ({Kind})", e.GetType().Name);
                await Task.Delay(3000, stoppingToken);
            }
        }
    }

    async Task Execute(Work job, CancellationToken stop)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop);
        timeout.CancelAfter(TimeSpan.FromMinutes(15));
        var token = timeout.Token;
        try
        {
            var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python")
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardInput = true,
                RedirectStandardError = true,
                RedirectStandardOutput = true,
                ArgumentList = { "-B", "src/search.py", "worker", "--root", storage.Root }
            };
            start.Environment.Remove("STRATEGYLAB_PASSWORD");
            start.Environment["OPENBLAS_NUM_THREADS"] = "1";
            using var worker = Process.Start(start) ?? throw new IOException();
            var errors = worker.StandardError.ReadToEndAsync(token);
            try
            {
                await worker.StandardInput.WriteAsync(JsonSerializer.Serialize(new
                {
                    spec = JsonSerializer.Deserialize<JsonElement>(job.Spec),
                    dataset = job.Dataset
                }));
                worker.StandardInput.Close();
                string? digest = null;
                int progress = 1;
                var line = worker.StandardOutput.ReadLineAsync(token).AsTask();
                while (true)
                {
                    await Task.WhenAny(line, Task.Delay(500, token));
                    token.ThrowIfCancellationRequested();
                    if (!worker.HasExited && worker.WorkingSet64 > 4L * 1024 * 1024 * 1024)
                    {
                        await db.Fail(job, "MEMORY_LIMIT");
                        return;
                    }
                    if (line.IsCompleted)
                    {
                        var message = await line;
                        if (message == null) break;
                        if (Storage.IsDigest(message)) digest = message;
                        else if (int.TryParse(message, out var n)) progress = Math.Clamp(n, 1, 99);
                        line = worker.StandardOutput.ReadLineAsync(token).AsTask();
                    }
                    if (!await db.Pulse(job, progress)) return;
                }
                await worker.WaitForExitAsync(token);
                var stderr = await errors;
                if (worker.ExitCode != 0 || digest == null)
                {
                    await db.Fail(job, stderr.Contains("DIGEST_MISMATCH") ? "DATA_CHANGED" : "CALCULATION");
                    return;
                }
                using var doc = JsonDocument.Parse(storage.Summary(digest));
                var m = doc.RootElement;
                if (m.GetProperty("dataset").GetString() != job.Dataset ||
                    m.GetProperty("spec").Deserialize<Spec>(JsonSerializerOptions.Web) !=
                    JsonSerializer.Deserialize<Spec>(job.Spec, JsonSerializerOptions.Web))
                    throw new InvalidDataException();
                var rows = m.GetProperty("rows");
                foreach (var row in rows.EnumerateArray())
                    storage.Artifact(digest, row.GetProperty("id").GetString()!, row.GetProperty("hash").GetString()!);
                if (m.TryGetProperty("bootstrap", out var hash)) storage.Artifact(digest, "bootstrap", hash.GetString()!);
                await db.Complete(job, m.GetProperty("fingerprint").GetString()!, digest, rows.GetArrayLength());
            }
            finally
            {
                if (!worker.HasExited) worker.Kill(entireProcessTree: true);
            }
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { throw; }
        catch (Exception e)
        {
            log.LogWarning("Search stopped ({Kind})", e.GetType().Name);
            await db.Fail(job, token.IsCancellationRequested ? "TIME_LIMIT" : "ARTIFACT");
        }
    }
}
