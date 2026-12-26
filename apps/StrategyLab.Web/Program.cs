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
    // A missing or misspelled test database must never select the dev queue.
    if (Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") != database)
    {
        Console.Error.WriteLine("QUEUE_DATABASE_REQUIRED");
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
var check = args.Contains("--check-registry");
if (check && (args.Length != 1 ||
              Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") != database ||
              string.IsNullOrEmpty(Environment.GetEnvironmentVariable("STRATEGYLAB_PASSWORD"))))
{
    Console.Error.WriteLine("REGISTRY_CHECK_CONFIGURATION");
    Environment.ExitCode = 2;
    return;
}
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
    SearchPath = "pg_catalog,public",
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
var access = await registry.Verify(database, requireTemp: check && test);
if (check || access != RegistryAccess.Success)
{
    if (access == RegistryAccess.Success) Console.WriteLine(access);
    else
    {
        Console.Error.WriteLine(access);
        Environment.ExitCode = 3;
    }
    await app.DisposeAsync();
    return;
}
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
app.MapStudyApi(paths, registry);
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
