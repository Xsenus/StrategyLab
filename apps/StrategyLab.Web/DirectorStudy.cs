using System.Diagnostics;
using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using StrategyLab.Data;

enum DailyMode { Director, Allocator, Team, Forward, League }

// Independent research journals. They never enqueue a validation or a broker order.
sealed partial class DirectorStudy(Storage storage, QueueGate gate, bool test, DailyMode mode = DailyMode.Director)
{
    readonly string name = mode.ToString().ToLowerInvariant();
    readonly string folder = Path.Combine(storage.Root, mode.ToString().ToLowerInvariant(), "reports");
    readonly string teamPython = Path.Combine(storage.Root, "team", "python", "Scripts", "python.exe");
    bool UsesBoosters => mode is DailyMode.Team or DailyMode.Forward or DailyMode.League;
    bool Enabled => !test && (!UsesBoosters ||
        (BoundToWorkspace(name + ".local.json") && File.Exists(teamPython)));
    readonly object sync = new();
    Task<bool>? worker;
    static string Today => DateTime.UtcNow.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
    bool Model => mode != DailyMode.Forward && OperatingSystem.IsWindows() && File.Exists("language.local.enabled")
        && File.Exists(Path.Combine(storage.Root, "language-assets", "qwen.gguf"))
        && File.Exists(Path.Combine(storage.Root, "language-assets", "llama.zip"));

    static bool Day(string? day) => DateOnly.TryParseExact(day,"yyyy-MM-dd", CultureInfo.InvariantCulture,
        DateTimeStyles.None, out _);

    bool BoundToWorkspace(string file)
    {
        if (test || !OperatingSystem.IsWindows()) return false;
        try
        {
            var raw = EvolutionStudy.Read(Directory.GetCurrentDirectory(), file, 16384);
            var marker = JsonElement.Parse(raw);
            return marker.ValueKind == JsonValueKind.Object && marker.TryGetProperty("root", out var root)
                && root.ValueKind == JsonValueKind.String && root.GetString() is string path
                && Path.IsPathFullyQualified(path)
                && string.Equals(Path.TrimEndingDirectorySeparator(Path.GetFullPath(path)),
                    Path.TrimEndingDirectorySeparator(Path.GetFullPath(storage.Root)), StringComparison.OrdinalIgnoreCase);
        }
        catch (Exception e) when (e is JsonException or ArgumentException or IOException or UnauthorizedAccessException or InvalidDataException)
        {
            return false;
        }
    }

    static void Regular(string dir)
    {
        if ((File.GetAttributes(dir) & FileAttributes.ReparsePoint) != 0)
            throw new InvalidDataException();
    }

    (byte[] Raw, JsonElement Data, string Digest) ReadReport(string day)
    {
        if (!Day(day)) throw new InvalidDataException();
        var path = Path.Combine(folder, day);
        var digest = Encoding.ASCII.GetString(EvolutionStudy.Read(path, "sha256", 64));
        var raw = EvolutionStudy.Read(path, "report.json", 8 * 1024 * 1024);
        if (!Storage.IsDigest(digest) || digest != Convert.ToHexStringLower(SHA256.HashData(raw)))
            throw new InvalidDataException();
        var data = JsonElement.Parse(raw, new JsonDocumentOptions { AllowDuplicateProperties = false });
        if (data.ValueKind != JsonValueKind.Object ||
            !data.TryGetProperty("day", out var date) || date.ValueKind != JsonValueKind.String || date.GetString() != day ||
            !data.TryGetProperty("schema", out var schema) || schema.ValueKind != JsonValueKind.String ||
            schema.GetString() != name + "-v1")
            throw new InvalidDataException();
        return (raw, data, digest);
    }

    public IResult State(string? day, bool? download)
    {
        if (day != null && !Day(day)) return Results.BadRequest();
        string[] dates = [];
        JsonElement? report = null;
        string? digest = null;
        if (!test && Directory.Exists(folder))
        {
            Regular(Path.GetDirectoryName(folder)!);
            Regular(folder);
            dates = Directory.EnumerateDirectories(folder).Select(d => Path.GetFileName(d))
                .Where(Day).OrderDescending(StringComparer.Ordinal).Take(120).ToArray();
            var selected = day ?? dates.FirstOrDefault();
            if (selected != null)
            {
                var path = Path.Combine(folder, selected);
                if (!Directory.Exists(path)) return Results.NotFound();
                var (raw, data, pin) = ReadReport(selected);
                digest = pin;
                if (download == true)
                    return Results.File(raw, "application/json", $"StrategyLab-{name}-{selected}.json");
                report = data;
            }
        }
        if (download == true) return Results.NotFound();
        lock (sync) return Results.Ok(new { enabled=Enabled, dates, report, digest, today=Today,
            scheduled=Enabled && BoundToWorkspace("director.local.json"), model=!test && Model,
            running=worker is { IsCompleted:false }, failed=worker is { IsCompletedSuccessfully:true,Result:false } });
    }

