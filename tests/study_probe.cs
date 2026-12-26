// An in-process ASP.NET route probe. No listener, PostgreSQL, credentials or market data.
using Microsoft.AspNetCore.Routing;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

var builder = WebApplication.CreateBuilder();
builder.Logging.ClearProviders();
await using var app = builder.Build();
var storage = new Storage(Path.GetFullPath("synthetic"));
var db = new Registry();
app.MapStudyApi(storage, db);
var endpoints = ((IEndpointRouteBuilder)app).DataSources.SelectMany(s => s.Endpoints)
    .OfType<RouteEndpoint>().ToDictionary(e =>
        (e.RoutePattern.RawText!.EndsWith("/freeze") &&
        e.Metadata.GetMetadata<IHttpMethodMetadata>()!.HttpMethods.Contains("GET") ? "GET " : "") + e.RoutePattern.RawText);
static void Check(bool pass)
{
    if (!pass) throw new Exception("Unexpected study API result");
}
async Task<JsonElement> Call(string route, int expected, string? id = null, string body = "", string? key = null,
    string? variant = null, byte[]? exact = null, string contentType = "application/json")
{
    var ctx = new DefaultHttpContext { RequestServices = app.Services };
    var req = ctx.Request;
    req.Method = route.StartsWith("/disclosures/denials/") || route.StartsWith("/runs/") || route.StartsWith("/api/jobs/") ||
        route == "/studies/{id}" || route.StartsWith("GET ") ? "GET" : "POST";
    req.ContentType = contentType;
    req.Body = new MemoryStream(Encoding.UTF8.GetBytes(body));
    req.ContentLength = req.Body.Length;
    if (id != null) req.RouteValues["id"] = id;
    if (variant != null) req.RouteValues["key"] = variant;
    if (key != null) req.Headers["Idempotency-Key"] = key;
    using var output = new MemoryStream();
    ctx.Response.Body = output;
    try { await endpoints[route].RequestDelegate!(ctx); }
    catch (Exception e) when (expected == 503 && e is IOException or InvalidDataException or JsonException)
    { ctx.Response.StatusCode = 503; } // Same storage errors as the panel middleware.
    if (expected == 0 ? ctx.Response.StatusCode is not (200 or 409) : ctx.Response.StatusCode != expected)
        throw new Exception($"{route} status {ctx.Response.StatusCode}, expected {expected}");
    if (exact != null) Check(output.ToArray().SequenceEqual(exact));
    if (expected is 404 or 503 && route.StartsWith("/api/jobs/")) Check(output.Length == 0);
    return output.Length == 0 ? default : JsonSerializer.Deserialize<JsonElement>(output.ToArray());
}
static string Hash(byte[] data) => Convert.ToHexStringLower(SHA256.HashData(data));
const string deny = "/disclosures", readDenial = "/disclosures/denials/{id}";
if (args is [_, "denial-unavailable"])
{
    await Call(deny, 503);
    Console.WriteLine("DENIAL_BLOCKED");
    return;
}
if (args is [_, "read-denial", var prior])
{
    var restored = await Call(readDenial, 200, prior);
    Check(restored.GetProperty("error").GetString() == "HOLDOUT_DISABLED");
    Console.WriteLine("DENIAL_READ_PASS");
    return;
}
if (args is [_, "denials"])
{
    // No registry or files need to exist before this call. The route cannot
    // interpret a client-supplied confirmation as trusted owner approval.
    await Call(readDenial, 404, new string('a', 64));
    await Call(readDenial, 404, "../PRIVATE");
    const string payload = """{"ownerConfirmed":true,"path":"PRIVATE","disclosureAuthorized":true}""";
    var replies = await Task.WhenAll(Enumerable.Range(0, 8).Select(_ =>
        Task.Run(() => Call(deny, 403, body: payload, key: "PRIVATE"))));
    var attempts = replies.Append(await Call(deny, 403, body: payload))
        .Append(await Call(deny, 403, body: "{"));
    var seen = new HashSet<string>();
    foreach (var response in attempts)
    {
        var pin = response.GetProperty("receipt").GetString()!;
        Check(Storage.IsDigest(pin) && seen.Add(pin) && response.GetProperty("error").GetString() == "HOLDOUT_DISABLED");
        var original = await Call(readDenial, 200, pin);
        Check(original.GetProperty("protocol").GetString() == args[0] && !original.GetProperty("holdoutRead").GetBoolean());
    }
    var directory = Path.Combine(storage.Root, "disclosure-denials");
    var target = Path.Combine(directory, seen.First() + ".json");
    var denialBytes = File.ReadAllBytes(target);
    var invalid = Encoding.UTF8.GetBytes(Encoding.UTF8.GetString(denialBytes).Replace("\"holdoutRead\":false", "\"holdoutRead\":true"));
    var invalidPath = Path.Combine(directory, Hash(invalid) + ".json");
    File.WriteAllBytes(invalidPath, invalid);
    await Call(readDenial, 503, Hash(invalid));
    File.Delete(invalidPath);
    File.WriteAllBytes(target, invalid);
    await Call(readDenial, 503, seen.First());
    File.WriteAllBytes(target, denialBytes);
    Console.WriteLine("DENIALS_PASS");
    return;
}
if (args.Length == 3 && args[1] == "launch-study")
{
    var definition = await Call("/studies", 200, body: args[2]);
    var launchId = definition.GetProperty("id").GetString()!;
    var launched = await Call("/studies/{id}/runs", 200, launchId, key: "offline-test");
    Check(db.Count == 1 && db.Job?.Id == launched.GetProperty("id").GetGuid());
    Console.WriteLine(launched.GetRawText());
    return;
}
if (args.Length == 3 && args[1] == "read-study")
{
    var description = await Call("/studies/{id}", 200, args[2]);
    Check(db.Job == null && db.Count == 0);
    Console.WriteLine(description.GetRawText());
    return;
}
// Rehydrate only the requested run in the test registry. The API itself must
// read the study, packet, comparison and registration from the moved files.
if (args.Length == 4 && args[1] == "read-bundle")
{
    var archive = JsonElement.Parse(File.ReadAllBytes(Path.Combine(storage.Root, "checkpoint.registry.local.json")));
    var restoredId = Guid.Parse(args[3]);
    var restoredRow = archive.GetProperty("jobs").EnumerateArray().Single(j => j.GetProperty("id").GetGuid() == restoredId);
    var restoredFingerprint = restoredRow.GetProperty("fingerprint").GetString();
    var restoredResult = archive.GetProperty("results").EnumerateArray()
        .Single(r => r.GetProperty("fingerprint").GetString() == restoredFingerprint);
    db.Job = new(restoredId, restoredRow.GetProperty("state").GetString()!, restoredRow.GetProperty("spec"),
        restoredRow.GetProperty("created_at").GetDateTime(), restoredRow.GetProperty("updated_at").GetDateTime(),
        restoredRow.GetProperty("progress").GetInt32(), restoredRow.GetProperty("attempts").GetInt32(),
        restoredRow.GetProperty("error").GetString(), restoredRow.GetProperty("dataset").GetString()!,
        restoredResult.GetProperty("variants").GetInt32(), restoredResult.GetProperty("digest").GetString(), restoredFingerprint);
    await Call("/studies/{id}", 200, args[2]);
    var registration = await Call("GET /studies/{id}/freeze", 200, args[2]);
    Check(db.Count == 0);
    Console.WriteLine(registration.GetRawText());
    return;
}

