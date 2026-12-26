using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

record RunInfo(Guid Id, string State, JsonElement Spec, DateTime Created, DateTime Updated,
    int Progress, int Attempts, string? Error, string Dataset, int Variants, string? Digest,
    [property: JsonIgnore] string? Fingerprint = null);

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

    // The grid protocol requires an exact key set. A nullable Day alone
    // cannot distinguish an omitted property from a stored "day": null.
    internal static Spec? StoredSpec(JsonElement value)
    {
        var spec = value.Deserialize<Spec>(Format);
        if (spec?.Mode == "research")
        {
            // A matching request ID proves only that the same text was hashed.
            // Match Python's date.fromisoformat(day).isoformat() == day.
            if (spec.Day is not { Length: 10 } day ||
                !DateOnly.TryParseExact(day, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out _) ||
                spec != Spec.Research(day)) return null;
        }
        else if (spec != null && value.TryGetProperty("day", out _)) return null;
        return spec;
    }

    public bool Valid() => Passport.Valid() && Storage.IsDigest(Dataset) && Passport.VariantCount() == Budget;

    public string Publish(Storage storage, string? expected = null)
    {
        lock (Files) return PublishOnce(storage, expected);
    }

    string PublishOnce(Storage storage, string? expected)
    {
        var bytes = JsonSerializer.SerializeToUtf8Bytes(this, Format);
        var id = Convert.ToHexStringLower(SHA256.HashData(bytes));
        if (expected != null && id != expected) throw new InvalidDataException();
        var path = Path.Combine(storage.Root, "studies", id + ".json");
        WriteOnce(path, bytes);
        Storage.Checked(path, id);
        return id;
    }

    internal static void WriteOnce(string path, byte[] bytes)
    {
        if (!File.Exists(path))
        {
            var dir = Directory.CreateDirectory(Path.GetDirectoryName(path)!).FullName;
            var temp = Path.Combine(dir, Guid.NewGuid() + ".tmp");
            try
            {
                File.WriteAllBytes(temp, bytes);
                try { File.Move(temp, path); }
                catch (IOException) when (File.Exists(path)) { } // concurrent create
            }
            finally { File.Delete(temp); }
        }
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
        var bytes = Storage.Checked(path, id);
        var study = JsonSerializer.Deserialize<Study>(bytes, Format);
        if (study == null || !study.Valid() || !bytes.AsSpan().SequenceEqual(JsonSerializer.SerializeToUtf8Bytes(study, Format)))
            throw new InvalidDataException();
        return study;
    }

    public static Guid RunId(string study, string key) =>
        new(SHA256.HashData(Encoding.UTF8.GetBytes($"StrategyLab/study-run-v1/{study}/{key}")).AsSpan(0, 16));
}

// Validate the same manifest and member identities before committing a job
// and before exposing its files. The worker performs the numerical audit.
sealed class ReportFiles
{
    static readonly JsonDocumentOptions Options = new() { AllowDuplicateProperties = false };
    readonly Storage storage;
    readonly string digest;
    readonly Spec spec;
    readonly HashSet<string> exclusions = new(StringComparer.Ordinal);

    public byte[] SummaryBytes { get; }
    public JsonElement Summary { get; }
    public JsonElement Rows => Summary.GetProperty("rows");
    public string Fingerprint => Summary.GetProperty("fingerprint").GetString()!;
    public string? BootstrapHash { get; }

    public ReportFiles(Storage storage, string digest, string dataset, Spec spec)
    {
        this.storage = storage;
        this.digest = digest;
        this.spec = spec;
        SummaryBytes = storage.Summary(digest);
        Summary = JsonElement.Parse(SummaryBytes, Options);
        int count = Rows.GetArrayLength();
        var hasBootstrap = Summary.TryGetProperty("bootstrap", out var hash);
        var night = spec.Mode == "research";
        if (Summary.GetProperty("dataset").GetString() != dataset ||
            Study.StoredSpec(Summary.GetProperty("spec")) != spec ||
            !Storage.IsDigest(Fingerprint) ||
            Summary.GetProperty("protocol").GetString() != StudyApi.ProtocolSha256 ||
            (spec.Mode == "validation") != hasBootstrap ||
            (night ? count is not (3 or 6) : !spec.Valid() || spec.VariantCount() != count))
            throw new InvalidDataException();
        // History skips grid details. Check the mode on the summary itself,
        // including every row, even when all referenced hashes agree.
        if (Summary.TryGetProperty("research", out var research) != night ||
            (night && research.ValueKind != JsonValueKind.Object))
            throw new InvalidDataException();
        foreach (var row in Rows.EnumerateArray())
            if (row.ValueKind != JsonValueKind.Object || row.TryGetProperty("proposal", out var proposal) != night ||
                (night && proposal.ValueKind != JsonValueKind.Object))
                throw new InvalidDataException();
        if (night)
        {
            foreach (var entry in research.GetProperty("previous").EnumerateArray())
                if (entry.GetString() is not string key || !spec.Includes(key) || !exclusions.Add(key))
                    throw new InvalidDataException();
        }
        if (hasBootstrap)
        {
            BootstrapHash = hash.GetString();
            if (!Storage.IsDigest(BootstrapHash)) throw new InvalidDataException();
        }
    }

