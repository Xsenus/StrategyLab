using System.Security.Cryptography;
using System.Text.Json;

static partial class StudyApi
{
    sealed record FreezeRequest(Guid RunId, string Protocol, string Packet);
    sealed record Registration(string StudyId, Guid RunId, string Protocol, string Dataset,
        string Search, string Packet, string Comparison, string Lean, string Status,
        string? Candidate, bool DisclosureAuthorized);

    static readonly Lock Registrations = new();

    static Registration? ReadRegistration(string path)
    {
        if (!File.Exists(path)) return null;
        var bytes = File.ReadAllBytes(path);
        var saved = JsonSerializer.Deserialize<Registration>(bytes, Study.Format);
        if (saved == null || saved.Protocol != ProtocolSha256 || !Storage.IsDigest(saved.Packet) ||
            !bytes.AsSpan().SequenceEqual(JsonSerializer.SerializeToUtf8Bytes(saved, Study.Format)))
            throw new InvalidDataException();
        return saved;
    }

    // Only the operator's offline workflow can prepare packet.json. Register its
    // external pin once per protocol, across all studies and runs in this root.
    static async Task<IResult> Freeze(string id, HttpRequest? request, Storage storage, Registry db)
    {
        var path = Path.Combine(storage.Root, "studies", "freezes", ProtocolSha256 + ".json");
        if (!Storage.IsDigest(id)) return Error(404, "STUDY_NOT_FOUND");
        FreezeRequest? input;
        Registration? saved = null;
        if (request != null)
        {
            if (!request.HasJsonContentType()) return Error(415, "EXPECTED_JSON");
            try { input = await request.ReadFromJsonAsync<FreezeRequest>(Study.Format); }
            catch (JsonException) { return Error(400, "INVALID_FREEZE_REQUEST"); }
            var key = request.Headers["Idempotency-Key"].ToString();
            if (input == null || !ValidKey(key) || !Storage.IsDigest(input.Packet) ||
                !Storage.IsDigest(input.Protocol)) return Error(400, "INVALID_FREEZE_REQUEST");
            if (input.Protocol != ProtocolSha256) return Error(409, "PROTOCOL_CONFLICT");
            if (Study.RunId(id, key) != input.RunId) return Error(409, "RUN_CONFLICT");
        }
        else
        {
            lock (Registrations) saved = ReadRegistration(path);
            if (saved == null || saved.StudyId != id) return Error(404, "FREEZE_NOT_FOUND");
            input = new(saved.RunId, saved.Protocol, saved.Packet);
        }

        var study = Study.Read(storage, id);
        if (study == null) return Error(404, "STUDY_NOT_FOUND");
        if (study.Passport.Mode != "validation") return Error(409, "VALIDATION_REQUIRED");
        var run = await db.Find(input.RunId);
        if (run == null) return Error(404, "RUN_NOT_FOUND");
        if (run.State != "completed" || run.Digest == null) return Error(409, "NOT_PUBLISHED");
        if (run.Id != input.RunId || run.Dataset != study.Dataset || run.Variants != study.Budget ||
            run.Spec.Deserialize<Spec>(Study.Format) != study.Passport) return Error(409, "RUN_CONFLICT");

        var packetPath = Path.Combine(storage.Root, "reports", "review", ProtocolSha256, "packet.json");
        if (request != null && !File.Exists(packetPath)) return Error(409, "REVIEW_REQUIRED");
        Registration entry;
        try
        {
            var packet = File.ReadAllBytes(packetPath);
            if (Convert.ToHexStringLower(SHA256.HashData(packet)) != input.Packet)
                return Error(409, "PACKET_CONFLICT");
            var verified = VerifiedArtifacts(run, storage);
            var outcome = ReviewEvidence.Verify(storage, ProtocolSha256, run, verified.Summary,
                verified.Bootstrap ?? throw new InvalidDataException(), packet);
            entry = new(id, run.Id, ProtocolSha256, run.Dataset, run.Digest, input.Packet,
                outcome.Comparison, outcome.Lean, outcome.Status, outcome.Candidate, false);
        }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or FormatException)
        { throw new InvalidDataException("Invalid review metadata", e); }

        var bytes = JsonSerializer.SerializeToUtf8Bytes(entry, Study.Format);
        if (request != null)
        {
            lock (Registrations)
            {
                Study.WriteOnce(path, bytes);
                saved = ReadRegistration(path) ?? throw new InvalidDataException();
            }
            if (saved.StudyId != id || saved.RunId != run.Id || saved.Packet != input.Packet)
                return Error(409, "FREEZE_CONFLICT");
        }
        if (saved != entry) throw new InvalidDataException();
        return Results.Ok(new { freeze = entry, sha256 = Convert.ToHexStringLower(SHA256.HashData(bytes)) });
    }
}