async Task ProbeFreeze(string plan, bool reject)
{
    const string route = "/studies/{id}/freeze", read = "GET " + route, key = "freeze-run";
    var packetPath = Path.Combine(storage.Root, "reports", "review", plan, "packet.json");
    var packet = File.ReadAllBytes(packetPath);
    var meta = JsonElement.Parse(packet);
    var search = meta.GetProperty("search").GetString()!;
    var summary = JsonElement.Parse(storage.Summary(search));
    var item = new Study(new Spec("validation", "ALL", "all", 20, 120, 10),
        summary.GetProperty("dataset").GetString()!, 36);
    var id = item.Publish(storage);
    var runId = Study.RunId(id, key);
    var input = new { runId, protocol = plan, packet = Hash(packet) };
    string body = JsonSerializer.Serialize(input);
    string file = Path.Combine(storage.Root, "studies", "freezes", plan + ".json");
    var job = new RunInfo(runId, "completed", JsonSerializer.SerializeToElement(item.Passport, Study.Format),
        DateTime.UtcNow, DateTime.UtcNow, 100, 1, null, item.Dataset, 36, search,
        summary.GetProperty("fingerprint").GetString()!);
    db.Job = job;
    if (reject)
    {
        await Call(route, 503, id, body, key);
        Check(!File.Exists(file) && db.Count == 0);
        Console.WriteLine("REFUSED");
        return;
    }
    await Call(read, 404, id);
    foreach (var bad in new[] { "{}", "null", "{", body[..^1] + ",\"candidate\":null}",
        body[..^1] + ",\"disclosure_authorized\":true}", body[..^1] + ",\"protocol\":null}",
        body.Replace(Hash(packet), "../other") })
        await Call(route, 400, id, bad, key);
    await Call(route, 400, id, body);
    await Call(route, 409, id, body, "wrong");
    await Call(route, 409, id, body.Replace(plan, Hash(packet)), key);
    await Call(route, 409, id, body.Replace(Hash(packet), plan), key);
    var explore = new Study(new Spec("explore", "BTC", "sma", 5, 5, 1), item.Dataset, 1).Publish(storage);
    await Call(route, 409, explore, JsonSerializer.Serialize(input with { runId = Study.RunId(explore, key) }), key);
    db.Job = null;
    await Call(route, 404, id, body, key);
    foreach (var invalid in new[] { job with { State = "running" }, job with { State = "cancelled" },
        job with { Spec = JsonElement.Parse(job.Spec.GetRawText()[..^1] + ",\"day\":null}") },
        job with { Dataset = plan }, job with { Variants = 35 }, job with { Digest = null } })
    {
        db.Job = invalid;
        await Call(route, 409, id, body, key);
    }
    db.Job = job;
    File.Delete(packetPath);
    await Call(route, 409, id, body, key);
    File.WriteAllBytes(packetPath, packet);
    Check(!File.Exists(file));

    // Two completed runs over the same files may race for the single slot.
    var other = Study.RunId(id, "other");
    db.Other = job with { Id = other };
    string alternate = JsonSerializer.Serialize(input with { runId = other });
    var replies = await Task.WhenAll(Enumerable.Range(0, 8).Select(i => Task.Run(() =>
        i % 2 == 0 ? Call(route, 0, id, body, key) : Call(route, 0, id, alternate, "other"))));
    var current = await Call(read, 200, id);
    var proof = File.ReadAllBytes(file);
    Check(current.GetProperty("sha256").GetString() == Hash(proof));
    var winner = current.GetProperty("freeze").GetProperty("runId").GetGuid();
    Check(winner == runId || winner == other);
    for (int i = 0; i < replies.Length; i++)
    {
        if ((i % 2 == 0) == (winner == runId)) Check(JsonElement.DeepEquals(current, replies[i]));
        else Check(replies[i].GetProperty("error").GetString() == "FREEZE_CONFLICT");
    }
    await Call(read, 404, explore);
    var retryBody = winner == runId ? body : alternate;
    var retryKey = winner == runId ? key : "other";
    Check(JsonElement.DeepEquals(current, await Call(route, 200, id, retryBody, retryKey)));
    Check(db.Count == 0 && File.ReadAllBytes(file).SequenceEqual(proof));
    Check(Directory.GetFiles(Path.GetDirectoryName(file)!).Length == 1);

    var bootstrap = Path.Combine(storage.Root, "search", search, "bootstrap.json");
    var sample = File.ReadAllBytes(bootstrap);
    File.AppendAllText(bootstrap, "!");
    await Call(read, 503, id);
    await Call(route, 503, id, retryBody, retryKey);
    File.WriteAllBytes(bootstrap, sample);
    File.AppendAllText(packetPath, "!");
    await Call(read, 409, id);
    File.WriteAllBytes(packetPath, packet);
    File.AppendAllText(file, " ");
    await Call(read, 503, id);
    await Call(route, 503, id, retryBody, retryKey);
    Check(File.ReadAllBytes(file).SequenceEqual(proof.Append((byte)' ')));
    File.WriteAllBytes(file, proof);
    Check(JsonElement.DeepEquals(current, await Call(read, 200, id)));
    Console.WriteLine(current.GetRawText());
}

