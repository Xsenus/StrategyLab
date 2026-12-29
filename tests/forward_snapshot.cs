// In-process routes with artificial manifests. No listener, signals or database.
using System.Security.Cryptography;
using System.Text.Json;

var builder = WebApplication.CreateBuilder();
builder.Logging.ClearProviders();
await using var app = builder.Build();
var storage = new Storage(Path.GetFullPath("synthetic"));
var gate = new QueueGate("unused");
var study = new DirectorStudy(storage, gate, false, DailyMode.Forward);
app.MapGet("/api/forward", study.State);
app.MapGet("/api/forward/snapshot", study.Snapshot);
app.MapGet("/test", new DirectorStudy(storage, gate, true, DailyMode.Forward).Snapshot);
var endpoints = ((IEndpointRouteBuilder)app).DataSources.SelectMany(s => s.Endpoints)
    .OfType<RouteEndpoint>().ToDictionary(e => e.RoutePattern.RawText!);

const string day = "2026-12-28", first = "2024-01-01", cut = "2026-12-01";
var root = Path.Combine(storage.Root, "forward");
var issue = Directory.CreateDirectory(Path.Combine(root, "reports", day)).FullName;
var snapshots = Path.Combine(root, "market", "snapshots");
static string Hash(byte[] raw) => Convert.ToHexStringLower(SHA256.HashData(raw));
string Save(string asset, string until)
{
    var raw = JsonSerializer.SerializeToUtf8Bytes(new {
        schema = "forward-um-1h-v1", first, until, asset, interval = "1h",
        sources = new[] { new { period = "2024-01", sha256 = new string('b', 64) } }
    });
    var pin = Hash(raw);
    var folder = Directory.CreateDirectory(Path.Combine(snapshots, pin));
    File.WriteAllBytes(Path.Combine(folder.FullName, "manifest.json"), raw);
    return pin;
}
var train = Save("BTC", cut);
var current = Save("BTC", day);
string Publish(string training, string schema = "forward-v1")
{
    var raw = JsonSerializer.SerializeToUtf8Bytes(new {
        day, schema, config = new { start = first, until = cut },
        review = new { rows = new { BTC = new { training }, ETH = new { training } } },
        snapshots = new { BTC = current },
        observed = new { BTC = new { until = day }, ETH = new { until = cut } }
    });
    var pin = Hash(raw);
    File.WriteAllBytes(Path.Combine(issue, "report.json"), raw);
    File.WriteAllText(Path.Combine(issue, "sha256"), pin);
    return pin;
}
var report = Publish(train);
async Task Check(int expected, string? exact = null, string stage = "issue", string asset = "BTC",
    string? requested = null, string? digest = null, string route = "/api/forward/snapshot")
{
    var context = new DefaultHttpContext { RequestServices = app.Services };
    context.Request.Method = "GET";
    context.Request.QueryString = QueryString.Create(new Dictionary<string, string?> {
        ["day"] = requested ?? day, ["asset"] = asset, ["stage"] = stage,
        ["report"] = digest ?? report, ["download"] = "true"
    });
    using var output = new MemoryStream();
    context.Response.Body = output;
    try { await endpoints[route].RequestDelegate!(context); }
    catch (Exception e) when (e is IOException or UnauthorizedAccessException or JsonException or InvalidDataException)
    {
        context.Response.StatusCode = 503; // Production middleware translates storage failures.
    }
    if (context.Response.StatusCode != expected ||
        (exact == null ? output.Length != 0 : Hash(output.ToArray()) != exact))
        throw new Exception($"Unexpected response {context.Response.StatusCode} for {route} / {stage}");
}
await Check(200, report, route: "/api/forward");
await Check(200, train, stage: "training");
await Check(200, current);
await Check(404, route: "/test");
await Check(404, asset: "ETH"); // Carried observation without an input in this issue.
await Check(404, asset: "ADA", stage: "training");
await Check(400, asset: "../BTC");
await Check(400, requested: "2026-12-32");
await Check(400, stage: "other");
await Check(409, digest: train);
await Check(503, stage: "training", digest: Publish(Save("ETH", cut)));
await Check(503, stage: "training", digest: Publish(current));
await Check(503, stage: "training", digest: Publish("../other"));
await Check(503, digest: Publish(train, "team-v1"));
report = Publish(train);
File.WriteAllText(Path.Combine(snapshots, current, "manifest.json"), "{}");
await Check(503);
await Check(200, train, stage: "training");
File.WriteAllText(Path.Combine(issue, "report.json"), "{}");
await Check(503, stage: "training");
Console.WriteLine("FORWARD_SNAPSHOTS_OK");

// No process can start in this fixture.
sealed class ModelProfiles : IAsyncDisposable
{
    public static ModelProfiles PrepareLanguage(System.Diagnostics.ProcessStartInfo start, string assets)
        => throw new NotSupportedException();
    public ValueTask DisposeAsync() => throw new NotSupportedException();
}
