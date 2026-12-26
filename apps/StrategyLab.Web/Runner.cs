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
                var job = await db.Claim(stoppingToken);
                // A claim committed during shutdown still owns its lease. Let
                // recovery handle it instead of dispatching a new attempt.
                if (stoppingToken.IsCancellationRequested) return;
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

    async Task<(bool Owned, IDisposable? Files, string[] Previous)> AcquireInputs(Work job, Spec spec, CancellationToken token)
    {
        using var check = CancellationTokenSource.CreateLinkedTokenSource(token);
        // Path checks and opening a file can block before the first async read.
        var reading = check.Token;
        var previous = Array.Empty<string>();
        async Task<IDisposable?> Open()
        {
            if (spec.Mode == "research")
            {
                previous = await db.Previous(storage, spec.Day!, reading);
            }
            reading.ThrowIfCancellationRequested();
            return await Inputs(spec.Mode, job.Dataset, reading);
        }
        var opening = Task.Run(Open, reading);
        bool taken = false;
        try
        {
            if (!await WorkerPipe.Wait(opening, ct => db.Pulse(job, 1, ct), token)) return (false, null, []);
            var files = await opening;
            taken = true;
            return (true, files, previous);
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

    // Report reads can block synchronously even after the child has exited.
    // Only the caller owns the database transition and profile lifetimes.
    static async Task<ReportFiles?> ReadWithLease(Func<CancellationToken, ReportFiles> read,
        Func<CancellationToken, Task<bool>> pulse, CancellationToken token)
    {
        using var check = CancellationTokenSource.CreateLinkedTokenSource(token);
        var readingToken = check.Token;
        var reading = Task.Run(() => read(readingToken), readingToken);
        try
        {
            if (!await WorkerPipe.Wait(reading, pulse, token)) return null;
            return await reading;
        }
        finally
        {
            if (!reading.IsCompletedSuccessfully)
            {
                check.Cancel();
                _ = ObserveLateRead(reading);
            }
        }
    }

    static async Task ObserveLateRead(Task reading)
    {
        try { await reading; }
        catch (Exception) { /* A revoked read may still fail when the file system returns. */ }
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
            var stored = JsonSerializer.Deserialize<JsonElement>(job.Spec, Study.Format);
            var spec = Study.StoredSpec(stored) ?? throw new InvalidDataException();
            if (spec.Mode == "research")
            {
                if (spec.Day == null || Nightly.ForDay(spec.Day) != new Request(job.Id, spec)) throw new InvalidDataException();
            }
            else if (!spec.Valid()) throw new InvalidDataException();
            var acquired = await AcquireInputs(job, spec, token);
            var previous = acquired.Previous;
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
            var request = JsonSerializer.Serialize(new { spec, previous, dataset = job.Dataset }, Study.Format);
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
                var report = await ReadWithLease(_ => new ReportFiles(storage, digest, job.Dataset, spec),
                    Pulse, token);
                if (report == null) return;
                if (spec.Mode == "research")
                {
                    var study = report.Summary.GetProperty("research");
                    var enabled = study.GetProperty("model").GetBoolean();
                    if (profiles != null && !await profiles.ConfirmAsync(enabled, token))
                    {
                        await db.Fail(job, "AUDIT_FAILED", stop);
                        return;
                    }
                    report.CheckPrevious(previous);
                }
                var verified = await ReadWithLease(reading =>
                {
                    report.CheckVariants(reading);
                    reading.ThrowIfCancellationRequested();
                    report.ReadBootstrap();
                    return report;
                }, Pulse, token);
                if (verified == null || !await WorkerPipe.CheckLease(Pulse, token)) return;
                await db.Complete(job, verified.Fingerprint, digest, verified.Rows.GetArrayLength(), token);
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