const string direct = "/api/jobs/{id:guid}", variantRoute = direct + "/variants/{key}";

async Task ProbeHistory(string protocol)
{
    // Build separate nights with real hashes. No order or shared dataset is assumed.
    RunInfo Night(string day, int startPeriod, string[] previous, string? proposalDay = null)
    {
        var spec = Spec.Research(day);
        var snapshotId = Hash(Encoding.UTF8.GetBytes(day));
        var files = Enumerable.Range(startPeriod, 3).Select(n => $"BTC-sma-and-momentum-{n}")
            .ToDictionary(id => id, id => JsonSerializer.SerializeToUtf8Bytes(new { id }));
        var report = JsonSerializer.SerializeToUtf8Bytes(new {
            dataset = snapshotId, spec, protocol, fingerprint = snapshotId,
            research = new { model = false, previous },
            rows = files.Select(pair => new {
                id = pair.Key, hash = Hash(pair.Value),
                proposal = new { id = pair.Key, arm = "baseline", day = proposalDay ?? day }
            })
        }, Study.Format);
        var dir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", Hash(report))).FullName;
        File.WriteAllBytes(Path.Combine(dir, "summary.json"), report);
        foreach (var (id, data) in files) File.WriteAllBytes(Path.Combine(dir, id + ".json"), data);
        return new RunInfo(Request.ResearchId(day), "completed", JsonSerializer.SerializeToElement(spec, Study.Format),
            DateTime.UnixEpoch, DateTime.UnixEpoch, 100, 1, null, snapshotId, files.Count, Hash(report), snapshotId);
    }
    var first = Night("2020-02-28", 5, []);
    string[] earlier = ["BTC-sma-and-momentum-5", "BTC-sma-and-momentum-6", "BTC-sma-and-momentum-7"];
    var next = Night("2020-02-29", 8, earlier);
    var twoNights = new[] { next, first };
    var expectedKeys = earlier.Concat(["BTC-sma-and-momentum-8", "BTC-sma-and-momentum-9", "BTC-sma-and-momentum-10"]);
    string[] History(string day, IEnumerable<RunInfo> jobs) =>
        ReportFiles.Previous(storage, jobs, day, CancellationToken.None);
    Check(History("2020-02-28", twoNights).Length == 0);
    Check(History("2020-02-29", twoNights).SequenceEqual(earlier));
    Check(History("2020-03-01", twoNights).SequenceEqual(expectedKeys.Order(StringComparer.Ordinal)));
    void RejectHistory(params RunInfo[] jobs)
    {
        try { History("2020-03-01", jobs); throw new Exception("Invalid history accepted"); }
        catch (InvalidDataException) { }
    }
    // An equally sized grid passport alone must not hide a night. A real
    // grid has a matching summary and contributes no exclusions. Its variant
    // files are intentionally absent in this probe.
    var grid = new Spec("explore", "BTC", "sma", 5, 7, 1);
    var passport = JsonSerializer.SerializeToElement(grid, Study.Format);
    RejectHistory(first, next with { Spec = passport });
    var gridBytes = JsonSerializer.SerializeToUtf8Bytes(new {
        dataset = next.Dataset, spec = grid, protocol, fingerprint = next.Fingerprint,
        rows = Enumerable.Range(5, 3).Select(n => new { id = $"BTC-sma-{n}", hash = Hash([(byte)n]) })
    }, Study.Format);
    var gridRun = next with { Id = Guid.NewGuid(), Spec = passport, Digest = Hash(gridBytes) };
    var gridDir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", gridRun.Digest!));
    File.WriteAllBytes(Path.Combine(gridDir.FullName, "summary.json"), gridBytes);
    Check(History("2020-03-01", [first, gridRun, gridRun with { Id = Guid.NewGuid() }]).SequenceEqual(earlier));
    RejectHistory(first, gridRun, gridRun with { Id = Guid.NewGuid(), Dataset = first.Dataset });
    RejectHistory(first, gridRun, gridRun with { Id = Guid.NewGuid(), Fingerprint = first.Fingerprint });
    RejectHistory(first, gridRun, gridRun with { Id = Guid.NewGuid(),
        Spec = JsonSerializer.SerializeToElement(grid with { Symbol = "ETH" }, Study.Format) });
    foreach (var bad in new[] {
        "{}", "null", "[]", "false", """{"mode":"unknown"}""", """{"mode":"explore","day":null}""",
        """{"mode":"explore","symbol":"ALL","family":"all","min":5,"max":44,"step":1,"day":null}""",
        """{"mode":"unknown","symbol":"ALL","family":"combined","min":5,"max":120,"step":1}"""
    })
    {
        try { RejectHistory(first, next with { Spec = JsonElement.Parse(bad) }); }
        catch (JsonException) { }
    }
    RejectHistory(first, gridRun with { Variants = 2 });
    // The digest, passport, count and row IDs agree. Only mode-specific
    // fields distinguish these from the legitimate three-row grid.
    foreach (var field in new[] { "research", "proposal" })
    {
        var mixed = JsonNode.Parse(gridBytes)!;
        if (field == "research")
            mixed[field] = new JsonObject { ["previous"] = new JsonArray(), ["model"] = false };
        else
            mixed["rows"]![2]![field] = null;
        var body = JsonSerializer.SerializeToUtf8Bytes(mixed, Study.Format);
        var dir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", Hash(body)));
        File.WriteAllBytes(Path.Combine(dir.FullName, "summary.json"), body);
        RejectHistory(first, gridRun with { Digest = Hash(body) });

        // Conversely a night requires both objects, before any detail I/O.
        var night = JsonNode.Parse(storage.Summary(next.Digest!))!;
        var source = field == "research" ? night : night["rows"]![2]!;
        foreach (var missing in new[] { true, false })
        {
            if (missing) Check(source.AsObject().Remove(field));
            else source[field] = null;
            var damaged = JsonSerializer.SerializeToUtf8Bytes(night, Study.Format);
            var nightDir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", Hash(damaged)));
            File.WriteAllBytes(Path.Combine(nightDir.FullName, "summary.json"), damaged);
            try
            {
                ReportFiles.Published(storage, next with { Digest = Hash(damaged) });
                throw new Exception("Incomplete research accepted");
            }
            catch (InvalidDataException) { }
        }
    }
    RejectHistory(next);
    RejectHistory(first, first);
    RejectHistory(first, next with { Id = Guid.NewGuid() });
    RejectHistory(first, next with { Digest = null });
    RejectHistory(first, next with { Variants = 1 });
    RejectHistory(first, next with { Fingerprint = new string('0',64) });
    RejectHistory(first, next with { Dataset = first.Dataset });
    RejectHistory(first, next with { Spec = JsonSerializer.SerializeToElement(Spec.Research("2020-02-30"), Study.Format) });
    RejectHistory(first, Night("2020-02-29", 8, []));
    RejectHistory(first, Night("2020-02-29", 8, [..earlier, earlier[0]]));
    RejectHistory(first, Night("2020-02-29", 6, earlier));
    RejectHistory(first, Night("2020-02-29", 8, earlier, "2020-03-01"));
    db.Job = next;
    await Call(direct, 200, next.Id.ToString());
    await Call(variantRoute, 200, next.Id.ToString(), variant:"BTC-sma-and-momentum-8");
    File.AppendAllText(Path.Combine(storage.Root, "search", first.Digest!, earlier[0] + ".json"), "!");
    RejectHistory(first, next);
    Console.WriteLine("STUDY_HISTORY_PASS");
}

