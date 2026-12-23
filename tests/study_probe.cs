// An in-process ASP.NET route probe. No listener, PostgreSQL, credentials or market data.
using Microsoft.AspNetCore.Routing;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

var builder = WebApplication.CreateBuilder();
builder.Logging.ClearProviders();
await using var app = builder.Build();
var storage = new Storage(Path.GetFullPath("synthetic"));
var db = new Registry();
app.MapStudyApi(storage, db);
var endpoints = ((IEndpointRouteBuilder)app).DataSources.SelectMany(s => s.Endpoints)
    .OfType<RouteEndpoint>().ToDictionary(e => e.RoutePattern.RawText!);
static void Check(bool pass)
{
    if (!pass) throw new Exception("Unexpected study API result");
}
async Task<JsonElement> Call(string route, int expected, string? id = null, string body = "", string? key = null)
{
    var ctx = new DefaultHttpContext { RequestServices = app.Services };
    var req = ctx.Request;
    req.Method = route.StartsWith("/runs/") || route == "/studies/{id}" ? "GET" : "POST";
    req.ContentType = "application/json";
    req.Body = new MemoryStream(Encoding.UTF8.GetBytes(body));
    req.ContentLength = req.Body.Length;
    if (id != null) req.RouteValues["id"] = id;
    if (key != null) req.Headers["Idempotency-Key"] = key;
    using var output = new MemoryStream();
    ctx.Response.Body = output;
    await endpoints[route].RequestDelegate!(ctx);
    if (ctx.Response.StatusCode != expected)
        throw new Exception($"{route} status {ctx.Response.StatusCode}, expected {expected}");
    return output.Length == 0 ? default : JsonSerializer.Deserialize<JsonElement>(output.ToArray());
}
static string Hash(byte[] data) => Convert.ToHexStringLower(SHA256.HashData(data));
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
foreach (var bad in new[] {
    "null", "{", "{}", Body(request)[..^1] + ",\"budget\":1}", Body(request)[..^1] + ",\"extra\":1}",
    Body(request).Replace("\"sma\"", "null"), Body(request).Replace("\"sma\"", "\"invalid\""),
    Body(request with { Budget = 2 }), Body(request with { Dataset = "../file" }),
    Body(request with { Passport = request.Passport with { Step = 0 } }),
    Body(request with { Passport = request.Passport with { Day = "2024-01-01" } }),
    Body(request with { Passport = request.Passport with { Family = "combined", Max = 120 } })
}) await Call(create, 400, body: bad);
await Call(create, 409, body: Body(request with { Dataset = new string('0',64) }));
var validation = new Study(new Spec("validation","ALL","all",20,120,10),
    Pin("vision-spot/validation-2021-2023/v1", true), 36);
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
async Task RejectSummary(object invalid, Spec spec, int count)
{
    var bad = JsonSerializer.SerializeToUtf8Bytes(invalid, Study.Format);
    var key = Hash(bad);
    var dir = Directory.CreateDirectory(Path.Combine(storage.Root, "search", key)).FullName;
    File.WriteAllBytes(Path.Combine(dir, "summary.json"), bad);
    File.WriteAllBytes(Path.Combine(dir, row.id + ".json"), bytes);
    db.Job = completed with { Digest = key, Variants = count, Spec = JsonSerializer.SerializeToElement(spec, Study.Format) };
    try { await Call(artifacts, 200, run); throw new Exception("Inconsistent report accepted"); }
    catch (InvalidDataException) { }
    db.Job = completed;
}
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
var bootstrap = "[]"u8.ToArray();
foreach (var declared in new[] { protocol, Hash(bytes) })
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
    foreach (var route in new[] { artifacts, artifacts + "/bootstrap" })
    {
        try { await Call(route, 200, run); Check(declared == protocol); }
        catch (InvalidDataException) when (declared != protocol) { }
    }
}
db.Job = completed;
Check(validation.Passport.Includes("ETH-momentum-150") && validation.Passport.Includes("BTC-sma-125"));
Check(!validation.Passport.Includes("BTC-momentum-149") && !validation.Passport.Includes("ETH-rsi-120"));
Check(!(request.Passport with { Min = 5, Max = 10, Step = 5 }).Includes("BTC-sma-6"));
File.AppendAllText(detail, "!");
try { await Call(artifacts, 200, run); throw new Exception("Corruption ignored"); }
catch (InvalidDataException) { }
File.AppendAllText(Path.Combine(storage.Root,"studies",study+".json"), "!");
try { await Call(start, 200, study, key:"first"); throw new Exception("Corruption ignored"); }
catch (InvalidDataException) { }
Console.WriteLine("STUDY_ROUTES_PASS");

sealed class Registry
{
    public RunInfo? Job;
    public bool RefuseSubmission;
    public int Count;
    public Task<RunInfo?> Find(Guid id) => Task.FromResult(Job?.Id == id ? Job : null);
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
