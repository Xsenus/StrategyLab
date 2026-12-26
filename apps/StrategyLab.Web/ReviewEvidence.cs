using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;

// Verify the operator's pinned evidence without starting Python, reading
// prices, or accepting a candidate, a path or a permission from the client.
static class ReviewEvidence
{
    static readonly JsonDocumentOptions Strict = new() { AllowDuplicateProperties = false };
    sealed record Packet(int Schema, string Status, string Protocol, string Dataset, string Search,
        string Comparison, string Lean, string Metric, JsonElement Criteria, JsonElement Order,
        string[] Eligible, JsonElement Selected,
        [property: JsonPropertyName("independent_review")] JsonElement IndependentReview,
        [property: JsonPropertyName("disclosure_authorized")] bool DisclosureAuthorized);
    sealed record Rule(string Symbol, string Family, int Period, bool Core)
    {
        public string Id => $"{Symbol[..3]}-{Family}-{Period}";
    }

    static void Require(bool valid)
    {
        if (!valid) throw new InvalidDataException("Inconsistent review evidence");
    }

    static double Number(JsonElement item)
    {
        var value = item.GetDouble();
        Require(double.IsFinite(value));
        return value;
    }

    static JsonElement Protocol(string expected)
    {
        using var stream = typeof(ReviewEvidence).Assembly.GetManifestResourceStream("search-v1.json")
            ?? throw new InvalidDataException();
        Require(Convert.ToHexStringLower(SHA256.HashData(stream)) == expected);
        stream.Position = 0;
        using var file = JsonDocument.Parse(stream, Strict);
        return file.RootElement.Clone();
    }

    static Rule[] Grid(JsonElement plan) =>
        (from symbol in plan.GetProperty("instruments").EnumerateArray()
         from family in plan.GetProperty("families").EnumerateObject()
         from window in family.Value.EnumerateArray()
         from factor in plan.GetProperty("multipliers_pct").EnumerateArray()
         select new Rule(symbol.GetString()!, family.Name,
             (window.GetInt32() * factor.GetInt32() + 50) / 100, factor.GetInt32() == 100)).ToArray();

    static void Comparison(Storage storage, Packet packet, Rule[] rules)
    {
        var path = Path.Combine(storage.Root, "reports", "comparison", packet.Comparison, "comparison.json");
        var check = JsonElement.Parse(Storage.Checked(path, packet.Comparison), Strict);
        var cases = check.GetProperty("cases");
        Require(check.GetProperty("status").GetString() == "MATCH" &&
            check.GetProperty("mode").GetString() == "validation" &&
            check.GetProperty("dataset").GetString() == packet.Dataset &&
            check.GetProperty("replay").GetString() == packet.Lean &&
            check.GetProperty("differences").GetInt32() == 0 &&
            check.GetProperty("first_error").ValueKind == JsonValueKind.Null &&
            check.GetProperty("tolerance_usdt").GetDouble() == 0.01 &&
            check.GetProperty("scenarios").GetInt32() == rules.Length &&
            check.GetProperty("bars").GetInt32() == 1095 * rules.Length &&
            cases.GetArrayLength() == rules.Length);
        for (int i = 0; i < rules.Length; i++)
        {
            var c = cases[i];
            var r = c.GetProperty("rule");
            Require(c.EnumerateObject().Count() == 4 && r.EnumerateObject().Count() == 3 &&
                c.GetProperty("symbol").GetString() == rules[i].Symbol &&
                c.GetProperty("bars").GetInt32() == 1095 && c.GetProperty("issues").GetArrayLength() == 0 &&
                r.GetProperty("family").GetString() == rules[i].Family &&
                r.GetProperty("period").GetInt32() == rules[i].Period && r.GetProperty("bps").GetInt32() == 10);
        }
    }

    static void CheckWindows(JsonElement plan, JsonElement summary)
    {
        var periods = summary.GetProperty("windows");
        var start = DateOnly.ParseExact(plan.GetProperty("first_test").GetString()!, "yyyy-MM-dd",
            System.Globalization.CultureInfo.InvariantCulture);
        Require(periods.GetArrayLength() == plan.GetProperty("folds").GetInt32());
        foreach (var period in periods.EnumerateArray())
        {
            var train = start.AddMonths(-plan.GetProperty("train_months").GetInt32());
            var end = start.AddMonths(plan.GetProperty("test_months").GetInt32());
            Require(period.GetArrayLength() == 3 && period[0].GetString() == train.ToString("O") &&
                period[1].GetString() == start.ToString("O") && period[2].GetString() == end.AddDays(-1).ToString("O"));
            start = end;
        }
    }

    // Publication and download must enforce the same pinned shape and
    // finite-number checks as the later, independent review of the packet.
    internal static void CheckBootstrap(string protocol, byte[] bytes) =>
        Samples(Protocol(protocol).GetProperty("bootstrap"), bytes);

    static Dictionary<string, double[]> Samples(JsonElement config, byte[] bytes)
    {
        var bootstrap = JsonElement.Parse(bytes, Strict);
        var blocks = config.GetProperty("block_days");
        Require(bootstrap.EnumerateObject().Count() == blocks.GetArrayLength());
        var values = new Dictionary<string, double[]>();
        foreach (var k in blocks.EnumerateArray())
        {
            var key = k.GetRawText();
            var items = bootstrap.GetProperty(key);
            Require(items.GetArrayLength() == config.GetProperty("resamples").GetInt32());
            values.Add(key, items.EnumerateArray().Select(Number).ToArray());
        }
        return values;
    }