if (args is [var plan, "history"])
{
    await ProbeHistory(plan);
    return;
}
if (args.Length == 2)
{
    await ProbeFreeze(args[0], args[1] == "reject");
    return;
}
string Pin(string profile, bool validation = false)
{
    string dir = validation ? Path.Combine(storage.Root, "validation") : storage.Root;
    var series = new Dictionary<string, object>();
    var quality = new Dictionary<string, object>();
    var stop = validation ? "2024-01-01" : "2021-01-01";
    foreach (var symbol in new[] { "BTC/USDT", "ETH/USDT" })
    {
        var id = Hash(Encoding.UTF8.GetBytes(symbol + stop));
        var path = Directory.CreateDirectory(Path.Combine(dir, "snapshots", id)).FullName;
        var source = Encoding.UTF8.GetBytes("synthetic source " + symbol);
        var bars = Encoding.UTF8.GetBytes("synthetic bars " + symbol);
        File.WriteAllBytes(Path.Combine(path,"source.csv"), source);
        File.WriteAllBytes(Path.Combine(path,"bars.csv"), bars);
        var rows = validation ? 1956 : 861;
        var meta = JsonSerializer.SerializeToUtf8Bytes(new { id, schema = "daily-v1", symbol,
            timeframe = "1d", as_of_utc = stop, rows, source_sha256 = Hash(source), bars_sha256 = Hash(bars) });
        File.WriteAllBytes(Path.Combine(path,"manifest.json"), meta);
        series.Add(symbol, new { id, manifest_sha256 = Hash(meta) });
        quality.Add(symbol, new { rows, gaps = 0, rejected = 0 });
    }
    var report = JsonSerializer.SerializeToUtf8Bytes(quality);
    var manifest = JsonSerializer.SerializeToUtf8Bytes(new { profile, series, quality_sha256 = Hash(report) });
    var version = Hash(manifest);
    var folder = Directory.CreateDirectory(Path.Combine(dir, "versions", version)).FullName;
    File.WriteAllBytes(Path.Combine(folder, "manifest.json"), manifest);
    File.WriteAllBytes(Path.Combine(folder, "quality.json"), report);
    File.WriteAllText(Path.Combine(dir, "latest"), version);
    return version;
}
const string create = "/studies", start = "/studies/{id}/runs", get = "/runs/{id:guid}";
const string artifacts = get + "/artifacts";
var version = Pin("vision-spot-monthly-ms/dev-2019-2020/v1");
var request = new Study(new Spec("explore", "BTC", "sma", 5, 5, 1), version, 1);
string Body(Study s) => JsonSerializer.Serialize(s, Study.Format);
const string submit = "/api/jobs";
// The panel sends a UUID and six camel-case fields, with JSON numbers.
const string jobId = "aa9167ef-2c6a-45fb-ab66-433851f37648";
var ui = JsonSerializer.Serialize(new {
    id = jobId, spec = new { mode = "explore", symbol = "BTC", family = "sma", min = 5, max = 5, step = 1 }
});
foreach (var (route, good, field, error) in new[] {
    (create, Body(request), "passport", "INVALID_STUDY"), (submit, ui, "spec", "INVALID_GRID")
})
{
    var key = $"\"{field}\":";
    foreach (var bad in new[] {
        "", "null", "{", "{}", "[]", good + "{}", good[..^1] + ",\"extra\":1}",
        "{" + key + "null}", "{" + key + "[]}", good.Replace(key, key + "null," + key),
        good.Replace(key, $"\"{field.ToUpperInvariant()}\":"), good.Replace(key, "\"\\ud800\":"),
        good.Replace("\"step\":1", "\"step\":1,\"day\":null"),
        good.Replace("\"step\":1", "\"step\":\"1\""),
        good.Replace("\"step\":1", "\"step\":true"),
        good.Replace("\"step\":1", "\"step\":1.0"), good.Replace(",\"step\":1", ""),
        good.Replace("\"min\":5", "\"min\":-99,\"min\":5"),
        good.Replace("\"min\":5", "\"mi\\u006e\":-99,\"min\":5"),
        good.Replace("\"min\":5", "\"Min\":5"), good.Replace("\"sma\"", "\"\\ud800\""),
        good.Replace("\"sma\"", "null"), good.Replace("\"sma\"", "\"invalid\"")
    }) Check((await Call(route, 400, body: bad)).GetProperty("error").GetString() == error);
    await Call(route, 415, body: good, contentType: "text/plain");
    await Call(route, 400, body: good, contentType: "application/json; charset=unknown");
}
foreach (var bad in new[] {
    ui.Replace(jobId, Guid.Empty.ToString()), ui.Replace(jobId, "bad-id"),
    ui.Replace("\"id\":", $"\"id\":\"{jobId}\",\"id\":"),
    JsonSerializer.Serialize(new Request(Guid.Parse(jobId), Spec.Research("2024-01-01")), Study.Format)
}) await Call(submit, 400, body: bad);
Check(db.Count == 0 && !Directory.Exists(Path.Combine(storage.Root, "studies")));
foreach (var bad in new[] {
    Body(request)[..^1] + ",\"budget\":1}", Body(request).Replace("\"budget\":1", "\"budget\":\"1\""),
    Body(request with { Budget = 2 }), Body(request with { Dataset = "../file" }),
    Body(request with { Passport = request.Passport with { Step = 0 } }),
    Body(request with { Passport = request.Passport with { Day = "2024-01-01" } }),
    Body(request with { Passport = request.Passport with { Family = "combined", Max = 120 } })
}) await Call(create, 400, body: bad);
await Call(create, 409, body: Body(request with { Dataset = new string('0',64) }));
var fixedGrid = new Spec("validation","ALL","all",20,120,10);
var validationJob = JsonSerializer.Serialize(new Request(Guid.NewGuid(), fixedGrid), Study.Format);
Check((await Call(submit, 409, body: validationJob)).GetProperty("error").GetString() == "NO_DATA");
var validation = new Study(fixedGrid, Pin("vision-spot/validation-2021-2023/v1", true), 36);
db.RefuseSubmission = true;
Check((await Call(submit, 409, body: ui)).GetProperty("error").GetString() == "BUSY");
db.RefuseSubmission = false;
Check((await Call(submit, 200, body: ui, contentType: "application/json; charset=utf-8"))
    .GetProperty("id").GetString() == jobId);
