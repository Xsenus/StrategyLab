using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

record Spec(string Mode, string Symbol, string Family, int Min, int Max, int Step,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Day = null)
{
    public bool Valid() => VariantCount() is >= 1 and <= 160;
    public int VariantCount()
    {
        if (Day != null) return 0;
        if (Mode == "validation") return this == new Spec("validation", "ALL", "all", 20, 120, 10) ? 36 : 0;
        string[] families = ["sma", "momentum", "rsi", "macd", "bollinger", "atr", "breakout"];
        var pairs = families.SelectMany((f, i) => families.Skip(i + 1).Select(other => f + "-and-" + other)).ToArray();
        int factor = Family switch
        {
            "all" => 2,
            "single" => families.Length,
            "combined" => pairs.Length,
            _ when families.Contains(Family) || pairs.Contains(Family) => 1,
            _ => 0
        };
        if (Mode != "explore" || Symbol is not ("BTC" or "ETH" or "ALL") || factor == 0 ||
            Min < 5 || Max < Min || Max > 120 || Step is < 1 or > 115) return 0;
        return ((Max - Min) / Step + 1) * (Symbol == "ALL" ? 2 : 1) * factor;
    }
}
record Request(Guid Id, Spec Spec);

record Storage(string Root)
{
    public static bool IsDigest(string s) => Regex.IsMatch(s, @"\A[0-9a-f]{64}\z");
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
        var path = Path.Combine(Scope(mode), "versions", version, "manifest.json");
        if (!File.Exists(path)) return false;
        using var doc = JsonDocument.Parse(Checked(path, version));
        var profile = mode == "validation" ? "vision-spot/validation-2021-2023/v1" : "vision-spot-monthly-ms/dev-2019-2020/v1";
        return doc.RootElement.TryGetProperty("profile", out var value) && value.GetString() == profile;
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
