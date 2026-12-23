using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Npgsql;

var test = Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") == "strategylab_test";
var database = test ? "strategylab_test" : "strategylab_dev";
var gate = new QueueGate(database);
if (args.Contains("--queue"))
{
    if (args.Length != 2 || args[0] != "--queue" ||
        args[1].ToLowerInvariant() is not ("stop" or "resume" or "status"))
    {
        Console.Error.WriteLine("Expected --queue stop|resume|status");
        Environment.ExitCode = 2;
        return;
    }
    try
    {
        bool stopped = args[1].ToLowerInvariant() switch
        {
            "stop" => await gate.SetStopped(true),
            "resume" => await gate.SetStopped(false),
            _ => await gate.IsStopped()
        };
        Console.WriteLine($"{database} {(stopped ? "STOPPED" : "OPEN")}");
    }
    catch (Exception e) when (e is IOException or UnauthorizedAccessException)
    {
        Console.Error.WriteLine("Queue state unavailable");
        Environment.ExitCode = 3;
    }
    return;
}
var port = test ? 5189 : 5188;
var origin = $"http://127.0.0.1:{port}";
var copy = args.Contains("--registry-copy");
if (copy && (args.Length != 2 || args[0] != "--registry-copy" ||
             args[1] != (test ? "drill" : "export") ||
             Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") != database ||
             string.IsNullOrEmpty(Environment.GetEnvironmentVariable("STRATEGYLAB_PASSWORD"))))
{
    Console.Error.WriteLine("REGISTRY_COPY_CONFIGURATION");
    Environment.ExitCode = 2;
    return;
}
var config = new NpgsqlConnectionStringBuilder
{
    Host = "127.0.0.1",
    Port = 5433,
    Database = database,
    Username = database + "_app",
    Password = Environment.GetEnvironmentVariable("STRATEGYLAB_PASSWORD")
        ?? throw new InvalidOperationException("Set the local project password."),
    Timeout = 5,
    CommandTimeout = 10,
    MaxPoolSize = 10
};
Environment.SetEnvironmentVariable("STRATEGYLAB_PASSWORD", null);
if (copy)
{
    Environment.ExitCode = await RegistryCopy.Run(config, test);
    return;
}
var builder = WebApplication.CreateBuilder(new WebApplicationOptions
{
    ContentRootPath = Directory.GetCurrentDirectory(),
    WebRootPath = Path.Combine(AppContext.BaseDirectory, "wwwroot")
});
builder.WebHost.UseUrls(origin);
builder.Logging.SetMinimumLevel(LogLevel.Warning);
builder.Services.ConfigureHttpJsonOptions(x => x.SerializerOptions.UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow);
var paths = new Storage(Path.GetFullPath(Environment.GetEnvironmentVariable("STRATEGYLAB_DATA") ?? "runs/history"));
builder.Services.AddSingleton(paths);
builder.Services.AddSingleton(gate);
builder.Services.AddSingleton(_ => NpgsqlDataSource.Create(config.ConnectionString));
builder.Services.AddSingleton<Registry>();
builder.Services.AddHostedService<Runner>();
var app = builder.Build();
var registry = app.Services.GetRequiredService<Registry>();
await registry.Verify(database);
if (args.Contains("--nightly"))
{
    var worker = ActivatorUtilities.CreateInstance<Runner>(app.Services);
    Environment.ExitCode = await Nightly.Run(registry, paths, worker, gate);
    await app.DisposeAsync();
    return;
}