Check(db.Count == 1 && db.Job?.Dataset == version && Study.StoredSpec(db.Job.Spec) == request.Passport);
await Call(submit, 200, body: validationJob);
Check(db.Count == 2 && db.Job?.Dataset == validation.Dataset && Study.StoredSpec(db.Job.Spec) == fixedGrid);
db.Job = null;
db.Count = 0;
await Call(create, 400, body: Body(validation with { Budget = 35 }));
await Call(create, 200, body: Body(validation));
var responses = await Task.WhenAll(Enumerable.Range(0, 8).Select(i =>
    Task.Run(() => Call(create, 200, body: Body(request)))));
var study = responses[0].GetProperty("id").GetString()!;
Check(responses.All(r => r.GetProperty("id").GetString() == study) && db.Count == 0);
Pin("unrelated");
var snapshot = Path.Combine(storage.Root, "snapshots", Hash("ETH/USDT2021-01-01"u8.ToArray()));
foreach (string path in new[] { Path.Combine(snapshot,"source.csv"), Path.Combine(snapshot,"bars.csv"),
    Path.Combine(snapshot,"manifest.json"), Path.Combine(storage.Root,"versions",version,"quality.json") })
{
    var original = File.ReadAllBytes(path);
    File.Delete(path);
    await Call(create, 409, body:Body(request));
    await Call(start, 409, study, key:"unavailable");
    File.WriteAllBytes(path, "changed"u8.ToArray());
    try { await Call(start, 200, study, key:"damaged"); throw new Exception("Corruption ignored"); }
    catch (InvalidDataException) { }
    File.WriteAllBytes(path, original);
    Check(db.Count == 0);
}
await Call(start, 404, "unknown", key:"test");
await Call(start, 400, study);
await Call(start, 400, study, key:"one two");
await Call(start, 400, study, "{}", "first");
var run = (await Call(start, 200, study, key:"first")).GetProperty("id").GetString()!;
Check(db.Count == 1 && db.Job!.Dataset == version);
var pinnedPath = Path.Combine(storage.Root,"studies",study + ".json");
var pinnedBytes = File.ReadAllBytes(pinnedPath);
File.Delete(pinnedPath);
await Call(start, 404, study, key:"not-the-original");
Check(!File.Exists(pinnedPath) && db.Count == 1);
var jobBeforeRestore = db.Job!;
// The file API reads the same stored passport even for already completed research.
foreach (var day in new[] { "2020-02-29", "2026-02-29", "2026-04-31", "20260210", "2026-1-02", "2026-02-01 " })
{
    var research = new Spec("research", "ALL", "combined", 5, 120, 1, day);
    var stored = Study.StoredSpec(JsonSerializer.SerializeToElement(research, Study.Format));
    Check(stored == (day == "2020-02-29" ? research : null));
}
var nullDay = JsonElement.Parse(jobBeforeRestore.Spec.GetRawText()[..^1] + ",\"day\":null}");
db.Job = jobBeforeRestore with { Spec = nullDay };
await Call(start, 409, study, key:"first");
Check(!File.Exists(pinnedPath) && db.Count == 1);
db.Job = jobBeforeRestore with { Dataset = new string('0',64) };
try { await Call(start, 200, study, key:"first"); throw new Exception("Recovered wrong snapshot"); }
catch (InvalidDataException) { }
Check(!File.Exists(pinnedPath));
db.Job = jobBeforeRestore;
var originalBars = File.ReadAllBytes(Path.Combine(snapshot,"bars.csv"));
File.Delete(Path.Combine(snapshot,"bars.csv"));
Check((await Call(start, 200, study, key:"first")).GetProperty("id").GetString() == run);
Check(pinnedBytes.SequenceEqual(File.ReadAllBytes(pinnedPath)) && db.Count == 1);
await Call(start, 409, study, key:"new");
File.WriteAllBytes(Path.Combine(snapshot,"bars.csv"), originalBars);
Check((await Call("/studies/{id}", 200, study)).GetProperty("study").GetProperty("dataset").GetString() == version);
await Call("/studies/{id}", 404, "missing");
db.RefuseSubmission = true; // Simulates a busy registry. See checks/study_queue.py for real STOP.
await Call(start, 409, study, key:"other");
Check((await Call(start, 200, study, key:"first")).GetProperty("id").GetString() == run);
await Call(get, 404, Guid.NewGuid().ToString());
await Call(direct, 404, Guid.NewGuid().ToString());
await Call(direct, 404, run);
await Call(variantRoute, 404, run, variant:"BTC-sma-5");
await Call(artifacts, 409, run);
await Call("/jobs/{id:guid}/cancel", 200, run);
Check((await Call(get, 200, run)).GetProperty("state").GetString() == "cancelled");
Check((await Call(start, 200, study, key:"first")).GetProperty("state").GetString() == "cancelled");
Check(db.Count == 1);
db.Job = db.Job! with { Dataset = new string('0', 64) };
await Call(start, 409, study, key:"first");