    static Spec PublishedSpec(RunInfo run)
    {
        if (run.State != "completed" || !Storage.IsDigest(run.Dataset) ||
            !Storage.IsDigest(run.Digest) || !Storage.IsDigest(run.Fingerprint) ||
            Study.StoredSpec(run.Spec) is not Spec spec)
            throw new InvalidDataException();
        if (spec.Mode == "research")
        {
            if (Request.ResearchId(spec.Day!) != run.Id || run.Variants is not (3 or 6))
                throw new InvalidDataException();
        }
        else if (!spec.Valid() || spec.VariantCount() != run.Variants) throw new InvalidDataException();
        return spec;
    }

    public static ReportFiles Published(Storage storage, RunInfo run) =>
        Published(storage, run, PublishedSpec(run));

    static ReportFiles Published(Storage storage, RunInfo run, Spec spec)
    {
        var report = new ReportFiles(storage, run.Digest ?? throw new InvalidDataException(), run.Dataset, spec);
        if (report.Fingerprint != run.Fingerprint || report.Rows.GetArrayLength() != run.Variants)
            throw new InvalidDataException();
        return report;
    }

    public static string[] Previous(Storage storage, IEnumerable<RunInfo> runs, string day, CancellationToken token)
    {
        // Compare only canonical dates. Exclusions span snapshots, and a
        // repeated or incomplete night must not silently change the pool.
        var nights = new SortedDictionary<string, RunInfo>(StringComparer.Ordinal);
        var grids = new HashSet<(string? Digest, string? Fingerprint, string Dataset, Spec Passport)>();
        foreach (var run in runs)
        {
            token.ThrowIfCancellationRequested();
            var spec = PublishedSpec(run);
            if (spec.Mode != "research")
            {
                // A valid grid of the same size can mask a research job if
                // only the stored passport changed. Bind it to the summary.
                // Repeated jobs may share a result, but not different metadata.
                if (grids.Add((run.Digest, run.Fingerprint, run.Dataset, spec)))
                    Published(storage, run, spec);
                continue;
            }
            var date = spec.Day!;
            if (string.CompareOrdinal(date, day) < 0 && !nights.TryAdd(date, run))
                throw new InvalidDataException();
        }
        var keys = new HashSet<string>(StringComparer.Ordinal);
        foreach (var run in nights.Values)
        {
            token.ThrowIfCancellationRequested();
            var report = Published(storage, run);
            report.CheckPrevious(keys);
            report.CheckVariants(token, (id, _) => keys.Add(id));
        }
        return keys.Order(StringComparer.Ordinal).ToArray();
    }

    public void CheckPrevious(IEnumerable<string> expected)
    {
        if (!exclusions.SetEquals(expected)) throw new InvalidDataException();
    }

    public byte[]? ReadBootstrap()
    {
        if (BootstrapHash == null) return null;
        var bytes = storage.Artifact(digest, "bootstrap", BootstrapHash);
        ReviewEvidence.CheckBootstrap(StudyApi.ProtocolSha256, bytes);
        return bytes;
    }

    // Keep the exact verified bytes for a download. Reopening its path
    // after the check would permit a different file to be returned.
    public byte[]? CheckVariants(CancellationToken token, Action<string, string>? onFile = null,
        string? requested = null)
    {
        byte[]? selected = null;
        int baseline = 0;
        var names = new HashSet<string>(StringComparer.Ordinal);
        foreach (var item in Rows.EnumerateArray())
        {
            token.ThrowIfCancellationRequested();
            var name = item.GetProperty("id").GetString();
            var sha256 = item.GetProperty("hash").GetString()!;
            if (name == null || !names.Add(name) || !spec.Includes(name) || !Storage.IsDigest(sha256))
                throw new InvalidDataException();
            if (spec.Mode == "research")
            {
                var proposal = item.GetProperty("proposal");
                var arm = proposal.GetProperty("arm").GetString();
                if (exclusions.Contains(name) || arm is not ("baseline" or "researcher") ||
                    proposal.GetProperty("id").GetString() != name ||
                    proposal.GetProperty("day").GetString() != spec.Day) throw new InvalidDataException();
                if (arm == "baseline") baseline++;
            }
            var bytes = storage.Artifact(digest, name, sha256);
            using var detail = JsonDocument.Parse(bytes, Options);
            if (detail.RootElement.GetProperty("id").GetString() != name) throw new InvalidDataException();
            if (name == requested) selected = bytes;
            onFile?.Invoke(name, sha256);
        }
        if (spec.Mode == "research" && (baseline != 3 ||
            names.Count != (Summary.GetProperty("research").GetProperty("model").GetBoolean() ? 6 : 3)))
            throw new InvalidDataException();
        return selected;
    }
}

