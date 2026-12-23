using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text.Json;

// The host owns the names and directories. No path, profile name or cleanup
// instruction is ever accepted from the worker. One connection per model call.
internal sealed class ModelProfiles : IAsyncDisposable
{
    readonly CancellationTokenSource stop = new();
    readonly Task<bool> serving;
    const int Calls = 14;
    readonly bool expected;
    int requested;
    int released;

    // WorkerProcess uses src relative to the same working directory. Only a
    // missing optional file permits controls. Access and path errors must fail.
    static bool Installed()
    {
        try
        {
            var attributes = File.GetAttributes(Path.Combine("src", "agents_lab.py"));
            if ((attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidDataException("Invalid model file");
            return true;
        }
        catch (FileNotFoundException) { return false; }
    }

    // Called after worker exit. Cancel an idle listener or an incomplete batch.
    // Once all calls are released the loop can only finish its final handshake.
    // No result may be published until Serve has closed the pipe successfully.
    internal async Task<bool> ConfirmAsync(bool enabled, CancellationToken token)
    {
        if (Volatile.Read(ref released) != Calls) stop.Cancel();
        try
        {
            if (!await serving.WaitAsync(TimeSpan.FromSeconds(5), token)) return false;
        }
        catch (TimeoutException)
        {
            stop.Cancel();
            return false;
        }
        int count = expected ? Calls : 0;
        return enabled == expected && Installed() == expected && requested == count && released == count;
    }

    internal static ModelProfiles? Prepare(ProcessStartInfo start)
    {
        if (!OperatingSystem.IsWindows()) return null;
        bool expected = Installed();
        var name = $"StrategyLab.Model.{Guid.NewGuid():N}";
        var pipe = new NamedPipeServerStream(name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
            PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly | PipeOptions.FirstPipeInstance);
        start.Environment["STRATEGYLAB_MODEL_PIPE"] = name;
        return new ModelProfiles(pipe, expected);
    }

    ModelProfiles(NamedPipeServerStream pipe, bool expected)
    {
        this.expected = expected;
        serving = Serve(pipe, stop.Token);
    }

    public async ValueTask DisposeAsync()
    {
        try
        {
            stop.Cancel();
            // Allow both bounded cleanup retries to finish after cancellation.
            await serving.WaitAsync(TimeSpan.FromSeconds(15));
        }
        finally { stop.Dispose(); }
    }

    async Task<bool> Serve(NamedPipeServerStream pipe, CancellationToken token)
    {
        using (pipe)
        {
            var signal = new byte[1];
            try
            {
                // One proposal and six critiques, then a separate verification.
                for (int i = 0; i < Calls; i++)
                {
                    try { await pipe.WaitForConnectionAsync(token); }
                    catch (OperationCanceledException) when (token.IsCancellationRequested)
                    {
                        // Only the never-connected, model-free case may finish idle.
                        return !expected && i == 0 && !pipe.IsConnected;
                    }
                    requested++;
                    if (!expected || await pipe.ReadAsync(signal, token) != 1 || signal[0] != 1)
                        return false;
                    if (!await Lend(pipe, signal, token)) return false;
                    // Acknowledge only after both resources have been released.
                    Interlocked.Increment(ref released);
                    await pipe.WriteAsync(new byte[] { 1 }, token);
                    if (await pipe.ReadAsync(signal, token) != 0) return false;
                    pipe.Disconnect();
                }
                return true;
            }
            catch (OperationCanceledException) when (token.IsCancellationRequested) { return false; }
            catch (IOException) when (!pipe.IsConnected || token.IsCancellationRequested) { return false; }
        }
    }

    static async Task<bool> Lend(NamedPipeServerStream pipe, byte[] signal, CancellationToken token)
    {
        string profile = $"StrategyLab.{Guid.NewGuid():N}";
        int hr = CreateAppContainerProfile(profile, profile, "Temporary StrategyLab model", 0, 0, out var sid);
        if (hr != 0) throw new InvalidOperationException($"AppContainer unavailable ({hr})");
        try
        {
            FreeSid(sid);
            var folder = Directory.CreateTempSubdirectory("sl-model-");
            try
            {
                var response = JsonSerializer.Serialize(new[] { profile, folder.FullName });
                await pipe.WriteAsync(System.Text.Encoding.UTF8.GetBytes(response + "\n"), token);
                return await pipe.ReadAsync(signal, token) == 1 && signal[0] == 2;
            }
            finally
            {
                await Retry(() => folder.Delete(recursive: true));
            }
        }
        finally
        {
            await Retry(() =>
            {
                int result = DeleteAppContainerProfile(profile);
                if (result != 0) throw new IOException($"AppContainer cleanup failed ({result})");
            });
        }
    }

    static async Task Retry(Action cleanup)
    {
        // The worker may have died with DLLs still mapped. Do not use the
        // cancelled attempt token for cleanup, or release an unrelated profile.
        var elapsed = Stopwatch.StartNew();
        while (true)
        {
            try { cleanup(); return; }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
            {
                if (elapsed.Elapsed >= TimeSpan.FromSeconds(5))
                    throw new InvalidOperationException("Model resource cleanup failed", ex);
                await Task.Delay(100);
            }
        }
    }

    [DllImport("userenv.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern int CreateAppContainerProfile(string name, string display, string description,
        nint capabilities, uint count, out nint sid);

    [DllImport("userenv.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern int DeleteAppContainerProfile(string name);

    [DllImport("advapi32.dll", ExactSpelling = true)]
    static extern nint FreeSid(nint sid);
}
