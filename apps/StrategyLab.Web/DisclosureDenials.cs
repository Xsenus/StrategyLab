using System.Security.Cryptography;
using System.Text.Json;

// The embedded protocol has holdout_enabled=false. This route has no price
// reader, registry dependency, owner override or success path.
static class DisclosureDenials
{
    const string Code = "HOLDOUT_DISABLED";
    sealed record Denial(int Schema, Guid Attempt, DateTime RecordedUtc, string Protocol,
        string Error, bool DisclosureAuthorized, bool HoldoutRead);

    static string Digest(byte[] bytes) => Convert.ToHexStringLower(SHA256.HashData(bytes));

    static void DirectDirectory(DirectoryInfo directory, bool create)
    {
        if (directory.Parent is { } parent) DirectDirectory(parent, create);
        if (create && !directory.Exists) directory.Create();
        var flags = File.GetAttributes(directory.FullName);
        if ((flags & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != FileAttributes.Directory)
            throw new InvalidDataException();
    }

    static string DirectoryFor(Storage storage, bool create)
    {
        var folder = new DirectoryInfo(Path.Combine(storage.Root, "disclosure-denials"));
        DirectDirectory(folder, create);
        return folder.FullName;
    }

    static IResult Deny(Storage storage)
    {
        // Never store request bodies, headers, arbitrary identifiers or paths.
        var entry = new Denial(1, Guid.NewGuid(), DateTime.UtcNow, StudyApi.ProtocolSha256, Code, false, false);
        var bytes = JsonSerializer.SerializeToUtf8Bytes(entry, Study.Format);
        var receipt = Digest(bytes);
        var dir = DirectoryFor(storage, true);
        var pending = Path.Combine(dir, $"{entry.Attempt:N}.tmp");
        var path = Path.Combine(dir, receipt + ".json");
        var stream = new FileStream(pending, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        try
        {
            using (stream)
            {
                stream.Write(bytes);
                stream.Flush(flushToDisk: true);
            }
            File.Move(pending, path, overwrite: false);
        }
        finally { File.Delete(pending); }
        return Results.Json(new { error = Code, receipt, protocol = entry.Protocol,
            disclosureAuthorized = false, holdoutRead = false }, statusCode: StatusCodes.Status403Forbidden);
    }

    static IResult Read(Storage storage, string id)
    {
        var missing = Results.NotFound(new { error = "DENIAL_NOT_FOUND" });
        if (!Storage.IsDigest(id)) return missing;
        try
        {
            var path = Path.Combine(DirectoryFor(storage, false), id + ".json");
            if ((File.GetAttributes(path) & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != 0)
                throw new InvalidDataException();
            using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
            if (stream.Length is <= 0 or > 1024) throw new InvalidDataException();
            var bytes = new byte[stream.Length];
            stream.ReadExactly(bytes);
            if (stream.ReadByte() != -1 || Digest(bytes) != id) throw new InvalidDataException();
            var entry = JsonSerializer.Deserialize<Denial>(bytes, Study.Format);
            if (entry is not { Schema: 1, Error: Code, DisclosureAuthorized: false, HoldoutRead: false,
                    Protocol: StudyApi.ProtocolSha256, RecordedUtc.Kind: DateTimeKind.Utc }
                || entry.Attempt == Guid.Empty || entry.RecordedUtc == default
                || !bytes.AsSpan().SequenceEqual(JsonSerializer.SerializeToUtf8Bytes(entry, Study.Format)))
                throw new InvalidDataException();
            return Results.Bytes(bytes, "application/json");
        }
        catch (Exception e) when (e is FileNotFoundException or DirectoryNotFoundException) { return missing; }
    }

    public static void Map(WebApplication app, Storage storage)
    {
        app.MapPost("/disclosures", () => Deny(storage));
        app.MapGet("/disclosures/denials/{id}", (string id) => Read(storage, id));
    }
}