static partial class StudyApi
{
    // Same pin as src/search.py. The route probe checks both against the exact
    // bytes of protocol/search-v1.json, independently of any report metadata.
    internal const string ProtocolSha256 = "cc9cbb6783ede25ab3c12ed5a5a7ddab02c7d7ecd827031946ddad57ac753a49";

    static IResult Error(int status, string error) => Results.Json(new { error }, statusCode: status);

    // Check the original grid before binding: a Spec loses an explicit null day.
    // Use the strict study format for the whole envelope, including ad hoc jobs.
    static async Task<T?> ReadGridRequest<T>(HttpRequest request, string field) where T : class
    {
        try
        {
            var body = await request.ReadFromJsonAsync<JsonElement>(Study.Format, request.HttpContext.RequestAborted);
            if (body.ValueKind != JsonValueKind.Object || !body.TryGetProperty(field, out var grid) ||
                Study.StoredSpec(grid) == null) return null;
            return body.Deserialize<T>(Study.Format);
        }
        // An invalid charset also fails inside ReadFromJsonAsync.
        catch (Exception e) when (e is JsonException or InvalidOperationException) { return null; }
    }

    static async Task<IResult> Submit(HttpRequest request, Storage storage, Registry db)
    {
        if (!request.HasJsonContentType()) return Error(415, "EXPECTED_JSON");
        var job = await ReadGridRequest<Request>(request, "spec");
        if (job == null || job.Id == Guid.Empty || !job.Spec.Valid()) return Error(400, "INVALID_GRID");
        var dataset = storage.Latest(job.Spec.Mode);
        if (dataset == null) return Error(409, "NO_DATA");
        return await db.Enqueue(job, dataset) ? Results.Ok(new { job.Id }) : Error(409, "BUSY");
    }

    static async Task<IResult> Create(HttpRequest request, Storage storage)
    {
        if (!request.HasJsonContentType()) return Error(415, "EXPECTED_JSON");
        var study = await ReadGridRequest<Study>(request, "passport");
        if (study == null || !study.Valid()) return Error(400, "INVALID_STUDY");
        if (!await storage.HasSnapshot(study.Passport.Mode, study.Dataset, request.HttpContext.RequestAborted))
            return Error(409, "SNAPSHOT_UNAVAILABLE");
        var id = study.Publish(storage);
        return Describe(id, study);
    }

    static IResult Describe(string id, Study study) => Results.Ok(new { id, study, runs = $"/studies/{id}/runs" });

    static bool ValidKey(string key) =>
        System.Text.RegularExpressions.Regex.IsMatch(key, @"\A[A-Za-z0-9._-]{1,128}\z");

    static async Task<IResult> Start(string id, HttpRequest request, Storage storage, Registry db)
    {
        var key = request.Headers["Idempotency-Key"].ToString();
        if (request.ContentLength != 0 || !ValidKey(key)) return Error(400, "INVALID_RUN_REQUEST");
        if (!Storage.IsDigest(id)) return Error(404, "STUDY_NOT_FOUND");
        var study = Study.Read(storage, id);
        var run = Study.RunId(id, key);
        var info = await db.Find(run);
        if (study == null)
        {
            // A registry restore may have lost the immutable description. Recover
            // only the original bytes for this specific study and idempotency key.
            if (info == null) return Error(404, "STUDY_NOT_FOUND");
            var spec = Study.StoredSpec(info.Spec);
            if (spec == null || !spec.Valid() || !Storage.IsDigest(info.Dataset))
                return Error(409, "RUN_CONFLICT");
            study = new Study(spec, info.Dataset, spec.VariantCount());
            study.Publish(storage, id);
        }
        if (info == null)
        {
            if (!await storage.HasSnapshot(study.Passport.Mode, study.Dataset, request.HttpContext.RequestAborted))
                return Error(409, "SNAPSHOT_UNAVAILABLE");
            // Use the ordinary queue, including its limit and atomic duplicate handling.
            if (!await db.Enqueue(new Request(run, study.Passport), study.Dataset))
                return Error(409, "BUSY");
            info = await db.Find(run);
        }
        if (info == null || info.Dataset != study.Dataset || Study.StoredSpec(info.Spec) != study.Passport)
            return Error(409, "RUN_CONFLICT");
        return Results.Ok(new { id = run, studyId = id, info.State, status = $"/runs/{run}" });
    }