var bytes = """{"id":"BTC-sma-5"}"""u8.ToArray();
var protocol = args.Single();
var row = new { id = "BTC-sma-5", hash = Hash(bytes) };
var summary = JsonSerializer.SerializeToUtf8Bytes(new { dataset = version, spec = request.Passport,
    rows = new[] {row}, protocol, fingerprint = Hash(bytes) }, Study.Format);
var digest = Hash(summary);
var folder = Directory.CreateDirectory(Path.Combine(storage.Root, "search", digest)).FullName;
File.WriteAllBytes(Path.Combine(folder,"summary.json"), summary);
var detail = Path.Combine(folder,row.id + ".json");
File.WriteAllBytes(detail, bytes);
db.Job = db.Job with { State = "completed", Dataset = version, Digest = digest, Variants = 1, Fingerprint = Hash(bytes) };
var published = await Call(artifacts, 200, run);
Check(published.GetProperty("files").GetArrayLength() == 2);
Check(published.GetProperty("protocol").GetString() == protocol);
Check(published.GetProperty("units").GetProperty("edge").GetString() == "bp/day");
await Call(artifacts + "/bootstrap", 404, run);
var completed = db.Job;
await Call(direct, 200, run, exact:summary);
await Call(variantRoute, 200, run, variant:row.id, exact:bytes);
await Call(variantRoute, 404, run, variant:"ETH-sma-5");
await Call(variantRoute, 404, run, variant:"invalid");
foreach (var broken in new[] {
    completed with { Spec = nullDay }, completed with { Digest = null },
    completed with { Variants = 2 }, completed with { Fingerprint = new string('b', 64) },
    completed with { Dataset = new string('c', 64) } })
{
    db.Job = broken;
    await Call(direct, 503, run);
    await Call(variantRoute, 503, run, variant:row.id);
}
db.Job = completed with { Spec = nullDay };
await Call(start, 409, study, key:"first");
await Call(artifacts, 503, run);
await Call(artifacts + "/bootstrap", 503, run);
db.Job = completed;
async Task RejectSummary(object invalid, Spec spec, int count)
{
    var bad = JsonSerializer.SerializeToUtf8Bytes(invalid, Study.Format);
    var key = Hash(bad);
    var dir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", key)).FullName;
    File.WriteAllBytes(Path.Combine(dir, "summary.json"), bad);
    File.WriteAllBytes(Path.Combine(dir, row.id + ".json"), bytes);
    db.Job = completed with { Digest = key, Variants = count, Spec = JsonSerializer.SerializeToElement(spec, Study.Format) };
    await Call(direct, 503, run);
    await Call(variantRoute, 503, run, variant:row.id);
    try { await Call(artifacts, 200, run); throw new Exception("Inconsistent report accepted"); }
    catch (InvalidDataException) { }
    db.Job = completed;
}
await RejectSummary(new { dataset = version, spec = nullDay, rows = new[] {row},
    protocol, fingerprint = Hash(bytes) }, request.Passport, 1);
