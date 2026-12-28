using System.Diagnostics;
using System.Security.Cryptography;
using System.Text.Json;
using StrategyLab.Data;

// Local development only. Nothing in this experiment can enqueue validation jobs.
sealed class EvolutionStudy(Storage storage, QueueGate gate, bool test)
{
    readonly string folder = Path.Combine(storage.Root, "evolution");
    readonly object sync = new();
    Task<bool>? work;
    string? target;

    public static bool Valid(string asset, string frame) =>
        asset is "BTC" or "ETH" or "BNB" or "XRP" or "LTC" or "ADA"
        && frame is "1h" or "4h" or "1d";

    static byte[] Read(string directory, string name, int max)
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

    public object State(string asset, string frame)
    {
        string key = $"{asset}-{frame}";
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
                var bytes = Read(Path.Combine(studies, digest), "report.json", 1024 * 1024);
                if (Convert.ToHexStringLower(SHA256.HashData(bytes)) != digest)
                    throw new InvalidDataException();
                var parsed = JsonElement.Parse(bytes, new JsonDocumentOptions { AllowDuplicateProperties = false });
                try
                {
                    var plan = parsed.GetProperty("plan");
                    if (plan.GetProperty("schema").GetString() != "evolution-walk-v1"
                        || plan.GetProperty("symbol").GetString() != asset + "/USDT"
                        || plan.GetProperty("frame").GetString() != frame
                        || parsed.GetProperty("folds").GetArrayLength() != 4)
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

    public bool Start(string asset, string frame, int seed, CancellationToken stop)
    {
        lock (sync)
        {
            if (test || !Valid(asset, frame) || seed < 0 || work is { IsCompleted: false }) return false;
            target = $"{asset}-{frame}";
            work = Execute(asset, frame, seed, stop);
            return true;
        }
    }

    public Task Drain()
    {
        lock (sync) return (Task?)work ?? Task.CompletedTask;
    }

    async Task<bool> Execute(string asset, string frame, int seed, CancellationToken stop)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop);
        timeout.CancelAfter(TimeSpan.FromMinutes(10));
        var token = timeout.Token;
        try
        {
            var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python")
            {
                UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                ArgumentList = { "-B", "-E", "-s", "-X", "utf8", "src/evolution.py", "--root", storage.Root,
                    "run", "--asset", asset, "--frame", frame, "--seed", seed.ToString(System.Globalization.CultureInfo.InvariantCulture) }
            };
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