    static async Task<IResult> Artifacts(Guid id, Storage storage, Registry db, bool bootstrapOnly = false)
    {
        var run = await db.Find(id);
        if (run == null) return Error(404, "RUN_NOT_FOUND");
        if (run.State != "completed" || run.Digest == null) return Error(409, "NOT_PUBLISHED");
        try
        {
            var verified = VerifiedArtifacts(run, storage, bootstrapOnly);
            if (bootstrapOnly) return verified.Bootstrap == null ? Results.NotFound() :
                Results.Bytes(verified.Bootstrap, "application/json");
            return Results.Ok(new {
                id, run.Dataset, run.Digest, protocol = ProtocolSha256,
                fingerprint = run.Fingerprint, files = verified.Files,
                units = new { edge = "bp/day", net = "%", dd = "%", equity = "USDT", fee = "USDT" }
            });
        }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or FormatException)
        { throw new InvalidDataException("Invalid result metadata", e); }
    }

    static (JsonElement Summary, byte[]? Bootstrap, List<object> Files) VerifiedArtifacts(
        RunInfo run, Storage storage, bool bootstrapOnly = false)
    {
        var id = run.Id;
        var report = ReportFiles.Published(storage, run);
        var files = new List<object>();
        var bootstrap = report.ReadBootstrap();
        if (bootstrap != null)
            files.Add(new { name = "bootstrap", sha256 = report.BootstrapHash, url = $"/runs/{id}/artifacts/bootstrap" });
        else if (bootstrapOnly) return (report.Summary, null, files);
        files.Add(new { name = "summary", sha256 = run.Digest, url = $"/api/jobs/{id}" });
        report.CheckVariants(CancellationToken.None, (name, sha256) =>
            files.Add(new { name, sha256, url = $"/api/jobs/{id}/variants/{name}" }));
        return (report.Summary, bootstrap, files);
    }

    static async Task<IResult> JobFile(Guid id, string? key, Registry db, Storage storage, CancellationToken token)
    {
        if (key != null && !Regex.IsMatch(key, @"\A(BTC|ETH)-[a-z]{2,12}(-and-[a-z]{2,12})?-[0-9]{1,3}\z"))
            return Results.NotFound();
        if (await db.Find(id) is not { State: "completed" } run) return Results.NotFound();
        try
        {
            var report = ReportFiles.Published(storage, run);
            report.ReadBootstrap();
            var selected = report.CheckVariants(token, requested: key);
            var bytes = key == null ? report.SummaryBytes : selected;
            return bytes == null ? Results.NotFound() : Results.Bytes(bytes, "application/json");
        }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or FormatException)
        { throw new InvalidDataException("Invalid result metadata", e); }
    }

    public static void MapStudyApi(this WebApplication app, Storage storage, Registry db)
    {
        DisclosureDenials.Map(app, storage);
        app.MapPost("/api/jobs", (HttpRequest request) => Submit(request, storage, db));
        app.MapGet("/api/jobs/{id:guid}", (Guid id, CancellationToken token) =>
            JobFile(id, null, db, storage, token));
        app.MapGet("/api/jobs/{id:guid}/variants/{key}", (Guid id, string key, CancellationToken token) =>
            JobFile(id, key, db, storage, token));
        app.MapPost("/studies", (HttpRequest request) => Create(request, storage));
        app.MapGet("/studies/{id}", (string id) => Study.Read(storage, id) is Study study
            ? Describe(id, study) : Error(404, "STUDY_NOT_FOUND"));
        app.MapPost("/studies/{id}/runs", (string id, HttpRequest request) => Start(id, request, storage, db));
        app.MapPost("/studies/{id}/freeze", (string id, HttpRequest request) => Freeze(id, request, storage, db));
        app.MapGet("/studies/{id}/freeze", (string id) => Freeze(id, null, storage, db));
        app.MapGet("/runs/{id:guid}", async (Guid id) => await db.Find(id) is RunInfo run
            ? Results.Ok(run) : Error(404, "RUN_NOT_FOUND"));
        app.MapGet("/runs/{id:guid}/artifacts", (Guid id) => Artifacts(id, storage, db));
        app.MapGet("/runs/{id:guid}/artifacts/bootstrap", (Guid id) => Artifacts(id, storage, db, true));
        app.MapPost("/jobs/{id:guid}/cancel", async (Guid id) =>
            await db.Cancel(id) ? Results.Ok() : Results.Conflict());
    }
}
