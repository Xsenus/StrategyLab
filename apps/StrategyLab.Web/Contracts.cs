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
record Request(Guid Id, Spec Spec);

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
            return new { mode, ready = true, id, quality, created = m.GetProperty("created_utc").GetString() };
        }
        catch (Exception ex) when (ex is IOException or InvalidDataException or JsonException)
        { return new { mode, ready = false }; }
    }
    public bool HasSnapshot(string mode, string version)
    {
        if (!IsDigest(version)) return false;
        var root = Scope(mode);
        var dir = Path.Combine(root, "versions", version);
        var validation = mode == "validation";
        var profile = validation ? "vision-spot/validation-2021-2023/v1" : "vision-spot-monthly-ms/dev-2019-2020/v1";
        try
        {
            var manifest = Metadata(Path.Combine(dir, "manifest.json"), version);
            if (manifest.GetProperty("profile").GetString() != profile) return false;
            var quality = Metadata(Path.Combine(dir, "quality.json"), manifest.GetProperty("quality_sha256").GetString()!);
            var series = manifest.GetProperty("series");
            if (series.EnumerateObject().Count() != 2) throw new InvalidDataException();
            foreach (var symbol in new[] { "BTC/USDT", "ETH/USDT" })
            {
                var entry = series.GetProperty(symbol);
                var id = entry.GetProperty("id").GetString();
                if (!IsDigest(id)) throw new InvalidDataException();
                var folder = Path.Combine(root, "snapshots", id!);
                var meta = Metadata(Path.Combine(folder, "manifest.json"), entry.GetProperty("manifest_sha256").GetString()!);
                var rows = validation ? 1956 : 861;
                if (meta.GetProperty("schema").GetString() != "daily-v1" ||
                    meta.GetProperty("id").GetString() != id || meta.GetProperty("symbol").GetString() != symbol ||
                    meta.GetProperty("timeframe").GetString() != "1d" ||
                    meta.GetProperty("as_of_utc").GetString() != (validation ? "2024-01-01" : "2021-01-01") ||
                    meta.GetProperty("rows").GetInt32() != rows || quality.GetProperty(symbol).GetProperty("rows").GetInt32() != rows)
                    throw new InvalidDataException();
                foreach (var name in new[] { "source", "bars" })
                {
                    using var file = File.OpenRead(Path.Combine(folder, name + ".csv"));
                    if (file.Length == 0 || Convert.ToHexStringLower(SHA256.HashData(file)) !=
                        meta.GetProperty(name + "_sha256").GetString()) throw new InvalidDataException();
                }
            }
            return true;
        }
        catch (Exception e) when (e is FileNotFoundException or DirectoryNotFoundException) { return false; }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or FormatException)
        { throw new InvalidDataException("Invalid snapshot metadata", e); }
    }
    static JsonElement Metadata(string path, string digest) =>
        JsonElement.Parse(Checked(path, digest), new JsonDocumentOptions { AllowDuplicateProperties = false });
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
