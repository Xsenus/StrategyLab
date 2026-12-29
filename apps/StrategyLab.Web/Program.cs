using System.Text.Json;
using System.Text.Json.Serialization;
using Npgsql;

if (args.Contains("--model-owner"))
{
    Environment.ExitCode = args.Length == 1 ? await ModelProfiles.OwnAsync() : 2;
    return;
}

if (args.Contains("--recover-research"))
{
    Environment.ExitCode = await ReportReplay.Run(args);
    return;
}

var test = Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") == "strategylab_test";
var database = test ? "strategylab_test" : "strategylab_dev";
var gate = new QueueGate(database);
if (args.Contains("--director") || args.Contains("--allocator") || args.Contains("--team") || args.Contains("--forward") || args.Contains("--league"))
{
    if (args.Length != 1 || test || Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") != "strategylab_dev"
        || Environment.GetEnvironmentVariable("STRATEGYLAB_DATA") is not string data || !Path.IsPathFullyQualified(data))
    {
        Environment.ExitCode = 2;
        return;
    }
    var daily = new DirectorStudy(new Storage(data), gate, false, args[0] switch {
        "--league" => DailyMode.League, "--forward" => DailyMode.Forward, "--team" => DailyMode.Team,
        "--allocator" => DailyMode.Allocator, _ => DailyMode.Director
    });
    var launched = daily.Launch(CancellationToken.None);
    Environment.ExitCode = launched != null && await launched ? 0 : 3;
    return;
}
if (args.Contains("--queue"))
{
    if (args is ["--queue", "check-inputs", var version])
    {
        Environment.ExitCode = await NightInputs.Check(version);
        return;
    }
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
var evidence = args.Contains("--registry-evidence");
if (evidence && (args is not ["--registry-evidence", "check" or "before" or "drill"] ||
                 (!test && args[1] != "check") ||
                 Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") != database ||
                 string.IsNullOrEmpty(Environment.GetEnvironmentVariable("STRATEGYLAB_PASSWORD"))))
{
    Console.Error.WriteLine("REGISTRY_EVIDENCE_CONFIGURATION");
    Environment.ExitCode = 2;
    return;
}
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
if (evidence)
{
    Environment.ExitCode = await RegistryEvidence.Run(config, args[1]);
    return;
}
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
var language = new LanguageStudy(paths, gate, test);
if (args.Contains("--nightly"))
{
    var worker = ActivatorUtilities.CreateInstance<Runner>(app.Services);
    var day = Nightly.Today();
    Environment.ExitCode = await Nightly.Run(registry, paths, worker, gate);
    if (Environment.ExitCode == 0 && language.Enabled && Nightly.Today() == day
        && await registry.State(Nightly.ForDay(day).Id, CancellationToken.None) == "completed"
        && !await gate.IsStopped() && !await language.Start(CancellationToken.None))
    {
        Console.Error.WriteLine("LANGUAGE_STUDY_FAILED");
        Environment.ExitCode = 7;
    }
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
var evolution = new EvolutionStudy(paths, gate, test);
var fleet = new FleetStudy(paths, gate, test, app.Lifetime.ApplicationStopping);
var director = new DirectorStudy(paths, gate, test);
var allocator = new DirectorStudy(paths, gate, test, DailyMode.Allocator);
var team = new DirectorStudy(paths, gate, test, DailyMode.Team);
var forward = new DirectorStudy(paths, gate, test, DailyMode.Forward);
var league = new DirectorStudy(paths, gate, test, DailyMode.League);
app.MapGet("/api/league", league.State);
app.MapGet("/api/league/comparison", league.Comparison);
app.MapPost("/api/league/run", async () =>
{
    if (test || await gate.IsStopped() || league.Launch(app.Lifetime.ApplicationStopping) == null)
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/forward", forward.State);
app.MapGet("/api/forward/snapshot", forward.Snapshot);
app.MapPost("/api/forward/run", async () =>
{
    if (test || await gate.IsStopped() || forward.Launch(app.Lifetime.ApplicationStopping) == null)
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/team", team.State);
app.MapPost("/api/team/run", async () =>
{
    if (test || await gate.IsStopped() || team.Launch(app.Lifetime.ApplicationStopping) == null)
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/allocator", allocator.State);
app.MapPost("/api/allocator/run", async () =>
{
    if (test || await gate.IsStopped() || allocator.Launch(app.Lifetime.ApplicationStopping) == null)
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/director", director.State);
app.MapPost("/api/director/run", async () =>
{
    if (test || await gate.IsStopped() || director.Launch(app.Lifetime.ApplicationStopping) == null)
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/fleet/{symbols}/{frame}", fleet.State);
app.MapGet("/api/fleet-sessions", fleet.Sessions);
app.MapPost("/api/fleet/{symbols}/{frame}/{trials:int}/{seed:int}", fleet.Research);
app.MapGet("/api/fleet-live/{digest}", fleet.Paper);
app.MapPost("/api/fleet-live/{digest}/{command}", fleet.Control);
app.MapGet("/api/evolution/{asset}/{frame}", (string asset, string frame) =>
    EvolutionStudy.Valid(asset, frame) ? Results.Ok(evolution.State(asset, frame)) : Results.BadRequest());
app.MapPost("/api/evolution/{asset}/{frame}/{seed:int}", async (string asset, string frame, int seed) =>
{
    if (!EvolutionStudy.Valid(asset, frame) || seed < 0) return Results.BadRequest();
    if (test || await gate.IsStopped() || !evolution.Start(asset, frame, seed, app.Lifetime.ApplicationStopping))
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/intraday/{asset}/{frame}/{through}", (string asset, string frame, string through) =>
    EvolutionStudy.Valid(asset, frame, through) ? Results.Ok(evolution.State(asset, frame, through)) : Results.BadRequest());
app.MapPost("/api/intraday/{asset}/{frame}/{through}/{seed:int}", async (string asset, string frame, string through, int seed) =>
{
    if (!EvolutionStudy.Valid(asset, frame, through) || seed < 0) return Results.BadRequest();
    if (test || await gate.IsStopped() || !evolution.Start(asset, frame, seed, app.Lifetime.ApplicationStopping, through))
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/capital/{asset}/{frame}/{through}/{slip:int}", (string asset, string frame, string through, int slip) =>
    EvolutionStudy.Valid(asset, frame, through, slip)
        ? Results.Ok(evolution.State(asset, frame, through, slip)) : Results.BadRequest());
app.MapPost("/api/capital/{asset}/{frame}/{through}/{slip:int}/{seed:int}",
    async (string asset, string frame, string through, int slip, int seed) =>
{
    if (!EvolutionStudy.Valid(asset, frame, through, slip) || seed < 0) return Results.BadRequest();
    if (test || await gate.IsStopped() || !evolution.Start(asset, frame, seed, app.Lifetime.ApplicationStopping, through, slip))
        return Results.Conflict();
    return Results.Accepted();
});
app.MapGet("/api/language", () => language.State());
app.MapPost("/api/language", async () =>
{
    if (!language.Enabled || await gate.IsStopped()) return Results.Conflict();
    _ = language.Start(app.Lifetime.ApplicationStopping);
    return Results.Accepted();
});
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
app.MapPost("/api/jobs/{id:guid}/cancel", async (Guid id) =>
    await registry.Cancel(id) ? Results.Ok() : Results.Conflict());
Console.WriteLine($"StrategyLab {origin}");
await app.RunAsync();
await Task.WhenAll(language.Drain(), evolution.Drain(), fleet.Drain(), director.Drain(), allocator.Drain(), team.Drain(), forward.Drain(), league.Drain());