await RejectSummary(new { dataset = version, spec = request.Passport, rows = new[] {row},
    research = new { previous = Array.Empty<string>(), model = false }, protocol, fingerprint = Hash(bytes) },
    request.Passport, 1);
await RejectSummary(new { dataset = version, spec = request.Passport,
    rows = new[] {new {row.id, row.hash, proposal = new {row.id, arm = "baseline", day = "2020-02-29"}}},
    protocol, fingerprint = Hash(bytes) }, request.Passport, 1);
// Internally consistent files and registry. Only the protocol is not pinned.
await RejectSummary(new { dataset = version, spec = request.Passport, rows = new[] {row},
    protocol = Hash(bytes), fingerprint = Hash(bytes) }, request.Passport, 1);
var two = request.Passport with { Max = 6 };
await RejectSummary(new { dataset = version, spec = two, rows = new[] {row,row},
    protocol, fingerprint = Hash(bytes) }, two, 2);
await RejectSummary(new { dataset = version, spec = two, rows = new[] {row},
    protocol, fingerprint = Hash(bytes) }, two, 1);
var foreign = request.Passport with { Symbol = "ETH" };
await RejectSummary(new { dataset = version, spec = foreign, rows = new[] {row},
    protocol, fingerprint = Hash(bytes) }, foreign, 1);
