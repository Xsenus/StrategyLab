using System.Diagnostics;
using System.Security.Cryptography;
using System.Text.Json;
using StrategyLab.Data;

// Local development only. Nothing in this experiment can enqueue validation jobs.
sealed class EvolutionStudy(Storage storage, QueueGate gate, bool test)
{
    readonly object sync = new();
    Task<bool>? work;
    string? target;

    public static bool Valid(string asset, string frame) =>
        asset is "BTC" or "ETH" or "BNB" or "XRP" or "LTC" or "ADA"
        && frame is "1h" or "4h" or "1d";

    public static bool Valid(string asset, string frame, string through)
    {
        if (frame is not ("5m" or "15m" or "30m" or "1h" or "4h" or "1d")
            || !DateOnly.TryParseExact(through + "-01", "yyyy-MM-dd",
                System.Globalization.CultureInfo.InvariantCulture, System.Globalization.DateTimeStyles.None, out var end))
            return false;
        bool early = Valid(asset, "1h") || asset == "TRX";
        if (end.Year == 2026 && end.Month >= (frame == "1d" ? 11 : 6) && end.Month <= 11)
            return early || asset is "SOL" or "DOGE" or "LINK" or "AVAX" or "NEAR";
        return early && end >= (frame == "1d" ? new DateOnly(2019, 5, 1) : new DateOnly(2018, 12, 1))
            && end.Year <= 2020;
    }

    public static bool Valid(string asset, string frame, string through, int slip) =>
        slip is >= 0 and <= 100 && Valid(asset, frame, through);

    static string Key(string asset, string frame, string? through, int? slip)
    {
        if (through is null) return $"{asset}-{frame}";
        return slip is null ? $"{asset}-{frame}-{through}" : $"{asset}-{frame}-{through}-s{slip}";
    }

    internal static byte[] Read(string directory, string name, int max)
    {
        var path = Path.Combine(directory, name);
        if ((File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0 ||
            (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new InvalidDataException();
        using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
        if (!SnapshotFiles.IsSingleRegularFile(stream.SafeFileHandle) || stream.Length > max)
            throw new InvalidDataException();
        var bytes = new byte[(int)stream.Length];
        stream.ReadExactly(bytes);
        return bytes;
    }

    public object State(string asset, string frame, string? through = null, int? slip = null)
    {
        var folder = Path.Combine(storage.Root, slip != null ? "capital" : through is null ? "evolution" : "intraday");
        var schema = slip != null ? "capital-regimes-v1" : through is null ? "evolution-walk-v1" : "intraday-islands-v1";
        string key = Key(asset, frame, through, slip);
        string? digest = null;
        JsonElement? report = null;
        if (!test && Directory.Exists(folder))
        {
            if ((File.GetAttributes(folder) & FileAttributes.ReparsePoint) != 0)
                throw new InvalidDataException();
            var latest = Path.Combine(folder, "latest");
            try { digest = System.Text.Encoding.ASCII.GetString(Read(latest, key, 64)); }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
            if (digest != null)
            {
                var studies = Path.Combine(folder, "studies");
                if (!Storage.IsDigest(digest) || (File.GetAttributes(studies) & FileAttributes.ReparsePoint) != 0)
                    throw new InvalidDataException();
                var bytes = Read(Path.Combine(studies, digest), "report.json", (slip != null ? 2 : 1) * 1024 * 1024);
                if (Convert.ToHexStringLower(SHA256.HashData(bytes)) != digest)
                    throw new InvalidDataException();
                var parsed = JsonElement.Parse(bytes, new JsonDocumentOptions { AllowDuplicateProperties = false });
                try
                {
                    var plan = parsed.GetProperty("plan");
                    if (plan.GetProperty("schema").GetString() != schema
                        || (slip != null && (!plan.GetProperty("slipBps").TryGetInt32(out int reportSlip) || reportSlip != slip))
                        || (through != null && plan.GetProperty("through").GetString() != through)
                        || plan.GetProperty("symbol").GetString() != asset + "/USDT"
                        || plan.GetProperty("frame").GetString() != frame
                        || parsed.GetProperty("folds").GetArrayLength() != (through is null ? 4 : 3))
                        throw new InvalidDataException();
                }
                catch (Exception ex) when (ex is InvalidOperationException or KeyNotFoundException)
                {
                    throw new InvalidDataException("Invalid evolution report", ex);
                }
                report = parsed;
            }
        }
        lock (sync)
            return new { report, digest, enabled = !test,
                running = work is { IsCompleted: false } ? target : null,
                failed = target == key && work is { IsCompletedSuccessfully: true, Result: false } };
    }

    public bool Start(string asset, string frame, int seed, CancellationToken stop, string? through = null, int? slip = null)
    {
        lock (sync)
        {
            if (test || !(through is null ? Valid(asset, frame) : Valid(asset, frame, through))
                || (slip != null && (through is null || slip is < 0 or > 100))
                || seed < 0 || work is { IsCompleted: false }) return false;
            target = Key(asset, frame, through, slip);
            work = Execute(asset, frame, seed, stop, through, slip);
            return true;
        }
    }

    public Task Drain()
    {
        lock (sync) return (Task?)work ?? Task.CompletedTask;
    }

    async Task<bool> Execute(string asset, string frame, int seed, CancellationToken stop, string? through, int? slip)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop);
        timeout.CancelAfter(TimeSpan.FromMinutes(10));
        var token = timeout.Token;
        try
        {
            var script = slip != null ? "src/capital.py" : through is null ? "src/evolution.py" : "src/intraday.py";
            var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python")
            {
                UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                ArgumentList = { "-B", "-E", "-s", "-X", "utf8", script, "--root", storage.Root,
                    "run", "--asset", asset, "--frame", frame, "--seed", seed.ToString(System.Globalization.CultureInfo.InvariantCulture) }
            };
            if (through != null)
            {
                start.ArgumentList.Add("--through");
                start.ArgumentList.Add(through);
            }
            if (slip.HasValue)
            {
                start.ArgumentList.Add("--slip-bps");
                start.ArgumentList.Add(slip.Value.ToString(System.Globalization.CultureInfo.InvariantCulture));
            }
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
                if (!worker.HasExited) worker.Kill(entireProcessTree: true);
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