    static bool Passes(JsonElement row, Rule rule, JsonElement plan, Dictionary<string, double[]> samples)
    {
        Require(row.GetProperty("symbol").GetString() == rule.Symbol &&
            row.GetProperty("family").GetString() == rule.Family &&
            row.GetProperty("period").GetInt32() == rule.Period &&
            row.GetProperty("core").GetBoolean() == rule.Core);
        var edge = Number(row.GetProperty("edge"));
        var stress = Number(row.GetProperty("stress"));
        var dd = Number(row.GetProperty("dd"));
        var hold = Number(row.GetProperty("holdDD"));
        var cycles = row.GetProperty("cycles").GetInt32();
        var fills = row.GetProperty("fills").GetInt32();
        var wins = row.GetProperty("wins").GetInt32();
        var windows = row.GetProperty("windows");
        Require(dd is >= 0 and <= 100 && hold is >= 0 and <= 100 &&
            fills is >= 0 and < 1095 && cycles == fills / 2 && Number(row.GetProperty("turnover")) >= 0 &&
            windows.GetArrayLength() == plan.GetProperty("folds").GetInt32() &&
            wins == windows.EnumerateArray().Count(w => Number(w) > 0));
        var p = row.GetProperty("p");
        Require(p.EnumerateObject().Count() == samples.Count);
        foreach (var (key, values) in samples)
        {
            // Search stores edge in bp/day and bootstrap maxima as returns.
            var count = values.Count(x => x * 10000 >= edge);
            Require(Number(p.GetProperty(key)) == (1.0 + count) / (1 + values.Length));
        }
        var criteria = plan.GetProperty("criteria");
        var status = !rule.Core ? "NEIGHBOR"
            : cycles < criteria.GetProperty("min_cycles").GetInt32() ? "INSUFFICIENT"
            : edge <= 0 || stress <= 0 || dd > hold ||
              wins < criteria.GetProperty("min_positive_folds").GetInt32() ||
              p.GetProperty("14").GetDouble() > criteria.GetProperty("max_adjusted_p").GetDouble()
                ? "REJECTED" : "REVIEW";
        var reasons = row.GetProperty("reasons");
        Require(row.GetProperty("status").GetString() == status &&
            (reasons.GetArrayLength() == 0) == (status == "REVIEW") &&
            reasons.EnumerateArray().All(reason => !string.IsNullOrWhiteSpace(reason.GetString())));
        return status == "REVIEW";
    }

    public static (string Comparison, string Lean, string Status, string? Candidate) Verify(
        Storage storage, string protocol, RunInfo run, JsonElement summary, byte[] bootstrap, byte[] bytes)
    {
        var plan = Protocol(protocol);
        var packet = JsonSerializer.Deserialize<Packet>(bytes, Study.Format) ?? throw new InvalidDataException();
        Require(packet.Schema == 1 && packet.Protocol == protocol && !plan.GetProperty("holdout_enabled").GetBoolean() &&
            packet.Dataset == run.Dataset && packet.Search == run.Digest && Storage.IsDigest(packet.Comparison) &&
            Storage.IsDigest(packet.Lean) && !packet.DisclosureAuthorized &&
            packet.IndependentReview.ValueKind == JsonValueKind.Null &&
            packet.Metric == plan.GetProperty("primary").GetString() &&
            JsonElement.DeepEquals(packet.Order, plan.GetProperty("sort")) &&
            JsonElement.DeepEquals(packet.Criteria, plan.GetProperty("criteria")) &&
            packet.Criteria.GetProperty("min_cycles").TryGetInt32(out _) &&
            packet.Criteria.GetProperty("min_positive_folds").TryGetInt32(out _) &&
            summary.GetProperty("first").GetString() == "2021-01-01" &&
            summary.GetProperty("last").GetString() == "2023-12-31" &&
            summary.GetProperty("days").GetInt32() == 1095);
        CheckWindows(plan, summary);
        var grid = Grid(plan);
        Comparison(storage, packet, grid);
        var samples = Samples(plan.GetProperty("bootstrap"), bootstrap);
        var rules = grid.ToDictionary(r => r.Id);
        var passing = new List<JsonElement>();
        foreach (var row in summary.GetProperty("rows").EnumerateArray())
        {
            if (!rules.Remove(row.GetProperty("id").GetString()!, out var rule)) throw new InvalidDataException();
            if (Passes(row, rule, plan, samples)) passing.Add(row);
        }
        var ranked = passing.OrderByDescending(r => r.GetProperty("edge").GetDouble())
            .ThenBy(r => r.GetProperty("turnover").GetDouble())
            .ThenBy(r => r.GetProperty("id").GetString(), StringComparer.Ordinal).ToArray();
        var eligible = ranked.Select(r => r.GetProperty("id").GetString()).ToArray();
        var status = ranked.Length == 0 ? "NO_CANDIDATE" : "PENDING_REVIEW";
        Require(rules.Count == 0 && packet.Eligible.SequenceEqual(eligible) && packet.Status == status);
        // Both Python writers sort keys. Normalize whitespace and escaping
        // while preserving numeric tokens (e.g. period 20 vs 20.0).
        Require(ranked.Length == 0 ? packet.Selected.ValueKind == JsonValueKind.Null :
            JsonSerializer.Serialize(packet.Selected) == JsonSerializer.Serialize(ranked[0]));
        return (packet.Comparison, packet.Lean, status, eligible.FirstOrDefault());
    }
}
