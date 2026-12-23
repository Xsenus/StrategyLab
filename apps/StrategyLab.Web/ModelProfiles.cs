using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text.Json;

// The host owns the names and directories. No path, profile name or cleanup
// instruction is ever accepted from the worker. One connection per model call.
internal sealed class ModelProfiles : IAsyncDisposable
{
    readonly CancellationTokenSource stop = new();
    readonly Task serving;
    int released;

    internal bool Confirmed(bool enabled) => Volatile.Read(ref released) == (enabled ? 14 : 0);

    internal static ModelProfiles? Prepare(ProcessStartInfo start)
    {
        if (!OperatingSystem.IsWindows()) return null;
        var name = $"StrategyLab.Model.{Guid.NewGuid():N}";
        var pipe = new NamedPipeServerStream(name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
            PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly | PipeOptions.FirstPipeInstance);
        start.Environment["STRATEGYLAB_MODEL_PIPE"] = name;
        return new ModelProfiles(pipe);
    }

    ModelProfiles(NamedPipeServerStream pipe)
    {
        serving = Serve(pipe, stop.Token);
    }

    public async ValueTask DisposeAsync()
    {
        try
        {
            stop.Cancel();
            await serving;
        }
        finally { stop.Dispose(); }
    }

    async Task Serve(NamedPipeServerStream pipe, CancellationToken token)
    {
        using (pipe)
        {
            var signal = new byte[1];
            try
            {
                // One proposal and six critiques, then a separate verification.
                for (int i = 0; i < 14; i++)
                {
                    await pipe.WaitForConnectionAsync(token);
                    if (await pipe.ReadAsync(signal, token) != 1 || signal[0] != 1) return;
                    if (!await Lend(pipe, signal, token)) return;
                    // Acknowledge only after both resources have been released.
                    Interlocked.Increment(ref released);
                    await pipe.WriteAsync(new byte[] { 1 }, token);
                    if (await pipe.ReadAsync(signal, token) != 0) return;
                    pipe.Disconnect();
                }
            }
            catch (OperationCanceledException) when (token.IsCancellationRequested) { }
            catch (IOException) when (!pipe.IsConnected || token.IsCancellationRequested) { }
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
