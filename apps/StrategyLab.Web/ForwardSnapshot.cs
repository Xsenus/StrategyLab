using System.Security.Cryptography;
using System.Text.Json;

sealed partial class DirectorStudy
{
    // Only the selected issue can name an input. A newer day may carry a previous
    // review without consulting any archives, so don't infer pins from "observed".
    public IResult Snapshot(string day, string asset, string stage, string report)
    {
        if (test || mode != DailyMode.Forward) return Results.NotFound();
        if (!Day(day) || !Storage.IsDigest(report) || stage is not ("training" or "issue") ||
            asset.Length is < 2 or > 16 || asset.Any(c => !char.IsAsciiLetterUpper(c) && !char.IsAsciiDigit(c)))
            return Results.BadRequest();
        var root = Path.GetDirectoryName(folder)!;
        if (!Directory.Exists(folder)) return Results.NotFound();
        Regular(root);
        Regular(folder);
        if (!Directory.Exists(Path.Combine(folder, day))) return Results.NotFound();
        var (_, data, pin) = ReadReport(day);
        if (pin != report) return Results.Conflict();

        try
        {
            var rows = data.GetProperty("review").GetProperty("rows");
            if (!rows.TryGetProperty(asset, out var item)) return Results.NotFound();
            var config = data.GetProperty("config");
            JsonElement reference;
            string? until;
            if (stage == "training")
            {
                reference = item.GetProperty("training");
                until = config.GetProperty("until").GetString();
            }
            else
            {
                if (!data.GetProperty("snapshots").TryGetProperty(asset, out reference)) return Results.NotFound();
                until = data.GetProperty("observed").GetProperty(asset).GetProperty("until").GetString();
            }
            var digest = reference.GetString();
            var first = config.GetProperty("start").GetString();
            if (digest == null || !Storage.IsDigest(digest) || !Day(first) || !Day(until) ||
                string.CompareOrdinal(first, until) >= 0)
                throw new InvalidDataException();

            var market = Path.Combine(root, "market");
            var snapshots = Path.Combine(market, "snapshots");
            Regular(market);
            Regular(snapshots);
            var raw = EvolutionStudy.Read(Path.Combine(snapshots, digest), "manifest.json", 1024 * 1024);
            if (Convert.ToHexStringLower(SHA256.HashData(raw)) != digest) throw new InvalidDataException();
            var meta = JsonElement.Parse(raw, new JsonDocumentOptions { AllowDuplicateProperties = false });
            if (meta.GetProperty("schema").GetString() != "forward-um-1h-v1" ||
                meta.GetProperty("asset").GetString() != asset ||
                meta.GetProperty("interval").GetString() != "1h" ||
                meta.GetProperty("first").GetString() != first ||
                meta.GetProperty("until").GetString() != until)
                throw new InvalidDataException();
            return Results.File(raw, "application/json", $"StrategyLab-{asset}-{stage}-{digest}.json");
        }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException)
        {
            throw new InvalidDataException("Invalid Forward metadata", e);
        }
    }
}
