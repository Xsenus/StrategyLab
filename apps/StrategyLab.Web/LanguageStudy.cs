using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using StrategyLab.Data;

// A separate development experiment. Never creates a validation or registry job.
sealed class LanguageStudy(Storage storage, QueueGate gate, bool test)
{
    readonly string directory = Path.Combine(storage.Root, "language");
    readonly object sync = new();
    Task<bool>? active;
    public bool Enabled => !test && OperatingSystem.IsWindows() && File.Exists("language.local.enabled");
    bool Ready => Enabled && File.Exists(Path.Combine(storage.Root, "language-assets", "llama.zip"))
        && File.Exists(Path.Combine(storage.Root, "language-assets", "qwen.gguf"));

    static void Direct(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0) throw new InvalidDataException();
    }

    static byte[] Read(string file, int limit)
    {
        Direct(file);
        using var stream = File.OpenRead(file);
        if (!SnapshotFiles.IsSingleRegularFile(stream.SafeFileHandle) || stream.Length > limit)
            throw new InvalidDataException();
        var bytes = new byte[checked((int)stream.Length)];
        stream.ReadExactly(bytes);
        return bytes;
    }

    JsonElement Package(string section, string day, string name, out string hash)
    {
        var parent = Path.Combine(directory, section);
        Direct(parent);
        var path = Path.Combine(parent, day);
        Direct(path);
        hash = System.Text.Encoding.ASCII.GetString(Read(Path.Combine(path, "sha256"), 64));
        var bytes = Read(Path.Combine(path, name), name == "plan.json" ? 1024 * 1024 : 128 * 1024);
        if (!Storage.IsDigest(hash) ||
            Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(bytes)) != hash)
            throw new InvalidDataException();
        var json = JsonElement.Parse(bytes, new JsonDocumentOptions { AllowDuplicateProperties = false });
        if (!json.TryGetProperty("day", out var date) || date.GetString() != day)
            throw new InvalidDataException();
        return json;
    }

    public object State()
    {
        List<JsonElement> reports = [];
        var folder = Path.Combine(directory, "reports");
        if (!test && Directory.Exists(folder))
        {
            Direct(directory);
            Direct(folder);
            foreach (var day in Directory.EnumerateDirectories(folder).Select(p => Path.GetFileName(p))
                .Where(d => DateOnly.TryParseExact(d, "yyyy-MM-dd", CultureInfo.InvariantCulture,
                    DateTimeStyles.None, out _)).OrderDescending(StringComparer.Ordinal).Take(31))
            {
                var summary = Package("reports", day, "summary.json", out _);
                var plan = Package("plans", day, "plan.json", out var hash);
                if (!summary.TryGetProperty("planHash", out var link) || link.GetString() != hash
                    || !summary.TryGetProperty("rows", out var rows) || rows.GetArrayLength() != 6
                    || plan.GetProperty("dataset").GetString() != summary.GetProperty("dataset").GetString())
                    throw new InvalidDataException();
                reports.Add(summary);
            }
        }
        lock (sync)
            return new { reports, enabled = Enabled, ready = Ready, day = Nightly.Today(),
                running = active is { IsCompleted: false },
                failed = active is { IsCompletedSuccessfully: true, Result: false } };
    }

    public Task<bool> Start(CancellationToken stop)
    {
        lock (sync)
        {
            if (active is { IsCompleted: false }) return active;
            return active = Execute(stop);
        }
    }

    public Task Drain()
    {
        lock (sync) return (Task?)active ?? Task.CompletedTask;
    }

    async Task<bool> Execute(CancellationToken stop)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop);
        timeout.CancelAfter(TimeSpan.FromMinutes(5));
        var token = timeout.Token;
        try
        {
            if (!Ready) return false;
            var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python")
            {
                UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                ArgumentList = { "-B", "-E", "-s", "-X", "utf8", "src/language_lab.py", "--root", storage.Root }
            };
            start.Environment.Clear();
            foreach (var key in new[] { "SystemRoot", "WINDIR", "TMP", "TEMP" })
                if (Environment.GetEnvironmentVariable(key) is string value) start.Environment[key] = value;
            start.Environment["OPENBLAS_NUM_THREADS"] = "1";
            // The independent profile owner cleans up even if the worker is
            // killed on timeout. Keep its temporary model copy on the data disk.
            var assets = Path.Combine(storage.Root, "language-assets");
            Direct(assets);
            await using var profiles = ModelProfiles.PrepareLanguage(start, assets);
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
                var errors = worker.StandardError.ReadToEndAsync(token);
                await worker.WaitForExitAsync(token);
                await Task.WhenAll(output, errors);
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
