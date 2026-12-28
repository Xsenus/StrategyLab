using System.Diagnostics;
using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using StrategyLab.Data;

// The forward simulator is independent of the registered paper admission workflow.
sealed class FleetStudy(Storage storage, QueueGate gate, bool test, CancellationToken shutdown)
{
    readonly string root = Path.Combine(storage.Root, "fleet");
    readonly object sync = new();
    Task<bool>? research;
    Task<bool>? live;
    CancellationTokenSource? stop;
    string? target, session;
    bool stopped;

    static bool Valid(string symbols, string frame)
    {
        var assets = symbols.Split('-');
        return assets.Length is >= 2 and <= 12 && frame is "5m" or "15m" or "30m" or "1h" or "4h"
            && assets.All(a => EvolutionStudy.Valid(a, frame, "2026-11"))
            && assets.SequenceEqual(assets.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal));
    }

    static void Regular(string directory)
    {
        if ((File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0)
            throw new InvalidDataException("Unexpected study directory");
    }

    static JsonElement Parse(byte[] bytes) =>
        JsonElement.Parse(bytes, new JsonDocumentOptions { AllowDuplicateProperties = false });

    public IResult Sessions()
    {
        var items = new List<object>();
        var folder = Path.Combine(root, "paper");
        if (test || !Directory.Exists(folder)) return Results.Ok(items);
        Regular(root);
        Regular(folder);
        foreach (var directory in new DirectoryInfo(folder).EnumerateDirectories()
            .Where(d => Storage.IsDigest(d.Name) && !d.Attributes.HasFlag(FileAttributes.ReparsePoint))
            .OrderByDescending(d => d.LastWriteTimeUtc).Take(100))
        {
            try
            {
                var data = Parse(EvolutionStudy.Read(directory.FullName, "status.json", 512 * 1024));
                if (data.GetProperty("study").GetString() != directory.Name ||
                    data.GetProperty("session").ValueKind != JsonValueKind.Object) continue;
                var entry = data.GetProperty("session");
                var symbols = string.Join("-", entry.GetProperty("assets").EnumerateArray().Select(a => a.GetString()));
                var frame = entry.GetProperty("frame").GetString();
                if (frame != null && Valid(symbols, frame))
                    items.Add(new { digest = directory.Name, symbols, frame, startedMs = entry.GetProperty("startedMs").GetInt64() });
            }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException or InvalidDataException
                or JsonException or InvalidOperationException or KeyNotFoundException or FormatException)
            {
                // A missing or malformed summary should not hide other sessions.
            }
        }
        return Results.Ok(items);
    }

    public IResult State(string symbols, string frame, string? study)
    {
        if (!Valid(symbols, frame) || (study != null && !Storage.IsDigest(study))) return Results.BadRequest();
        var key = symbols + "-" + frame;
        string? digest = null;
        JsonElement? report = null;
        if (!test && Directory.Exists(root))
        {
            Regular(root);
            try
            {
                digest = study ?? Encoding.ASCII.GetString(EvolutionStudy.Read(Path.Combine(root, "latest"), key, 64));
            }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
            if (digest != null)
            {
                if (!Storage.IsDigest(digest)) throw new InvalidDataException();
                var studies = Path.Combine(root, "studies");
                if (study != null && !File.Exists(Path.Combine(studies, digest, "report.json"))) return Results.NotFound();
                Regular(studies);
                var raw = EvolutionStudy.Read(Path.Combine(studies, digest), "report.json", 3 * 1024 * 1024);
                if (Convert.ToHexStringLower(SHA256.HashData(raw)) != digest) throw new InvalidDataException();
                var data = Parse(raw);
                var plan = data.GetProperty("plan");
                if (plan.GetProperty("frame").GetString() != frame ||
                    !plan.GetProperty("assets").EnumerateArray().Select(x => x.GetString()).SequenceEqual(symbols.Split('-')))
                {
                    if (study != null) return Results.BadRequest();
                    throw new InvalidDataException();
                }
                if (plan.GetProperty("schema").GetString() != "fleet-walk-v1" || data.GetProperty("folds").GetArrayLength() != 3)
                    throw new InvalidDataException();
                report = data;
            }
        }
        lock (sync) return Results.Ok(new { enabled = !test, digest, report,
            running = research is { IsCompleted: false } ? target : null,
            failed = target == key && research is { IsCompletedSuccessfully: true, Result: false },
            watching = live is { IsCompleted: false } ? session : null });
    }

    public IResult Paper(string digest)
    {
        if (!Storage.IsDigest(digest)) return Results.BadRequest();
        JsonElement? status = null;
        if (!test)
        {
            try
            {
                Regular(root);
                var folder = Path.Combine(root, "paper");
                Regular(folder);
                var current = Parse(EvolutionStudy.Read(Path.Combine(folder, digest), "status.json", 512 * 1024));
                if (current.GetProperty("study").GetString() != digest) throw new InvalidDataException();
                status = current;
            }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
        }
        lock (sync) return Results.Ok(new { status,
            watching = live is { IsCompleted: false } ? session : null,
            failed = session == digest && !stopped && live is { IsCompletedSuccessfully: true, Result: false } });
    }

    public async Task<IResult> Research(string symbols, string frame, int trials, int seed)
    {
        if (!Valid(symbols, frame) || trials is < 12 or > 48 || seed < 0) return Results.BadRequest();
        if (test || await gate.IsStopped()) return Results.Conflict();
        lock (sync)
        {
            if (research is { IsCompleted: false }) return Results.Conflict();
            target = symbols + "-" + frame;
            research = Execute("src/fleet.py", ["run", "--assets", symbols.Replace('-', ','), "--frame", frame,
                "--trials", trials.ToString(CultureInfo.InvariantCulture), "--seed", seed.ToString(CultureInfo.InvariantCulture)], shutdown, false);
            return Results.Accepted();
        }
    }

    public async Task<IResult> Control(string digest, string command)
    {
        if (!Storage.IsDigest(digest) || command is not ("start" or "fresh" or "stop")) return Results.BadRequest();
        if (test) return Results.Conflict();
        if (command == "stop")
        {
            lock (sync)
            {
                if (session != digest || live is not { IsCompleted: false }) return Results.Conflict();
                stopped = true;
                stop!.Cancel();
                return Results.Accepted();
            }
        }
        if (await gate.IsStopped()) return Results.Conflict();
        if (!File.Exists(Path.Combine(root,"studies",digest,"report.json"))) return Results.NotFound();
        lock (sync)
        {
            if (live is { IsCompleted: false }) return Results.Conflict();
            stop?.Dispose();
            stop = CancellationTokenSource.CreateLinkedTokenSource(shutdown);
            session = digest;
            stopped = false;
            live = Execute("src/fleet_paper.py", command == "fresh" ? ["watch",digest,"--fresh"] : ["watch",digest], stop.Token, true);
            return Results.Accepted();
        }
    }

    public Task Drain()
    {
        lock (sync) return Task.WhenAll((Task?)research ?? Task.CompletedTask, (Task?)live ?? Task.CompletedTask);
    }

    async Task<bool> Execute(string script, string[] arguments, CancellationToken cancel, bool monitor)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancel);
        if (!monitor) timeout.CancelAfter(TimeSpan.FromMinutes(30));
        var token = timeout.Token;
        try
        {
            var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python")
            {
                UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                ArgumentList = { "-B", "-E", "-s", "-X", "utf8", script, "--root", storage.Root }
            };
            foreach (var arg in arguments) start.ArgumentList.Add(arg);
            start.Environment.Clear();
            foreach (var key in new[] { "SystemRoot", "WINDIR", "TMP", "TEMP" })
                if (Environment.GetEnvironmentVariable(key) is string value) start.Environment[key] = value;
            start.Environment["OPENBLAS_NUM_THREADS"] = "1";
            using var worker = new Process { StartInfo = start };
            using (var admission = await gate.Enter(token))
            {
                if (admission.Length != 0) return false;
                token.ThrowIfCancellationRequested();
                worker.Start();
            }
            try
            {
                var output = worker.StandardOutput.ReadToEndAsync(token);
                var error = worker.StandardError.ReadToEndAsync(token);
                await worker.WaitForExitAsync(token);
                await Task.WhenAll(output, error);
                return worker.ExitCode == 0;
            }
            finally
            {
                if (!worker.HasExited)
                {
                    worker.Kill(entireProcessTree: true);
                    await worker.WaitForExitAsync();
                }
            }
        }
        catch (Exception ex) when (ex is OperationCanceledException or IOException or InvalidDataException
                                   or UnauthorizedAccessException or TimeoutException
                                   or System.ComponentModel.Win32Exception or InvalidOperationException)
        {
            return false;
        }
    }
}
