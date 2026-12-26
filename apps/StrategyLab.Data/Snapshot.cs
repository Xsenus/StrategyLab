namespace StrategyLab.Data;

internal static class Snapshot
{
    static InvalidBatch Conflict() => new("SNAPSHOT_CONFLICT", 0);

    static void CheckDirectory(string path)
    {
        const FileAttributes mask = FileAttributes.Directory | FileAttributes.ReparsePoint;
        if ((File.GetAttributes(path) & mask) != FileAttributes.Directory) throw Conflict();
    }

    static string PrepareRoot(string path)
    {
        // Inspect from the volume down before creating anything below a redirect.
        var root = new DirectoryInfo(path);
        var parents = new Stack<string>();
        for (var part = root; part != null; part = part.Parent) parents.Push(part.FullName);
        foreach (var parent in parents)
        {
            if (!Path.Exists(parent)) Directory.CreateDirectory(parent);
            CheckDirectory(parent);
        }
        return root.FullName;
    }

    // Each writer prepares an independent directory on the destination volume.
    // An identical retry verifies the existing bytes instead of replacing them.
    public static void Publish(string root, string id, byte[] raw, byte[] bars, byte[] manifest)
    {
        var folder = PrepareRoot(root);
        var final = Path.Combine(folder, id);
        var files = new Dictionary<string, byte[]>(StringComparer.Ordinal)
        {
            ["source.csv"] = raw,
            ["bars.csv"] = bars,
            ["manifest.json"] = manifest
        };
        if (!Path.Exists(final))
        {
            var staging = Path.Combine(folder, $".pending-{Guid.NewGuid():N}");
            Directory.CreateDirectory(staging);
            CheckDirectory(staging);
            var created = new List<string>(files.Count);
            var moved = false;
            try
            {
                foreach (var (name, content) in files)
                {
                    var path = Path.Combine(staging, name);
                    using var stream = new FileStream(path, FileMode.CreateNew);
                    created.Add(path);
                    stream.Write(content);
                }
                Verify(staging, files);
                try
                {
                    SnapshotFiles.MoveNew(staging, final);
                    moved = true;
                }
                catch (IOException) when (Path.Exists(final)) { /* verify the competing publication below */ }
            }
            finally
            {
                if (!moved && Directory.Exists(staging))
                {
                    CheckDirectory(staging);
                    foreach (var path in created) File.Delete(path);
                    Directory.Delete(staging);
                }
            }
        }
        Verify(final, files);
    }

    static void Verify(string folder, Dictionary<string, byte[]> files)
    {
        CheckDirectory(folder);
        var remaining = new HashSet<string>(files.Keys, StringComparer.Ordinal);
        Span<byte> buffer = stackalloc byte[8192];
        foreach (var entry in new DirectoryInfo(folder).EnumerateFileSystemInfos())
        {
            if (!remaining.Remove(entry.Name) || entry is not FileInfo file ||
                (file.Attributes & (FileAttributes.ReparsePoint | FileAttributes.Device)) != 0)
                throw Conflict();
            ReadOnlySpan<byte> expected = files[file.Name];
            // All three payloads are nonempty. Reject pipes before attempting a blocking open.
            if (file.Length != expected.Length) throw Conflict();
            using var stream = file.OpenRead();
            if (!SnapshotFiles.IsSingleRegularFile(stream.SafeFileHandle)) throw Conflict();
            while (!expected.IsEmpty)
            {
                var n = stream.Read(buffer[..Math.Min(buffer.Length, expected.Length)]);
                if (n == 0 || !buffer[..n].SequenceEqual(expected[..n])) throw Conflict();
                expected = expected[n..];
            }
            if (stream.ReadByte() != -1) throw Conflict();
        }
        if (remaining.Count != 0) throw Conflict();
    }
}
