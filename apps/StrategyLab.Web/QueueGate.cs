using System.Diagnostics;

// Local to one installation, shared by the console, the scheduler and the web process.
// A successful stop waits for in-flight admissions. Existing leases can still finish.
sealed class QueueGate(string database)
{
    readonly string path = Path.GetFullPath($"{database}.queue.local.lock");

    public async Task<FileStream> Enter()
    {
        var elapsed = Stopwatch.StartNew();
        while (true)
        {
            try
            {
                return new FileStream(path, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
            }
            catch (IOException) when (elapsed.Elapsed < TimeSpan.FromSeconds(30))
            {
                await Task.Delay(50);
            }
        }
    }

    public async Task<bool> IsStopped()
    {
        using var file = await Enter();
        return file.Length != 0;
    }

    public async Task<bool> SetStopped(bool stopped)
    {
        using var file = await Enter();
        if (stopped) file.WriteByte(1);
        else file.SetLength(0);
        file.Flush(flushToDisk: true);
        return file.Length != 0;
    }
}
