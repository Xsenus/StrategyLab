using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

record RunInfo(Guid Id, string State, JsonElement Spec, DateTime Created, DateTime Updated,
    int Progress, int Attempts, string? Error, string Dataset, int Variants, string? Digest);

record Study(Spec Passport, string Dataset, int Budget)
{
    // Serialize the short local publish/read window. A competing rename on
    // Windows can transiently exclude readers even when the target exists.
    static readonly Lock Files = new();
    internal static readonly JsonSerializerOptions Format = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        AllowDuplicateProperties = false,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        RespectNullableAnnotations = true,
        RespectRequiredConstructorParameters = true,
        MaxDepth = 8
    };

    public bool Valid() => Passport.Valid() && Storage.IsDigest(Dataset) && Passport.VariantCount() == Budget;

    public string Publish(Storage storage)
    {
        lock (Files) return PublishOnce(storage);
    }

    string PublishOnce(Storage storage)
    {
        var bytes = JsonSerializer.SerializeToUtf8Bytes(this, Format);
        var id = Convert.ToHexStringLower(SHA256.HashData(bytes));
        var dir = Directory.CreateDirectory(Path.Combine(storage.Root, "studies")).FullName;
        var path = Path.Combine(dir, id + ".json");
        if (!File.Exists(path))
        {
            var temp = Path.Combine(dir, Guid.NewGuid() + ".tmp");
            try
            {
                File.WriteAllBytes(temp, bytes);
                try { File.Move(temp, path); }
                catch (IOException) when (File.Exists(path)) { } // concurrent create
            }
            finally { File.Delete(temp); }
        }
        Storage.Checked(path, id);
        return id;
    }

    public static Study? Read(Storage storage, string id)
    {
        lock (Files) return ReadOnce(storage, id);
    }

    static Study? ReadOnce(Storage storage, string id)
    {
        if (!Storage.IsDigest(id)) return null;
        var path = Path.Combine(storage.Root, "studies", id + ".json");
        if (!File.Exists(path)) return null;
        var study = JsonSerializer.Deserialize<Study>(Storage.Checked(path, id), Format);
        return study is not null && study.Valid() ? study : throw new InvalidDataException();
    }

    public static Guid RunId(string study, string key) =>
        new(SHA256.HashData(Encoding.UTF8.GetBytes($"StrategyLab/study-run-v1/{study}/{key}")).AsSpan(0, 16));
}

static class StudyApi
{
    static IResult Error(int status, string error) => Results.Json(new { error }, statusCode: status);

    static async Task<IResult> Create(HttpRequest request, Storage storage)
    {
        if (!request.HasJsonContentType()) return Error(415, "EXPECTED_JSON");
        Study? study;
        try { study = await request.ReadFromJsonAsync<Study>(Study.Format); }
        catch (JsonException) { return Error(400, "INVALID_STUDY"); }
        if (study == null || !study.Valid()) return Error(400, "INVALID_STUDY");
        if (!storage.HasSnapshot(study.Passport.Mode, study.Dataset))
            return Error(409, "SNAPSHOT_UNAVAILABLE");
        var id = study.Publish(storage);
        return Results.Ok(new { id, study, runs = $"/studies/{id}/runs" });
    }

    static async Task<IResult> Start(string id, HttpRequest request, Storage storage, Registry db)
    {
        var key = request.Headers["Idempotency-Key"].ToString();
        if (request.ContentLength != 0 || !System.Text.RegularExpressions.Regex.IsMatch(
                key, @"\A[A-Za-z0-9._-]{1,128}\z")) return Error(400, "INVALID_RUN_REQUEST");
        var study = Study.Read(storage, id);
        if (study is null) return Error(404, "STUDY_NOT_FOUND");

        var run = Study.RunId(id, key);
        var info = await db.Find(run);
        if (info == null)
        {
            if (!storage.HasSnapshot(study.Passport.Mode, study.Dataset))
                return Error(409, "SNAPSHOT_UNAVAILABLE");
            // Use the ordinary queue, including its limit and atomic duplicate handling.
            if (!await db.Enqueue(new Request(run, study.Passport), study.Dataset))
                return Error(409, "BUSY");
            info = await db.Find(run);
        }
        if (info == null || info.Dataset != study.Dataset || info.Spec.Deserialize<Spec>(Study.Format) != study.Passport)
            return Error(409, "RUN_CONFLICT");
        return Results.Ok(new { id = run, studyId = id, info.State, status = $"/runs/{run}" });
    }

    static async Task<IResult> Artifacts(Guid id, Storage storage, Registry db, bool bootstrapOnly = false)
    {
        var run = await db.Find(id);
        if (run == null) return Error(404, "RUN_NOT_FOUND");
        if (run.State != "completed" || run.Digest == null) return Error(409, "NOT_PUBLISHED");
        using var doc = JsonDocument.Parse(storage.Summary(run.Digest));
        var summary = doc.RootElement;
        if (summary.GetProperty("dataset").GetString() != run.Dataset ||
            summary.GetProperty("spec").Deserialize<Spec>(Study.Format) != run.Spec.Deserialize<Spec>(Study.Format) ||
            summary.GetProperty("rows").GetArrayLength() != run.Variants)
            throw new InvalidDataException();
        var files = new List<object>();
        if (summary.TryGetProperty("bootstrap", out var hash))
        {
            var data = storage.Artifact(run.Digest, "bootstrap", hash.GetString()!);
            if (bootstrapOnly) return Results.Bytes(data, "application/json");
            files.Add(new { name = "bootstrap", sha256 = hash.GetString(), url = $"/runs/{id}/artifacts/bootstrap" });
        }
        if (bootstrapOnly) return Results.NotFound();
        files.Add(new { name = "summary", sha256 = run.Digest, url = $"/api/jobs/{id}" });
        foreach (var item in summary.GetProperty("rows").EnumerateArray())
        {
            var name = item.GetProperty("id").GetString()!;
            var sha256 = item.GetProperty("hash").GetString()!;
            storage.Artifact(run.Digest, name, sha256);
            files.Add(new { name, sha256, url = $"/api/jobs/{id}/variants/{name}" });
        }
        return Results.Ok(new {
            id, run.Dataset, run.Digest, protocol = summary.GetProperty("protocol").GetString(),
            fingerprint = summary.GetProperty("fingerprint").GetString(), files,
            units = new { edge = "bp/day", net = "%", dd = "%", equity = "USDT", fee = "USDT" }
        });
    }

    public static void MapStudyApi(this WebApplication app, Storage storage, Registry db)
    {
        app.MapPost("/studies", (HttpRequest request) => Create(request, storage));
        app.MapPost("/studies/{id}/runs", (string id, HttpRequest request) => Start(id, request, storage, db));
        app.MapGet("/runs/{id:guid}", async (Guid id) => await db.Find(id) is RunInfo run
            ? Results.Ok(run) : Error(404, "RUN_NOT_FOUND"));
        app.MapGet("/runs/{id:guid}/artifacts", (Guid id) => Artifacts(id, storage, db));
        app.MapGet("/runs/{id:guid}/artifacts/bootstrap", (Guid id) => Artifacts(id, storage, db, true));
        app.MapPost("/jobs/{id:guid}/cancel", async (Guid id) =>
            await db.Cancel(id) ? Results.Ok() : Results.Conflict());
    }
}
