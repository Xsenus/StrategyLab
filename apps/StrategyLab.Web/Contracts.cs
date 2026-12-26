using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

record Spec(string Mode, string Symbol, string Family, int Min, int Max, int Step,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Day = null)
{
    static readonly string[] Singles = ["sma", "momentum", "rsi", "macd", "bollinger", "atr", "breakout"];
    static readonly string[] Pairs = Singles.SelectMany((f, i) =>
        Singles.Skip(i + 1).Select(other => f + "-and-" + other)).ToArray();

    string[] Families() => Family switch
    {
        "all" => ["sma", "momentum"],
        "single" => Singles,
        "combined" => Pairs,
        _ when Singles.Contains(Family) || Pairs.Contains(Family) => [Family],
        _ => []
    };

    internal static Spec Research(string day) => new("research", "ALL", "combined", 5, 120, 1, day);

    public bool Valid() => VariantCount() is >= 1 and <= 160;
    public int VariantCount()
    {
        if (Day != null) return 0;
        if (Mode == "validation") return this == new Spec("validation", "ALL", "all", 20, 120, 10) ? 36 : 0;
        int factor = Families().Length;
        if (Mode != "explore" || Symbol is not ("BTC" or "ETH" or "ALL") || factor == 0 ||
            Min < 5 || Max < Min || Max > 120 || Step is < 1 or > 115) return 0;
        return ((Max - Min) / Step + 1) * (Symbol == "ALL" ? 2 : 1) * factor;
    }

    public bool Includes(string key)
    {
        var match = Regex.Match(key, @"\A(BTC|ETH)-([a-z]{2,12}(?:-and-[a-z]{2,12})?)-([1-9][0-9]{0,2})\z");
        if (!match.Success || (Symbol != "ALL" && Symbol != match.Groups[1].Value)) return false;
        var family = match.Groups[2].Value;
        if (!Families().Contains(family)) return false;
        var period = int.Parse(match.Groups[3].Value, System.Globalization.CultureInfo.InvariantCulture);
        if (Mode != "validation")
            return Step > 0 && period >= Min && period <= Max && (period - Min) % Step == 0;
        // walk-forward-v1 also publishes the two neighbours of each frozen window.
        int[] windows = family == "sma" ? [20, 50, 100] : [20, 60, 120];
        return windows.Any(n => period == n || period == (n * 75 + 50) / 100 || period == (n * 125 + 50) / 100);
    }
}
record Request(Guid Id, Spec Spec)
{
    internal static Guid ResearchId(string day)
    {
        var bytes = System.Text.Encoding.UTF8.GetBytes($"StrategyLab/night-v1/{day}");
        return new Guid(SHA256.HashData(bytes).AsSpan(0, 16));
    }
}

