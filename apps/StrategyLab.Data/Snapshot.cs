namespace StrategyLab.Data;

internal static class Snapshot
{
    // Each writer prepares an independent directory on the destination volume.
    // An identical retry verifies the existing bytes instead of replacing them.
    public static void Publish(string root, string id, byte[] raw, byte[] bars, byte[] manifest)
    {
        var folder = Directory.CreateDirectory(root);
        var final = Path.Combine(folder.FullName, id);
        var files = new Dictionary<string, byte[]>
        {
            ["source.csv"] = raw,
            ["bars.csv"] = bars,
            ["manifest.json"] = manifest
        };
        if (!Directory.Exists(final))
        {
            var staging = Path.Combine(folder.FullName, $".pending-{Guid.NewGuid():N}");
            Directory.CreateDirectory(staging);
            try
            {
                foreach (var (name, content) in files)
                    File.WriteAllBytes(Path.Combine(staging, name), content);
                try { Directory.Move(staging, final); }
                catch (IOException) when (Directory.Exists(final)) { /* concurrent publish */ }
            }
            finally
            {
                if (Directory.Exists(staging))
                {
                    foreach (var name in files.Keys)
                        File.Delete(Path.Combine(staging, name));
                    Directory.Delete(staging);
                }
            }
        }

        foreach (var (name, expected) in files)
        {
            var path = Path.Combine(final, name);
            var current = new FileInfo(path);
            if (!current.Exists || current.Length != expected.Length ||
                !File.ReadAllBytes(path).AsSpan().SequenceEqual(expected))
                throw new InvalidBatch("SNAPSHOT_CONFLICT", 0);
        }
    }
}