app.Use(async (ctx, next) =>
{
    var req = ctx.Request;
    if (req.Host.Value != $"127.0.0.1:{port}" ||
        (req.Method != "GET" && (req.Method != "POST" || req.Headers.Origin != origin
           || req.Headers["X-StrategyLab"] != "1" || req.ContentLength is null or > 4096)))
    {
        ctx.Response.StatusCode = 403;
        return;
    }
    ctx.Response.Headers.ContentSecurityPolicy = "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'";
    ctx.Response.Headers.XContentTypeOptions = "nosniff";
    ctx.Response.Headers.CacheControl = "no-store";
    try { await next(); }
    catch (Exception e) when (e is IOException or UnauthorizedAccessException or JsonException or InvalidDataException or NpgsqlException)
    {
        if (ctx.Response.HasStarted) throw;
        ctx.Response.StatusCode = 503;
        await ctx.Response.WriteAsJsonAsync(new { error = "UNAVAILABLE" });
    }
});
app.UseDefaultFiles();
app.UseStaticFiles();
app.MapGet("/api/state", async () =>
{
    var day = Nightly.Today();
    return new
    {
        jobs = await registry.List(),
        test,
        queueStopped = await gate.IsStopped(),
        night = new { day, id = Nightly.ForDay(day).Id, scheduled = !test && File.Exists("nightly.local.json") },
        datasets = new[] { paths.Profile("explore"), paths.Profile("validation") }
    };
});
// A browser can stop admissions even if the registry is offline. Only the operator
// command can reopen them. Repeating an unconfirmed POST is safe.
app.MapPost("/api/queue/stop", async () => new { queueStopped = await gate.SetStopped(true), test });
app.MapPost("/api/research", async () =>
{
    var request = Nightly.ForDay(Nightly.Today());
    var dataset = paths.Latest("explore");
    if (dataset == null) return Results.Conflict(new { error = "NO_DATA" });
    return await registry.Enqueue(request, dataset) ? Results.Ok(new { request.Id }) :
        Results.Conflict(new { error = "BUSY" });
});
app.MapPost("/api/jobs", async (Request request) =>
{
    if (request.Id == Guid.Empty || request.Spec is null || !request.Spec.Valid())
        return Results.BadRequest(new { error = "INVALID_GRID" });
    var dataset = paths.Latest(request.Spec.Mode);
    if (dataset == null) return Results.Conflict(new { error = "NO_DATA" });
    return await registry.Enqueue(request, dataset) ?
        Results.Ok(new { request.Id }) : Results.Conflict(new { error = "BUSY" });
});
app.MapPost("/api/jobs/{id:guid}/cancel", async (Guid id) =>
    await registry.Cancel(id) ? Results.Ok() : Results.Conflict());
app.MapGet("/api/jobs/{id:guid}", async (Guid id) =>
{
    var digest = await registry.Digest(id);
    return digest is null ? Results.NotFound() : Results.Bytes(paths.Summary(digest), "application/json");
});
app.MapGet("/api/jobs/{id:guid}/variants/{key}", async (Guid id, string key) =>
{
    var digest = await registry.Digest(id);
    if (digest is null || !Regex.IsMatch(key, "^(BTC|ETH)-[a-z]{2,12}(-and-[a-z]{2,12})?-[0-9]{1,3}$")) return Results.NotFound();
    using var doc = JsonDocument.Parse(paths.Summary(digest));
    foreach (var row in doc.RootElement.GetProperty("rows").EnumerateArray())
        if (row.GetProperty("id").GetString() == key)
            return Results.Bytes(paths.Artifact(digest, key, row.GetProperty("hash").GetString()!), "application/json");
    return Results.NotFound();
});
Console.WriteLine($"StrategyLab {origin}");
await app.RunAsync();

record Spec(string Mode, string Symbol, string Family, int Min, int Max, int Step,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Day = null)
{
    public bool Valid()
    {
        if (Day != null) return false;
        if (Mode == "validation") return this == new Spec("validation", "ALL", "all", 20, 120, 10);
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
            Min < 5 || Max < Min || Max > 120 || Step is < 1 or > 115) return false;
        return ((Max - Min) / Step + 1) * (Symbol == "ALL" ? 2 : 1) * factor <= 160;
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
    static byte[] Checked(string file, string expected)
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