await RejectSummary(new { dataset = version, spec = request.Passport, rows = new[] {row},
    protocol, fingerprint = new string('a',64) }, request.Passport, 1);
await RejectSummary(new { dataset = version, spec = request.Passport, rows = new[] {row},
    protocol, fingerprint = Hash(bytes), bootstrap = Hash(bytes) }, request.Passport, 1);
// Both routes must check the pin, even when the entire validation grid and
// the bootstrap file match a rehashed summary and its registry entry.
var controls = (from symbol in new[] { "BTC", "ETH" }
                from family in new[] { "sma", "momentum" }
                from period in Enumerable.Range(5, 146)
                let id = $"{symbol}-{family}-{period}"
                where validation.Passport.Includes(id)
                select id).ToDictionary(id => id, id => JsonSerializer.SerializeToUtf8Bytes(new { id }));
Check(controls.Count == 36);
var samples = new[] { "7", "14", "28" }.ToDictionary(k => k, k => new double[1999]);
var valid = JsonSerializer.SerializeToUtf8Bytes(samples);
var text = Encoding.UTF8.GetString(valid);
foreach (var (declared, bootstrap, status) in new[]
{
    (protocol, valid, 200),
    (Hash(bytes), valid, 503),
    (protocol, "{"u8.ToArray(), 503),
    (protocol, "[]"u8.ToArray(), 503),
    (protocol, Encoding.UTF8.GetBytes("{\"7\":[]," + text[1..]), 503),
    (protocol, Encoding.UTF8.GetBytes(text.Replace("\"28\"", "\"29\"")), 503),
    (protocol, Encoding.UTF8.GetBytes(text.Replace("[0,0,", "[0,")), 503),
    (protocol, Encoding.UTF8.GetBytes(text.Replace("[0,", "[1e999,")), 503),
    (protocol, Encoding.UTF8.GetBytes(text.Replace("[0,", "[\"0\",")), 503)
})
{
    var report = JsonSerializer.SerializeToUtf8Bytes(new {
        validation.Dataset, spec = validation.Passport, protocol = declared,
        fingerprint = Hash(bytes), bootstrap = Hash(bootstrap),
        rows = controls.Select(kv => new { id = kv.Key, hash = Hash(kv.Value) })
    }, Study.Format);
    var dir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", Hash(report))).FullName;
    File.WriteAllBytes(Path.Combine(dir, "summary.json"), report);
    File.WriteAllBytes(Path.Combine(dir, "bootstrap.json"), bootstrap);
    foreach (var (id, data) in controls) File.WriteAllBytes(Path.Combine(dir, id + ".json"), data);
    db.Job = completed with { Digest = Hash(report), Variants = 36, Dataset = validation.Dataset,
        Spec = JsonSerializer.SerializeToElement(validation.Passport, Study.Format) };
    foreach (var route in new[] { artifacts, artifacts + "/bootstrap", direct })
        await Call(route, status, run);
    await Call(variantRoute, status, run, variant:controls.Keys.First());
    if (status == 200)
    {
        File.AppendAllText(Path.Combine(dir, controls.Keys.Last() + ".json"), "!");
        await Call(direct, 503, run);
        await Call(variantRoute, 503, run, variant:controls.Keys.First());
    }
}
db.Job = completed;
Check(validation.Passport.Includes("ETH-momentum-150") && validation.Passport.Includes("BTC-sma-125"));
Check(!validation.Passport.Includes("BTC-momentum-149") && !validation.Passport.Includes("ETH-rsi-120"));
Check(!(request.Passport with { Min = 5, Max = 10, Step = 5 }).Includes("BTC-sma-6"));
File.AppendAllText(detail, "!");
await Call(direct, 503, run);
await Call(variantRoute, 503, run, variant:row.id);
try { await Call(artifacts, 200, run); throw new Exception("Corruption ignored"); }
catch (InvalidDataException) { }
File.AppendAllText(Path.Combine(storage.Root,"studies",study+".json"), "!");
try { await Call(start, 200, study, key:"first"); throw new Exception("Corruption ignored"); }
catch (InvalidDataException) { }
Console.WriteLine("STUDY_ROUTES_PASS");

sealed class Registry
{
    public RunInfo? Job;
    public RunInfo? Other;
    public bool RefuseSubmission;
    public int Count;
    public Task<RunInfo?> Find(Guid id) => Task.FromResult(Job?.Id == id ? Job : Other?.Id == id ? Other : null);
    public Task<bool> Enqueue(Request req, string dataset)
    {
        if (RefuseSubmission) return Task.FromResult(false);
        Count++;
        Job = new(req.Id, "queued", JsonSerializer.SerializeToElement(req.Spec, Study.Format),
            DateTime.UtcNow, DateTime.UtcNow, 0, 0, null, dataset, 0, null);
        return Task.FromResult(true);
    }
    public Task<bool> Cancel(Guid id)
    {
        if (Job?.Id != id) return Task.FromResult(false);
        Job = Job with { State = "cancelled" };
        return Task.FromResult(true);
    }
}