    public Task<bool>? Launch(CancellationToken stop)
    {
        lock (sync)
        {
            if (!Enabled || worker is { IsCompleted:false }) return null;
            return worker = Execute(stop);
        }
    }

    public Task Drain() { lock (sync) return (Task?)worker ?? Task.CompletedTask; }

    static (JsonElement data, string digest, byte[] raw) ReadRelease(string path, string schema, string day)
    {
        Regular(path);
        var digest = Encoding.ASCII.GetString(EvolutionStudy.Read(path, "sha256",64));
        var raw = EvolutionStudy.Read(path, "report.json", 8 * 1024 * 1024);
        if (!Storage.IsDigest(digest) || digest != Convert.ToHexStringLower(SHA256.HashData(raw)))
            throw new InvalidDataException();
        var data = JsonElement.Parse(raw,new JsonDocumentOptions { AllowDuplicateProperties = false });
        if (data.GetProperty("day").GetString()!=day || data.GetProperty("schema").GetString()!=schema)
            throw new InvalidDataException();
        return (data, digest, raw);
    }


    public IResult Comparison(string day, string digest)
    {
        if (test || mode != DailyMode.League) return Results.NotFound();
        if (!Day(day) || !Storage.IsDigest(digest)) return Results.BadRequest();
        var root = Path.GetDirectoryName(folder)!;
        var path = Path.Combine(folder, day);
        if (!Directory.Exists(path)) return Results.NotFound();
        Regular(root);
        Regular(folder);
        var release = ReadRelease(path, "league-v1", day);
        if (release.digest != digest) return Results.Conflict();
        var decided = release.data.GetProperty("decided").GetString();
        if (decided is null || !Day(decided) || string.CompareOrdinal(decided,day)>0)
            throw new InvalidDataException();
        var comparisons = Path.Combine(root, "comparisons");
        var target = Path.Combine(comparisons, decided);
        if (!Directory.Exists(target)) return Results.NotFound();
        Regular(comparisons);
        var match = ReadRelease(target, "league-comparison-v1", decided);
        var original = day == decided ? release : ReadRelease(Path.Combine(folder, decided), "league-v1", decided);
        if (match.data.GetProperty("report").GetString() != original.digest ||
            match.data.GetProperty("slate").GetString() != release.data.GetProperty("slate").GetString() ||
            match.data.GetProperty("slate").GetString() != original.data.GetProperty("slate").GetString())
            throw new InvalidDataException();
        return Results.File(match.raw, "application/json", $"StrategyLab-comparison-{decided}.json",
            entityTag: new Microsoft.Net.Http.Headers.EntityTagHeaderValue("\"" + match.digest + "\""));
    }

    async Task<bool> Execute(CancellationToken stop)
    {
        using var limit = CancellationTokenSource.CreateLinkedTokenSource(stop);
        limit.CancelAfter(TimeSpan.FromMinutes(mode is DailyMode.Forward or DailyMode.League ? 35 : UsesBoosters ? 20 : 14));
        var token=limit.Token;
        try
        {
            var useModel = Model;
            var python = UsesBoosters ? teamPython : Environment.GetEnvironmentVariable("STRATEGYLAB_PYTHON") ?? "python";
            var script = mode == DailyMode.League ? "league_benchmark" : name;
            var start = new ProcessStartInfo(python)
            {
                UseShellExecute=false, CreateNoWindow=true,
                RedirectStandardOutput=true, RedirectStandardError=true,
                ArgumentList = { "-B","-E","-s","-X","utf8",$"src/{script}.py","--root",storage.Root,"run" }
            };
            if (!useModel && mode != DailyMode.Forward) start.ArgumentList.Add("--no-model");
            start.Environment.Clear();
            foreach (var name in new[] {"SystemRoot","WINDIR","TMP","TEMP"})
                if (Environment.GetEnvironmentVariable(name) is string value) start.Environment[name]=value;
            start.Environment["OPENBLAS_NUM_THREADS"]="1";
            var assets=Path.Combine(storage.Root,"language-assets");
            if (useModel) Regular(assets);
            await using var profiles=useModel ? ModelProfiles.PrepareLanguage(start,assets) : null;
            using var process=new Process { StartInfo=start };
            using (var admission=await gate.Enter(token))
            {
                if (admission.Length != 0) return false;
                token.ThrowIfCancellationRequested();
                process.Start();
            }
            try
            {
                var output=process.StandardOutput.ReadToEndAsync(token);
                var errors=process.StandardError.ReadToEndAsync(token);
                await process.WaitForExitAsync(token);
                await Task.WhenAll(output,errors);
                return process.ExitCode == 0;
            }
            finally
            {
                if (!process.HasExited)
                {
                    process.Kill(entireProcessTree:true);
                    await process.WaitForExitAsync();
                }
            }
        }
        catch (Exception ex) when (ex is IOException or InvalidDataException or UnauthorizedAccessException
            or TimeoutException or OperationCanceledException or System.ComponentModel.Win32Exception or InvalidOperationException)
        {
            return false;
        }
    }
}
