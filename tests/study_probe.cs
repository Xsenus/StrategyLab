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
    req.Method = route.StartsWith("/runs/") ? "GET" : "POST";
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
    var manifest = JsonSerializer.SerializeToUtf8Bytes(new { profile });
    var version = Hash(manifest);
    var folder = Directory.CreateDirectory(Path.Combine(dir, "versions", version)).FullName;
    File.WriteAllBytes(Path.Combine(folder, "manifest.json"), manifest);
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
await Call(start, 404, "unknown", key:"test");
await Call(start, 400, study);
await Call(start, 400, study, key:"one two");
await Call(start, 400, study, "{}", "first");
var run = (await Call(start, 200, study, key:"first")).GetProperty("id").GetString()!;
Check(db.Count == 1 && db.Job!.Dataset == version);
db.Stopped = true;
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

var bytes = "{}"u8.ToArray();
var row = new { id = "BTC-sma-5", hash = Hash(bytes) };
var summary = JsonSerializer.SerializeToUtf8Bytes(new { dataset = version, spec = request.Passport,
    rows = new[] {row}, protocol = Hash(bytes), fingerprint = Hash(bytes) }, Study.Format);
var digest = Hash(summary);
var folder = Directory.CreateDirectory(Path.Combine(storage.Root, "search", digest)).FullName;
File.WriteAllBytes(Path.Combine(folder,"summary.json"), summary);
var detail = Path.Combine(folder,row.id + ".json");
File.WriteAllBytes(detail, bytes);
db.Job = db.Job with { State = "completed", Dataset = version, Digest = digest, Variants = 1 };
var published = await Call(artifacts, 200, run);
Check(published.GetProperty("files").GetArrayLength() == 2);
Check(published.GetProperty("units").GetProperty("edge").GetString() == "bp/day");
await Call(artifacts + "/bootstrap", 404, run);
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
    public bool Stopped;
    public int Count;
    public Task<RunInfo?> Find(Guid id) => Task.FromResult(Job?.Id == id ? Job : null);
    public Task<bool> Enqueue(Request req, string dataset)
    {
        if (Stopped) return Task.FromResult(false);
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
