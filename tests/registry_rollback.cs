// Only compiled by test_registry_rollback.py. No driver, sockets or database.
using System.Text.Json;
using System.Diagnostics;
using Microsoft.Extensions.Logging.Abstractions;
using Npgsql;

if (args is ["--model-owner"])
{
    Environment.ExitCode = await ModelProfiles.OwnAsync();
    return;
}

Environment.SetEnvironmentVariable("STRATEGYLAB_PYTHON", args[0]);
var stage = args[1];
var cause = args[2];
var spec = args[4] == "validation" ? new Spec("validation", "ALL", "all", 20, 120, 10)
    : new Spec("explore", "ETH", "momentum", 10, 10, 1);
var payload = JsonSerializer.Serialize(spec, JsonSerializerOptions.Web);
payload = cause switch
{
    "null-day" => payload[..^1] + ",\"day\":null}",
    "extra-field" => payload[..^1] + ",\"extra\":true}",
    "numeric-string" => payload.Replace("\"step\":1", "\"step\":\"1\""),
    "invalid-grid" => JsonSerializer.Serialize(spec with { Step = 0 }, JsonSerializerOptions.Web),
    _ => payload
};
var job = new Work(Guid.NewGuid(), Guid.NewGuid(), payload, args[3]);
if (cause.StartsWith("research-day:", StringComparison.Ordinal))
{
    // Match the request ID to the bad date. A mismatched ID would mask the defect.
    var request = Nightly.ForDay(cause["research-day:".Length..]);
    job = job with { Id = request.Id, Spec = JsonSerializer.Serialize(request.Spec, Study.Format) };
}
var historyLease = stage == "lease" && cause.StartsWith("history-", StringComparison.Ordinal);
if (historyLease)
{
    var request = Nightly.ForDay("2020-02-29");
    job = job with { Id = request.Id, Spec = JsonSerializer.Serialize(request.Spec, Study.Format) };
}
using var host = new CancellationTokenSource();
var pool = new NpgsqlDataSource(job, stage);
var registry = new Registry(pool, new QueueGate("synthetic"));
if (stage == "shared-queue")
{
    // An empty file normally allows work. A second name makes its state
    // unsafe even before we get to the first database checkout.
    foreach (Func<Task> attempt in new Func<Task>[] {
        () => registry.Enqueue(new Request(job.Id, spec), args[3]),
        () => registry.Claim(CancellationToken.None)
    })
    {
        try
        {
            await attempt().WaitAsync(TimeSpan.FromSeconds(3));
            throw new Exception("Shared control file accepted");
        }
        catch (IOException) { }
        // Reopen inside the same process to catch a leaked exclusive handle.
        using var available = File.Open("synthetic.queue.local.lock", FileMode.Open, FileAccess.ReadWrite, FileShare.None);
    }
    Console.WriteLine($"opens={pool.Opens} commands={pool.Commands}");
    return;
}
if (stage == "service-stop")
{
    var gate = new QueueGate("synthetic");
    var source = new NpgsqlDataSource(job, cause);
    using var service = new Runner(new Registry(source, gate), new Storage("synthetic"), NullLogger<Runner>.Instance);
    var limit = TimeSpan.FromSeconds(3);
    if (cause == "gate")
    {
        // Keep the lock held through shutdown. Wait for actual contention,
        // not just StartAsync, which can return before the runner starts.
        using (await gate.Enter().WaitAsync(limit))
        {
            await service.StartAsync(CancellationToken.None);
            await Probe.GateBlocked.Task.WaitAsync(limit);
            await service.StopAsync(CancellationToken.None).WaitAsync(limit);
            await service.ExecuteTask!.WaitAsync(limit);
            if (source.Opens != 0 || source.Commands != 0 || CaptureDeadline.Attempt != null)
                throw new Exception("Claim reached the database or worker while the gate was held");
        }
        using var available = await gate.Enter().WaitAsync(limit);
        Console.WriteLine($"opens={source.Opens} commands={source.Commands} dispatch=0");
        return;
    }
    await service.StartAsync(CancellationToken.None);
    await source.Arrived.Task.WaitAsync(limit);
    var stopping = service.StopAsync(CancellationToken.None);
    if (cause is "claim-ready" or "claim-commit")
    {
        // The driver can deliver a row after cancellation. A COMMIT already
        // sent must settle before the queue gate can pass to another host.
        if (stopping.IsCompleted || source.Closed.Task.IsCompleted)
            throw new Exception("Abandoned a pending transaction");
        using var contender = new CancellationTokenSource();
        var entering = gate.Enter(contender.Token);
        contender.Cancel();
        try
        {
            using var unexpected = await entering;
            throw new Exception("Released queue gate before reply");
        }
        catch (OperationCanceledException) when (contender.IsCancellationRequested) { }
        source.Reply.SetResult();
    }
    await stopping.WaitAsync(limit);
    await service.ExecuteTask!.WaitAsync(limit);
    using var released = await gate.Enter().WaitAsync(limit);
    if (cause == "pending") source.Reply.SetResult();
    await source.Closed.Task.WaitAsync(limit);
    var committed = cause == "claim-commit" ? 1 : 0;
    var rolledBack = cause == "pending" ? 0 : 1 - committed;
    if (source.Closes != 1 || source.Active || source.Commits != committed || source.Rollbacks != rolledBack ||
        source.Failures != 0 || CaptureDeadline.Attempt != null)
        throw new Exception($"Unexpected stop at {cause}: commits={source.Commits} rollbacks={source.Rollbacks} started={CaptureDeadline.Attempt != null}");
    Console.WriteLine($"commits={source.Commits} rollbacks={source.Rollbacks} dispatch=0");
    return;
}
if (stage == "checkout")
{
    foreach (var phase in new[] { "pulse", "fail" })
    foreach (var timing in new[] { "pending", "race", "dispatched" })
    {
        using var stop = new CancellationTokenSource();
        var source = new NpgsqlDataSource(job, timing);
        var target = new Registry(source, new QueueGate("synthetic"));
        if (timing == "race") source.OnCheckout = stop.Cancel;
        Task attempt = phase == "pulse"
            ? target.Pulse(job, 2, stop.Token)
            : target.Fail(job, "ARTIFACT", stop.Token);
        await source.Arrived.Task.WaitAsync(TimeSpan.FromSeconds(2));
        stop.Cancel();
        if (timing == "dispatched")
        {
            if (attempt.IsCompleted || source.Closed.Task.IsCompleted)
                throw new Exception("Abandoned SQL in flight");
            source.Reply.SetResult();
        }
        try
        {
            await attempt.WaitAsync(TimeSpan.FromSeconds(2));
            throw new Exception("Cancellation was ignored");
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { }
        // A provider can still succeed after a cancelled checkout has returned.
        if (timing == "pending") source.Reply.SetResult();
        await source.Closed.Task.WaitAsync(TimeSpan.FromSeconds(2));
        if (source.Closes != 1 || source.Commands != (timing == "dispatched" ? 1 : 0) ||
            source.Failures != 0 || source.State != "running" || source.Lease != job.Lease)
            throw new Exception("Unexpected checkout, command or job mutation");
        Console.WriteLine($"{phase} {timing} released");
    }
    return;
}
var runner = new Runner(registry, new Storage("synthetic"), NullLogger<Runner>.Instance);
// Reopen before the host exits. Otherwise process teardown could hide leaked handles.
void CheckReleased()
{
    foreach (var path in File.ReadAllLines("inputs.txt"))
    {
        if (!File.Exists(path)) continue;
        using var file = File.Open(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None);
    }
}
using var writer = cause == "busy"
    ? File.Open(File.ReadAllLines("inputs.txt").Last(), FileMode.Open, FileAccess.Write, FileShare.ReadWrite)
    : null;
Probe.Stage = stage;
Probe.Cause = cause;
Probe.Stop = host.Cancel;
var execution = runner.Execute(job, host.Token);
if (stage == "report")
{
    bool stopped = false;
    try { await execution.WaitAsync(TimeSpan.FromSeconds(15)); }
    catch (OperationCanceledException) when (host.IsCancellationRequested) { stopped = true; }
    CheckReleased();
    if (cause == "handoff")
    {
        if (Probe.Renewals < 2 || Probe.ReportReads != 38 || !Probe.ReportVerified)
            throw new Exception("Lease lost before verification returned");
        if (pool.Lease != Probe.Successor || pool.Inserts != 0 || pool.Results != 0 ||
            pool.Failures != 0 || pool.Commits != 0) throw new Exception("Stale result reached transaction");
    }
    else
    {
        if (Probe.Renewals < 2) throw new Exception("Lease not renewed during " + cause);
        if (cause.StartsWith("renew-"))
        {
            if (Probe.ReportReads != 38 || pool.State != "completed" || pool.Results != 1 ||
                pool.Inserts != 1 || pool.Commits != 1 || pool.Failures != 0)
                throw new Exception("Incomplete or repeated publication");
        }
        else
        {
            // Complete the blocked read only after the runner has released its inputs.
            int reads = Probe.ReportReads;
            var observing = Probe.LateReport ?? throw new Exception("Missing late read observer");
            if (observing.IsCompleted) throw new Exception("Report read was not held");
            Probe.Resume.SetResult();
            await observing.WaitAsync(TimeSpan.FromSeconds(3));
            if (Probe.ReportReads != reads || pool.Inserts != 0 || pool.Commits != 0 || pool.Results != 0)
                throw new Exception("Report read continued after revocation");
            if (cause == "deadline")
            {
                if (pool.State != "failed" || pool.Error != "TIME_LIMIT" || pool.Failures != 1)
                    throw new Exception("Lost deadline");
            }
            else if (cause == "cancel-variant")
            {
                if (stopped || pool.State != "cancelled" || pool.Failures != 0 || pool.Lease != null)
                    throw new Exception("Cancelled job changed");
            }
            else if (stopped != (cause == "stop") || pool.State != "running" || pool.Failures != 0 ||
                     pool.Lease != (stopped ? job.Lease : Probe.Successor))
                throw new Exception("Lost shutdown or successor state");
        }
    }
    Console.WriteLine($"{pool.State} {pool.Results}");
    return;
}
if (stage == "lease" || stage == "exit")
{
    bool stopped = false;
    try { await execution.WaitAsync(TimeSpan.FromSeconds(12)); }
    catch (OperationCanceledException) when (host.IsCancellationRequested) { stopped = true; }
    if (cause is "late" or "history-late" or "history-read" or "history-snapshot") Probe.Resume.SetResult();
    if (historyLease)
    {
        // Disposing the connection precedes the continuation in Open.
        // Observe the entire cleanup, including any late snapshot disposal.
        var cleanup = Probe.Cleanup ?? throw new Exception("Missing late input cleanup");
        await cleanup.WaitAsync(TimeSpan.FromSeconds(3));
        if (!Probe.HistoryClosed || Probe.LateEof != (cause is "history-late" or "history-read"))
            throw new Exception("Missing connection disposal or late successful history read");
        if (!Probe.FullHistoryQuery) throw new Exception("Filtered jobs before checking stored passports");
        if (!Probe.HistoryRequested || Probe.Renewals != 2 || !Probe.Reading.IsCancellationRequested ||
            Probe.OpenedSnapshot != (cause == "history-snapshot"))
            throw new Exception("History lease, cancellation, or snapshot boundary changed");
    }
    if (!historyLease || cause == "history-snapshot")
        await Probe.Closed.Task.WaitAsync(TimeSpan.FromSeconds(3));
    CheckReleased();
    if (stage == "exit")
    {
        if (cause.StartsWith("kill-error") && !ReferenceEquals(Probe.Primary, Probe.KillError))
            throw new Exception("Lost the original kill error");
        if (!stopped || !Probe.Waited || Probe.Sent || Probe.TimedOut != (cause == "timeout") ||
            pool.Lease != job.Lease || pool.Failures != 0 || pool.Inserts != 0)
            throw new Exception("Invalid worker shutdown");
    }
    else if (cause == "renew")
    {
        if (Probe.Renewals < 2 || pool.State != "completed" || pool.Results != 1)
            throw new Exception("Missing renewal or publication");
    }
    else if ((cause == "history-lost" ? pool.Lease != null || pool.State != "cancelled" : pool.Lease != Probe.Successor) ||
             pool.Failures != 0 || pool.Inserts != 0 ||
             Probe.Started != (cause == "send") || Probe.Sent ||
             (cause is "lost" or "late" && !Probe.Reading.IsCancellationRequested))
        throw new Exception("Old attempt retained ownership");
    Console.WriteLine($"{pool.State} {Probe.Started} {Probe.Sent}");
    return;
}
if (stage is "snapshot" or "collision")
{
    await execution.WaitAsync(TimeSpan.FromSeconds(15));
    if (stage == "collision")
    {
        if (!Probe.Invalid || pool.Inserts != 0 || pool.Commits != 0 || pool.Results != 0)
            throw new Exception("Invalid reply was not rejected before publication");
        if (cause == "lost" && (pool.Lease != Probe.Successor || pool.Failures != 0))
            throw new Exception("Stale failure affected the new attempt");
    }
    if (cause is "null-day" or "extra-field" or "numeric-string" or "invalid-grid" ||
        cause.StartsWith("research-day:", StringComparison.Ordinal))
    {
        if (Probe.HistoryRequested || Probe.InputsRequested || Probe.Started || Probe.Sent)
            throw new Exception($"Invalid job reached history={Probe.HistoryRequested}, inputs={Probe.InputsRequested}, start={Probe.Started}, send={Probe.Sent}");
    }
    if (cause == "count-conflict" &&
        (pool.Rollbacks != 1 || pool.Updates != 1 || pool.Commits != 0 || pool.Active))
        throw new Exception("Conflicting variant count did not roll back");
    writer?.Dispose();
    CheckReleased();
    Console.WriteLine($"{pool.State} {pool.Error ?? "-"} {pool.Inserts} {pool.Results}");
    return;
}
var reached = await Task.WhenAny(pool.Arrived.Task, execution).WaitAsync(TimeSpan.FromSeconds(10));
if (reached != pool.Arrived.Task || execution.IsCompleted || pool.Results != 0 || pool.State != "running")
    throw new Exception($"Did not reach pending {stage} in an unpublished transaction");
if (cause == "shutdown") host.Cancel();
if (cause == "deadline") CaptureDeadline.Attempt.Cancel();
bool commit = stage == "commit" || cause == "none";
if (stage == "commit" && execution.IsCompleted) throw new Exception("Abandoned a pending commit");
// A cancelled INSERT or UPDATE must unblock through its token, without a reply.
// At the pre-commit boundary emulate a driver which has just returned a successful row count.
if (commit || stage == "before-commit") pool.Reply.SetResult();
bool shutdown = false;
try { await execution.WaitAsync(TimeSpan.FromSeconds(5)); }
catch (OperationCanceledException) when (host.IsCancellationRequested) { shutdown = true; }

// A caller that only cancelled its own WaitAsync could have returned with
// a query still in flight. Inspect this before allowing a late driver reply.
if (Volatile.Read(ref pool.InFlight) != 0)
    throw new Exception($"Unfinished SQL at {stage} / {cause}");
if (!commit && stage is "insert" or "update")
{
    int expectedWrites = stage == "insert" ? 0 : 1;
    pool.Reply.SetResult();
    if (pool.Writes != expectedWrites) throw new Exception("Cancelled write resumed");
}
if (shutdown != (!commit && cause == "shutdown") || pool.Commits != (commit ? 1 : 0) ||
    pool.Rollbacks != (commit ? 0 : 1) || pool.Inserts != 1 || pool.Updates != (stage == "insert" ? 0 : 1) ||
    pool.Failures != (!commit && cause == "deadline" ? 1 : 0) || pool.Active ||
    pool.Lease != (shutdown ? job.Lease : null))
    throw new Exception($"Unexpected terminal state for {stage} / {cause}");
CheckReleased();
Console.WriteLine($"{(pool.Commits == 1 ? "commit" : "rollback")} {pool.State} {pool.Error ?? "-"} {pool.Results}");

// Hooks in the disposable test copy. Gate the last read, observe actual
// launch and dispatch separately, and delay confirmation of the parent exit.
static class Probe
{
    internal static readonly TaskCompletionSource GateBlocked = new(TaskCreationOptions.RunContinuationsAsynchronously);
    internal static string Stage = "", Cause = "";
    internal static Action Stop = null!;
    internal static readonly Guid Successor = Guid.NewGuid();
    internal static readonly TaskCompletionSource Resume = new(TaskCreationOptions.RunContinuationsAsynchronously);
    internal static readonly TaskCompletionSource Closed = new(TaskCreationOptions.RunContinuationsAsynchronously);
    internal static Task? Cleanup;
    internal static bool HistoryClosed, LateEof;
    internal static volatile bool OpenedSnapshot, FullHistoryQuery;
    internal static CancellationToken Reading;
    internal static int Renewals;
    internal static volatile bool HistoryRequested, InputsRequested, Waiting, Ready, Started, Sent, Waited, TimedOut;

    internal static bool Invalid;

    internal static void Rejected()
    {
        Invalid = true;
        if (Stage == "collision" && Cause == "deadline") CaptureDeadline.Attempt.Cancel();
    }

    internal static void AfterStop()
    {
        // Inject cleanup failures after the real child has been stopped.
        if (Stage != "collision" || !Invalid) return;
        if (Cause == "stop-win32") throw new System.ComponentModel.Win32Exception(5);
        if (Cause == "stop-io") throw new IOException("Exit check failed");
    }

    internal static async Task<bool> ReadHistory(System.Data.Common.DbDataReader reader, CancellationToken token)
    {
        if (Cause is not ("history-late" or "history-read")) return await reader.ReadAsync(token);
        if (Cause == "history-read")
        {
            Reading = token;
            Waiting = true;
            await Resume.Task;
            Waiting = false;
        }
        // A driver can report EOF after revocation. A cancelled read here
        // would hide a missing guard between Previous and Inputs.
        var more = await reader.ReadAsync(CancellationToken.None);
        LateEof = !more && token.IsCancellationRequested;
        return more;
    }

    internal static async Task Snapshot(CancellationToken token)
    {
        if (Stage == "lease" && Cause is "renew" or "lost" or "late" or "history-snapshot")
        {
            Reading = token;
            Waiting = true;
            // "late" emulates a successful open racing cancellation.
            await Resume.Task.WaitAsync(Cause is "late" or "history-snapshot" ? CancellationToken.None : token);
            Waiting = false;
        }
        Ready = true;
    }

    internal static Task? LateReport { get; set; }
    internal static int ReportReads;
    internal static volatile bool ReportVerified;

    internal static void ReportRead(string name)
    {
        if (Stage != "report") return;
        Interlocked.Increment(ref ReportReads);
        string phase = name switch { "summary" or "bootstrap" => name, _ => "variant" };
        bool hold = Cause switch
        {
            "handoff" => phase == "bootstrap",
            _ when Cause.Contains('-') => Cause.EndsWith("-" + phase),
            _ => phase == "variant"
        };
        if (Resume.Task.IsCompleted || !hold) return;
        Waiting = true;
        // File reads can complete late even when the cancellation token is set.
        if (!Resume.Task.Wait(TimeSpan.FromSeconds(6))) throw new TimeoutException("Report read stalled");
        Waiting = false;
        if (Cause == "error-variant") throw new IOException("Late read error");
    }

    internal static bool Renew()
    {
        if (Stage == "exit" && Started) Stop();
        if (Stage == "report")
        {
            // Even the last file can take multiple renewals. Only the pulse
            // after ReadWithLease returned a verified report must lose ownership.
            if (Cause == "handoff" && ReportVerified) return false;
            if (Waiting && ++Renewals == 2)
            {
                if (Cause == "handoff" || Cause.StartsWith("renew-")) Resume.SetResult();
                else if (Cause == "stop") Stop();
                else if (Cause == "deadline") CaptureDeadline.Attempt.Cancel();
                else return false;
            }
            return true;
        }
        if (Stage != "lease") return true;
        if (Waiting && ++Renewals == 2)
        {
            if (Cause != "renew") return false;
            Resume.SetResult();
        }
        if (Cause == "start" && Ready || Cause == "send" && Started) return false;
        return true;
    }

    internal static Process? Start(ProcessStartInfo start)
    {
        Started = true;
        return Process.Start(start);
    }

    internal static Task<bool> Send(Process worker, string request)
    {
        Sent = true;
        return WorkerPipe.Send(worker, request);
    }

    internal static readonly AggregateException KillError = new(new IOException("Tree termination failed"));
    internal static Exception? Primary;

    internal static void Kill(Process worker)
    {
        if (Cause.StartsWith("kill-error") && !worker.HasExited) throw KillError;
        worker.Kill(entireProcessTree: true);
    }

    internal static async Task Exit(Process worker, CancellationToken token)
    {
        if (Cause.StartsWith("kill-error"))
        {
            // The real child is alive, waiting for stdin. Let it exit on EOF.
            if (worker.HasExited || Closed.Task.IsCompleted) throw new Exception("Premature release");
            await Task.Delay(120, token);
            worker.StandardInput.Close();
            await worker.WaitForExitAsync(token);
            Waited = !Closed.Task.IsCompleted;
            if (Cause == "kill-error-and-wait") throw new IOException("Secondary wait error");
            return;
        }
        await worker.WaitForExitAsync(token);
        if (Stage != "exit") return;
        if (!token.CanBeCanceled || token.IsCancellationRequested) throw new Exception("Invalid grace period");
        try { await Task.Delay(Cause == "timeout" ? Timeout.Infinite : 100, token); }
        catch (OperationCanceledException) { TimedOut = true; throw; }
        finally { Waited = !Closed.Task.IsCompleted; }
    }
}

static class CaptureDeadline
{
    internal static CancellationTokenSource Attempt { get; private set; } = null!;
    internal static CancellationTokenSource CreateLinkedTokenSource(CancellationToken host) =>
        Attempt = CancellationTokenSource.CreateLinkedTokenSource(host);
}

static class RegistryAccess
{
    public static Task<string> Check(NpgsqlConnection db, string database, bool requireWrites, bool requireTemp)
        => throw new NotSupportedException();
}

namespace Npgsql
{
    // Model only the calls made by Runner.Execute. Pending writes belong to the
    // transaction and never become visible through the pool before commit.
    sealed class NpgsqlDataSource(Work job, string stage)
    {
        public readonly TaskCompletionSource Arrived = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public readonly TaskCompletionSource Reply = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public int Inserts, Updates, Commits, Rollbacks, Failures, Results, InFlight, Writes;
        public string State = "running";
        public string? Error;
        public Guid? Lease = job.Lease;
        public bool Active;

        public readonly TaskCompletionSource Closed = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public int Opens, Closes, Commands;
        public Action? OnCheckout;
        public NpgsqlCommand CreateCommand(string sql) => new(sql, new NpgsqlConnection(this));
        public ValueTask<NpgsqlConnection> OpenConnectionAsync(CancellationToken token = default)
        {
            Interlocked.Increment(ref Opens);
            token.ThrowIfCancellationRequested();
            if (stage == "pending") return DelayedCheckout();
            if (stage == "race")
            {
                Arrived.SetResult();
                OnCheckout!();
            }
            return ValueTask.FromResult(new NpgsqlConnection(this));
        }
        async ValueTask<NpgsqlConnection> DelayedCheckout()
        {
            await Pause("pending", CancellationToken.None);
            return new NpgsqlConnection(this);
        }

        public async Task<System.Data.Common.DbDataReader> ClaimRow(CancellationToken token)
        {
            await Pause("claim", token);
            await Pause("claim-ready", CancellationToken.None);
            var row = new System.Data.DataTable();
            row.Columns.Add("id", typeof(Guid));
            row.Columns.Add("spec");
            row.Columns.Add("dataset");
            row.Rows.Add(job.Id, job.Spec, job.Dataset);
            return row.CreateDataReader();
        }

        public void CheckLease(List<object> values)
        {
            if (!Equals(values[0], job.Id) || !Equals(values[1], Lease))
                throw new Exception("Wrong attempt");
        }

        public Task Pause(string point, CancellationToken token)
        {
            if (point != stage) return Task.CompletedTask;
            Arrived.SetResult();
            return Reply.Task.WaitAsync(token);
        }
    }

    sealed class NpgsqlConnection(NpgsqlDataSource pool) : IAsyncDisposable
    {
        public NpgsqlDataSource Pool => pool;
        public ValueTask<Transaction> BeginTransactionAsync(CancellationToken token = default)
        {
            token.ThrowIfCancellationRequested();
            pool.Active = true;
            return ValueTask.FromResult(new Transaction(this));
        }
        public bool History;
        public ValueTask DisposeAsync()
        {
            Interlocked.Increment(ref pool.Closes);
            pool.Closed.TrySetResult();
            if (History) Probe.HistoryClosed = true;
            return ValueTask.CompletedTask;
        }
    }

    sealed class Transaction(NpgsqlConnection connection) : IAsyncDisposable
    {
        public NpgsqlConnection Connection => connection;
        public string? Fingerprint, Digest;
        public int Variants;
        public bool Finished;
        public bool Claim;
        public async Task CommitAsync(CancellationToken token = default)
        {
            var pool = connection.Pool;
            if (Claim)
            {
                if (!pool.Active || token.CanBeCanceled) throw new Exception("Invalid claim commit");
                await pool.Pause("claim-commit", token);
                pool.Commits++;
                pool.Active = false;
                return;
            }
            if (!Finished || !pool.Active || token.CanBeCanceled) throw new Exception("Invalid commit");
            await pool.Pause("commit", token);
            pool.Results++;
            pool.State = "completed";
            pool.Lease = null;
            pool.Commits++;
            pool.Active = false;
        }
        public ValueTask DisposeAsync()
        {
            var pool = connection.Pool;
            if (pool.Active) pool.Rollbacks++;
            pool.Active = false;
            return ValueTask.CompletedTask;
        }
    }

    sealed class Parameters : List<object>
    {
        public void AddWithValue(object value) => Add(value);
    }

    sealed class NpgsqlCommand(string sql, NpgsqlConnection db, Transaction? transaction = null) : IAsyncDisposable
    {
        public readonly Parameters Parameters = new();
        public async Task<int> ExecuteNonQueryAsync(CancellationToken token = default)
        {
            var pool = db.Pool;
            Interlocked.Increment(ref pool.Commands);
            await pool.Pause("dispatched", CancellationToken.None);
            token.ThrowIfCancellationRequested();
            if (transaction == null)
            {
                pool.CheckLease(Parameters);
                if (sql.StartsWith("update search_job set progress="))
                {
                    if (Probe.Renew()) return 1;
                    if (Probe.Cause is "history-lost" or "cancel-variant")
                    {
                        pool.State = "cancelled";
                        pool.Lease = null;
                        return 0;
                    }
                    pool.Lease = Probe.Successor;
                    return 0;
                }
                if (!sql.Contains("state='failed'") || pool.Active) throw new Exception("Unexpected write");
                if (Probe.Stage == "collision" && Probe.Invalid && Probe.Cause == "lost")
                {
                    if (!sql.Contains("where id=$1 and lease=$2 and state='running'"))
                        throw new Exception("Unguarded failure");
                    // Replacement between dispatch and execution of the guarded UPDATE.
                    pool.Lease = Probe.Successor;
                    return 0;
                }
                pool.Failures++;
                pool.State = "failed";
                pool.Lease = null;
                pool.Error = (string)Parameters[2];
                return 1;
            }
            if (!pool.Active || transaction.Connection != db) throw new Exception("Different transaction");
            if (sql.StartsWith("update search_job set state=case"))
            {
                await pool.Pause("recover", token);
                return 0;
            }
            Interlocked.Increment(ref pool.InFlight);
            try
            {
                await Write(pool, transaction, token);
                if (transaction.Finished && Probe.Cause == "count-conflict") return 0;
                pool.Writes++;
                return 1;
            }
            finally { Interlocked.Decrement(ref pool.InFlight); }
        }

        async Task Write(NpgsqlDataSource pool, Transaction tx, CancellationToken token)
        {
            if (sql.StartsWith("insert into search_result"))
            {
                pool.Inserts++;
                await pool.Pause("insert", token);
                tx.Fingerprint = (string)Parameters[0];
                tx.Digest = (string)Parameters[1];
                tx.Variants = (int)Parameters[2];
                return;
            }
            pool.CheckLease(Parameters);
            if (!sql.StartsWith("update search_job set state='completed'") ||
                !sql.Contains("fingerprint=$3 and digest=$4 and variants=$5") ||
                !Equals(tx.Fingerprint, Parameters[2]) || !Equals(tx.Digest, Parameters[3]) ||
                !Equals(tx.Variants, Parameters[4]))
                throw new Exception("Unexpected result");
            pool.Updates++;
            await pool.Pause("update", token);
            tx.Finished = true;
            await pool.Pause("before-commit", CancellationToken.None);
        }

        public async Task<System.Data.Common.DbDataReader> ExecuteReaderAsync(CancellationToken token = default)
        {
            Interlocked.Increment(ref db.Pool.Commands);
            if (sql.StartsWith("update search_job set state='running'") && transaction != null &&
                transaction.Connection == db && db.Pool.Active)
            {
                transaction.Claim = true;
                return await db.Pool.ClaimRow(token);
            }
            if (Probe.Stage != "lease" || !Probe.Cause.StartsWith("history-", StringComparison.Ordinal))
                throw new NotSupportedException();
            // The production reader must see even a damaged last passport and an orphaned job.
            var normalized = string.Join(' ', sql.ToLowerInvariant().Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
            Probe.FullHistoryQuery = normalized.Contains("left join search_result") &&
                normalized.TrimEnd(';').EndsWith(" where j.state='completed'", StringComparison.Ordinal);
            db.History = true;
            if (Probe.Cause is "history-lost" or "history-late")
            {
                Probe.Reading = token;
                Probe.Waiting = true;
                // Simulate both a driver that honours cancellation and a late reply.
                await Probe.Resume.Task.WaitAsync(Probe.Cause == "history-late" ? CancellationToken.None : token);
                Probe.Waiting = false;
            }
            return new System.Data.DataTable().CreateDataReader();
        }
        public Task<object?> ExecuteScalarAsync(CancellationToken token = default) => throw new NotSupportedException();
        public ValueTask DisposeAsync() => ValueTask.CompletedTask;
    }

    sealed class NpgsqlException : Exception;
}
