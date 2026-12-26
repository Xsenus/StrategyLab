using System.Diagnostics;
using StrategyLab.Data;

// Local to one installation, shared by the console, the scheduler and the web process.
// A successful stop waits for in-flight admissions. Existing leases can still finish.
sealed class QueueGate(string database)
{
    readonly string path = Path.GetFullPath($"{database}.queue.local.lock");

    bool DirectFileExists()
    {
        const FileAttributes indirect = FileAttributes.Directory | FileAttributes.ReparsePoint | FileAttributes.Device;
        try
        {
            if ((File.GetAttributes(path) & indirect) != 0) throw new UnauthorizedAccessException();
            return true;
        }
        catch (FileNotFoundException) { return false; }
    }

    public async Task<FileStream> Enter(CancellationToken cancellation = default)
    {
        var elapsed = Stopwatch.StartNew();
        while (true)
        {
            cancellation.ThrowIfCancellationRequested();
            FileStream file;
            try
            {
                // OpenOrCreate can follow a dangling link. CreateNew fails if
                // a competing process wins creation and we retry below.
                var mode = DirectFileExists() ? FileMode.Open : FileMode.CreateNew;
                file = new FileStream(path, mode, FileAccess.ReadWrite, FileShare.None);
            }
            catch (IOException) when (elapsed.Elapsed < TimeSpan.FromSeconds(30))
            {
                await Task.Delay(50, cancellation);
                continue;
            }
            try
            {
                // Validate while holding the very same lock used for admissions,
                // claims and updates. Never reopen or replace the file to write.
                if (!DirectFileExists() || !SnapshotFiles.IsSingleRegularFile(file.SafeFileHandle))
                    throw new IOException("Unsafe queue file");
                return file;
            }
            catch (Exception error)
            {
                file.Dispose();
                if (error is DllNotFoundException or EntryPointNotFoundException)
                    throw new IOException("Cannot verify queue file", error);
                throw;
            }
        }
    }

    public async Task<bool> IsStopped(CancellationToken cancellation = default)
    {
        using var file = await Enter(cancellation);
        cancellation.ThrowIfCancellationRequested();
        return file.Length != 0;
    }

    public async Task<bool> SetStopped(bool stopped)
    {
        using var file = await Enter();
        // Any nonempty file blocks work. Only change a known marker.
        if (file.Length != 0)
        {
            if (file.Length != 1 || file.ReadByte() != 1) throw new IOException("Invalid queue marker");
            if (!stopped) file.SetLength(0);
        }
        else if (stopped) file.WriteByte(1);
        file.Flush(flushToDisk: true);
        return file.Length != 0;
    }
}
