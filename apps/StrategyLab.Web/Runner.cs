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

    async Task<IDisposable?> Inputs(string mode, string dataset, CancellationToken token)
    {
        try { return await storage.OpenSnapshot(mode, dataset, token); }
        catch (Exception e) when (e is InvalidDataException or JsonException) { return null; }
    }

    async Task<(bool Owned, IDisposable? Files)> AcquireInputs(Work job, string mode, CancellationToken token)
    {
        using var check = CancellationTokenSource.CreateLinkedTokenSource(token);
        // Path checks and opening a file can block before the first async read.
        var reading = check.Token;
        var opening = Task.Run(() => Inputs(mode, job.Dataset, reading), reading);
        bool taken = false;
        try
        {
            if (!await WorkerPipe.Wait(opening, ct => db.Pulse(job, 1, ct), token)) return default;
            var files = await opening;
            taken = true;
            return (true, files);
        }
        finally
        {
            if (!taken)
            {
                check.Cancel();
                _ = ReleaseLateInputs(opening);
            }
        }
    }

    static async Task ReleaseLateInputs(Task<IDisposable?> opening)
    {
        // A slow open may succeed after cancellation or a lost lease.
        try { (await opening)?.Dispose(); }
        catch (Exception) { /* Observe any late error after this attempt stopped. */ }
    }

    async Task StopWorker(Process worker)
    {
        if (worker.HasExited) return;
        bool killFailed = false;
        try { worker.Kill(entireProcessTree: true); }
        catch (Exception e) when ((e is InvalidOperationException or System.ComponentModel.Win32Exception) && worker.HasExited)
        { return; }
        catch (Exception e)
        {
            killFailed = true;
            log.LogWarning("Worker tree termination failed ({Pid}, {Kind})", worker.Id, e.GetType().Name);
            throw;
        }
        finally
        {
            // Kill can fail partway through the tree. Still hold the snapshot
            // while checking the parent, even after the host token was cancelled.
            using var grace = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            try { await worker.WaitForExitAsync(grace.Token); }
            catch (OperationCanceledException) when (grace.IsCancellationRequested)
            {
                log.LogWarning("Worker exit unconfirmed after kill ({Pid})", worker.Id);
            }
            catch (Exception e) when (killFailed)
            {
                // Preserve the original termination error through the finally.
                log.LogWarning("Worker exit check failed ({Pid}, {Kind})", worker.Id, e.GetType().Name);
            }
        }
    }

    internal async Task Execute(Work job, CancellationToken stop)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop);
        timeout.CancelAfter(TimeSpan.FromMinutes(15));
        var token = timeout.Token;
        try
        {
            var spec = JsonSerializer.Deserialize<Spec>(job.Spec, JsonSerializerOptions.Web) ?? throw new InvalidDataException();
            var previous = Array.Empty<string>();
            if (spec.Mode == "research")
            {
                if (spec.Day == null || Nightly.ForDay(spec.Day) != new Request(job.Id, spec)) throw new InvalidDataException();
                previous = await db.Previous(storage, spec.Day, token);
            }
            var acquired = await AcquireInputs(job, spec.Mode, token);
            using var inputs = acquired.Files;
            if (!acquired.Owned) return;
            token.ThrowIfCancellationRequested();
            if (inputs == null)
            {
                await db.Fail(job, "DATA_CHANGED", stop);
                return;
            }
            var start = WorkerProcess.Create(storage.Root);
            await using var profiles = ModelProfiles.Prepare(start, grid: spec.Mode != "research");
            await using var research = spec.Mode == "research" ? ModelProfiles.PrepareResearch(start) : null;
            using var budget = WorkerBudget.Prepare(start);
            var request = JsonSerializer.Serialize(new
            {
                spec = JsonSerializer.Deserialize<JsonElement>(job.Spec),
                previous,
                dataset = job.Dataset
            });
            if (!await WorkerPipe.CheckLease(ct => db.Pulse(job, 1, ct), token)) return;
            token.ThrowIfCancellationRequested();
            using var worker = Process.Start(start) ?? throw new IOException();
            try
            {
                var errors = WorkerError.ReadTail(worker.StandardError, token);
                int progress = 1;
                async Task<bool> Pulse(CancellationToken cancellation)
                {
                    if (!WorkerBudget.Exceeded(budget, worker)) return await db.Pulse(job, progress, cancellation);
                    await db.Fail(job, "MEMORY_LIMIT", cancellation);
                    return false;
                }
                if (!await WorkerPipe.CheckLease(Pulse, token)) return;
                token.ThrowIfCancellationRequested();
                var input = WorkerPipe.Send(worker, request);
                if (!await WorkerPipe.Wait(input, Pulse, token)) return;
                var output = new WorkerOutput(worker.StandardOutput.BaseStream);
                while (true)
                {
                    var line = output.ReadAsync(token);
                    if (!await WorkerPipe.Wait(line, Pulse, token)) return;
                    if (!await line) break;
                    progress = output.Progress;
                    if (!await WorkerPipe.CheckLease(Pulse, token)) return;
                }
                var digest = output.Digest;
                var finished = Task.WhenAll(worker.WaitForExitAsync(token), errors);
                if (!await WorkerPipe.Wait(finished, Pulse, token)) return;
                var stderr = await errors;
                if (budget?.Failure(worker.ExitCode) is { } limit)
                {
                    await db.Fail(job, limit, stop);
                    return;
                }
                if (worker.ExitCode != 0 || !await input)
                {
                    await db.Fail(job, WorkerError.Classify(worker.ExitCode, stderr), stop);
                    return;
                }
                if (digest == null) throw new WorkerOutput.InvalidReply();
                var calculations = spec.Mode == "research" ? research : profiles;
                if (calculations != null && !await calculations.ConfirmAsync(true, token))
                {
                    await db.Fail(job, "AUDIT_FAILED", stop);
                    return;
                }
                using var doc = JsonDocument.Parse(storage.Summary(digest));
                var m = doc.RootElement;
                if (m.GetProperty("dataset").GetString() != job.Dataset ||
                    m.GetProperty("spec").Deserialize<Spec>(JsonSerializerOptions.Web) !=
                    JsonSerializer.Deserialize<Spec>(job.Spec, JsonSerializerOptions.Web))
                    throw new InvalidDataException();
                var rows = m.GetProperty("rows");
                if (spec.Mode == "research")
                {
                    var study = m.GetProperty("research");
                    var enabled = study.GetProperty("model").GetBoolean();
                    if (profiles != null && !await profiles.ConfirmAsync(enabled, token))
                    {
                        await db.Fail(job, "AUDIT_FAILED", stop);
                        return;
                    }
                    var picks = rows.EnumerateArray().ToArray();
                    if (picks.Length != (enabled ? 6 : 3) ||
                        picks.Count(r => r.GetProperty("proposal").GetProperty("arm").GetString() == "baseline") != 3 ||
                        picks.Any(r => previous.Contains(r.GetProperty("id").GetString())))
                        throw new InvalidDataException();
                }
                foreach (var row in rows.EnumerateArray())
                {
                    token.ThrowIfCancellationRequested();
                    storage.Artifact(digest, row.GetProperty("id").GetString()!, row.GetProperty("hash").GetString()!);
                }
                token.ThrowIfCancellationRequested();
                if (m.TryGetProperty("bootstrap", out var hash)) storage.Artifact(digest, "bootstrap", hash.GetString()!);
                await db.Complete(job, m.GetProperty("fingerprint").GetString()!, digest, rows.GetArrayLength(), token);
            }
            finally
            {
                await StopWorker(worker);
            }
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { throw; }
        catch (System.ComponentModel.Win32Exception e)
        {
            log.LogWarning("Worker unavailable ({Code})", e.NativeErrorCode);
            await db.Fail(job, "WORKER_UNAVAILABLE", stop);
        }
        catch (Exception e)
        {
            log.LogWarning("Search stopped ({Kind})", e.GetType().Name);
            // The attempt deadline has expired on TIME_LIMIT. Only host shutdown cancels this write.
            var code = token.IsCancellationRequested ? "TIME_LIMIT" :
                e is WorkerOutput.InvalidReply ? "AUDIT_FAILED" : "ARTIFACT";
            await db.Fail(job, code, stop);
        }
    }
}