record Storage(string Root)
{
    public static bool IsDigest(string? s) => s != null && Regex.IsMatch(s, @"\A[0-9a-f]{64}\z");
    string Scope(string mode) => mode == "validation" ? Path.Combine(Root, "validation") : Root;
    public string? Latest(string mode)
    {
        var file = Path.Combine(Scope(mode), "latest");
        var id = File.Exists(file) ? File.ReadAllText(file).Trim() : "";
        return IsDigest(id) ? id : null;
    }
    static bool Demo(JsonElement manifest)
    {
        if (!manifest.TryGetProperty("demo", out var demo)) return false;
        if (demo.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
            throw new InvalidDataException("Invalid demo flag");
        return demo.GetBoolean();
    }

    public object Profile(string mode)
    {
        var id = Latest(mode);
        if (id == null) return new { mode, ready = false };
        try
        {
            var dir = Path.Combine(Scope(mode), "versions", id);
            using var manifest = JsonDocument.Parse(Checked(Path.Combine(dir, "manifest.json"), id));
            var m = manifest.RootElement;
            var quality = JsonSerializer.Deserialize<JsonElement>(Checked(Path.Combine(dir, "quality.json"), m.GetProperty("quality_sha256").GetString()!));
            return new { mode, ready = true, id, quality, demo = Demo(m), created = m.GetProperty("created_utc").GetString() };
        }
        catch (Exception ex) when (ex is IOException or InvalidDataException or JsonException)
        { return new { mode, ready = false }; }
    }
    public async Task<bool> HasSnapshot(string mode, string version, CancellationToken cancellation)
    {
        using var snapshot = await OpenSnapshot(mode, version, cancellation);
        return snapshot != null;
    }

    // The queue reopens the pinned version, never "latest". Hand ownership to
    // the runner only after all inputs have been verified through these handles.
    internal async Task<IDisposable?> OpenSnapshot(string mode, string version, CancellationToken cancellation)
    {
        cancellation.ThrowIfCancellationRequested();
        if (!IsDigest(version)) return null;
        var root = Scope(mode);
        var validation = mode == "validation";
        var profile = validation ? "vision-spot/validation-2021-2023/v1" : "vision-spot-monthly-ms/dev-2019-2020/v1";
        var files = new SnapshotFiles(cancellation);
        bool ready = false;
        try
        {
            if (validation) Direct(root);
            var versions = Direct(Path.Combine(root, "versions"));
            var dir = Direct(Path.Combine(versions, version));
            var manifest = await files.Metadata(Path.Combine(dir, "manifest.json"), version);
            if (manifest.GetProperty("profile").GetString() != profile) return null;
            _ = Demo(manifest);
            var quality = await files.Metadata(Path.Combine(dir, "quality.json"), manifest.GetProperty("quality_sha256").GetString()!);
            var series = manifest.GetProperty("series");
            if (series.EnumerateObject().Count() != 2) throw new InvalidDataException();
            var snapshots = Direct(Path.Combine(root, "snapshots"));
            foreach (var symbol in new[] { "BTC/USDT", "ETH/USDT" })
            {
                var entry = series.GetProperty(symbol);
                var id = entry.GetProperty("id").GetString();
                if (!IsDigest(id)) throw new InvalidDataException();
                var folder = Direct(Path.Combine(snapshots, id!));
                var meta = await files.Metadata(Path.Combine(folder, "manifest.json"), entry.GetProperty("manifest_sha256").GetString()!);
                var rows = validation ? 1956 : 861;
                if (meta.GetProperty("schema").GetString() != "daily-v1" ||
                    meta.GetProperty("id").GetString() != id || meta.GetProperty("symbol").GetString() != symbol ||
                    meta.GetProperty("timeframe").GetString() != "1d" ||
                    meta.GetProperty("as_of_utc").GetString() != (validation ? "2024-01-01" : "2021-01-01") ||
                    meta.GetProperty("rows").GetInt32() != rows || quality.GetProperty(symbol).GetProperty("rows").GetInt32() != rows)
                    throw new InvalidDataException();
                foreach (var name in new[] { "source", "bars" })
                    await files.Verify(Path.Combine(folder, name + ".csv"), meta.GetProperty(name + "_sha256").GetString()!);
            }
            cancellation.ThrowIfCancellationRequested();
            ready = true;
            return files;
        }
        catch (Exception e) when (e is FileNotFoundException or DirectoryNotFoundException) { return null; }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or FormatException)
        { throw new InvalidDataException("Invalid snapshot metadata", e); }
        finally { if (!ready) files.Dispose(); }
    }

    static string Direct(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0) throw new InvalidDataException();
        return path;
    }

    sealed class SnapshotFiles(CancellationToken cancellation) : IDisposable
    {
        readonly List<FileStream> inputs = new(8);

        FileStream Open(string path)
        {
            cancellation.ThrowIfCancellationRequested();
            var file = new FileStream(Direct(path), FileMode.Open, FileAccess.Read, FileShare.Read,
                4096, FileOptions.Asynchronous | FileOptions.SequentialScan);
            inputs.Add(file);
            return file;
        }

        internal async Task<JsonElement> Metadata(string path, string digest)
        {
            var stream = Open(path);
            var bytes = new byte[checked((int)stream.Length)];
            await stream.ReadExactlyAsync(bytes, cancellation);
            if (Convert.ToHexStringLower(SHA256.HashData(bytes)) != digest) throw new InvalidDataException();
            return JsonElement.Parse(bytes, new JsonDocumentOptions { AllowDuplicateProperties = false });
        }

        internal async Task Verify(string path, string digest)
        {
            var stream = Open(path);
            var hash = await SHA256.HashDataAsync(stream, cancellation);
            if (stream.Length == 0 || Convert.ToHexStringLower(hash) != digest) throw new InvalidDataException();
        }

        public void Dispose()
        {
            foreach (var file in inputs) file.Dispose();
        }
    }
    internal static byte[] Checked(string file, string expected)
    {
        var bytes = File.ReadAllBytes(file);
        if (Convert.ToHexStringLower(SHA256.HashData(bytes)) != expected) throw new InvalidDataException();
        return bytes;
    }
    public byte[] Summary(string digest) => Artifact(digest, "summary", digest);
    public byte[] Artifact(string digest, string name, string expected)
    {
        if (!IsDigest(digest) || !Regex.IsMatch(name, @"\A[a-zA-Z0-9-]+\z")) throw new InvalidDataException();
        return Checked(Path.Combine(Root, "search", digest, name + ".json"), expected);
    }
}
