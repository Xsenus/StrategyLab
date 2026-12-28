using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text.Json;

// Only the owner creates names and directories. No path, profile name or cleanup
// instruction is ever accepted from the worker. One connection per profile.
internal sealed class ModelProfiles : IAsyncDisposable
{
    readonly CancellationTokenSource stop = new();
    readonly Task<bool> serving;
    readonly bool checkInstallation;
    readonly int calls;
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
        if (Volatile.Read(ref released) != calls) stop.Cancel();
        try
        {
            if (!await serving.WaitAsync(TimeSpan.FromSeconds(5), token)) return false;
        }
        catch (TimeoutException)
        {
            stop.Cancel();
            return false;
        }
        int count = expected ? calls : 0;
        return enabled == expected && (!checkInstallation || Installed() == expected) && requested == count && released == count;
    }

    internal static ModelProfiles? Prepare(ProcessStartInfo start, bool grid = false)
    {
        if (!OperatingSystem.IsWindows()) return null;
        if (grid) start.Environment["STRATEGYLAB_WINDOWS_GRID"] = "1";
        return Listen(start, "STRATEGYLAB_MODEL_PIPE", grid ? 1 : 14, checkInstallation: !grid);
    }

    // One session each for the calculation and its independent reconstruction.
    // These profiles stay active while the second channel handles model calls.
    internal static ModelProfiles? PrepareResearch(ProcessStartInfo start)
    {
        if (!OperatingSystem.IsWindows()) return null;
        start.ArgumentList.Add("--isolated-research");
        return Listen(start, "STRATEGYLAB_RESEARCH_PIPE", 2, checkInstallation: false);
    }

    internal static ModelProfiles PrepareLanguage(ProcessStartInfo start, string workspace)
    {
        foreach (var key in new[] { "TMP", "TEMP", "TMPDIR" }) start.Environment[key] = workspace;
        return Listen(start, "STRATEGYLAB_MODEL_PIPE", 1, checkInstallation: false, workspace);
    }

    static ModelProfiles Listen(ProcessStartInfo start, string key, int calls, bool checkInstallation,
                                string? workspace = null)
    {
        bool expected = !checkInstallation || Installed();
        var name = $"StrategyLab.Model.{Guid.NewGuid():N}";
        var pipe = new NamedPipeServerStream(name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
            PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly | PipeOptions.FirstPipeInstance);
        start.Environment[key] = name;
        return new ModelProfiles(pipe, expected, calls, checkInstallation, workspace);
    }

    ModelProfiles(NamedPipeServerStream pipe, bool expected, int calls, bool checkInstallation, string? workspace)
    {
        this.calls = calls;
        this.checkInstallation = checkInstallation;
        this.expected = expected;
        serving = Serve(pipe, stop.Token, workspace);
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

    async Task<bool> Serve(NamedPipeServerStream pipe, CancellationToken token, string? workspace)
    {
        using (pipe)
        {
            var signal = new byte[1];
            try
            {
                for (int i = 0; i < calls; i++)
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
                    if (!await Lend(pipe, signal, token, workspace)) return false;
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

    // The short-lived owner is outside the Python job. Only the server holds
    // the write end of its stdin. Losing this server also releases the lease.
    static ProcessStartInfo OwnerStart()
    {
        string exe = Environment.ProcessPath ?? throw new InvalidOperationException();
        var start = new ProcessStartInfo(exe)
        {
            // The owner can outlive a crashed host. Do not keep its working
            // tree open while retrying cleanup. All lease paths are absolute.
            WorkingDirectory = Environment.SystemDirectory,
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardInputEncoding = new System.Text.UTF8Encoding(false)
        };
        start.Environment.Clear();
        if (Path.GetFileName(exe).Equals("dotnet.exe", StringComparison.OrdinalIgnoreCase))
            start.ArgumentList.Add(typeof(ModelProfiles).Assembly.Location);
        else
        {
            // An apphost can be using a portable runtime not installed globally.
            // Reuse the loaded runtime's root, never an ambient search path.
            var runtime = new DirectoryInfo(RuntimeEnvironment.GetRuntimeDirectory());
            if (runtime.Parent is { Name: "Microsoft.NETCore.App", Parent.Name: "shared" } framework &&
                framework.Parent.Parent is { } root)
                start.Environment["DOTNET_ROOT_X64"] = root.FullName;
        }
        start.ArgumentList.Add("--model-owner");
        foreach (var key in new[] { "SystemRoot", "WINDIR", "TEMP", "TMP" })
            if (Environment.GetEnvironmentVariable(key) is { } value) start.Environment[key] = value;
        return start;
    }

    static async Task<bool> Lend(NamedPipeServerStream pipe, byte[] signal, CancellationToken token, string? workspace)
    {
        var start = OwnerStart();
        if (workspace != null)
            foreach (var key in new[] { "TMP", "TEMP" }) start.Environment[key] = workspace;
        using var owner = Process.Start(start) ?? throw new IOException("Model owner unavailable");
        var error = owner.StandardError.ReadToEndAsync();
        bool finished = false;
        try
        {
            owner.StandardInput.BaseStream.WriteByte(1);
            owner.StandardInput.BaseStream.Flush();
            string? offer = await owner.StandardOutput.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(10), token);
            if (string.IsNullOrEmpty(offer) || offer.Length >= 4096) return false;
            await pipe.WriteAsync(System.Text.Encoding.UTF8.GetBytes(offer + "\n"), token);
            finished = await pipe.ReadAsync(signal, token) == 1 && signal[0] == 2;
            if (finished) owner.StandardInput.BaseStream.WriteByte(2);
        }
        finally
        {
            // Do not cancel cleanup with the request. Never kill the owner
            // while it may be releasing a profile after a worker crash.
            owner.StandardInput.Close();
            await Task.WhenAll(owner.WaitForExitAsync(), error).WaitAsync(TimeSpan.FromSeconds(13));
        }
        return finished && owner.ExitCode == 0 && (await error).Length == 0;
    }

    internal static async Task<int> OwnAsync()
    {
        if (!OperatingSystem.IsWindows() || !Console.IsInputRedirected || !Console.IsOutputRedirected)
            return 2;
        try
        {
            var control = Console.OpenStandardInput();
            if (await Task.Run(control.ReadByte).WaitAsync(TimeSpan.FromSeconds(10)) != 1) return 2;
            return await Allocate(control) ? 0 : 3;
        }
        catch (Exception)
        {
            // A failed cleanup or a lost parent must never produce a success
            // code or leak profile names and temporary paths into logs.
            return 3;
        }
    }

    static async Task<bool> Allocate(Stream control)
    {
        string id = Guid.NewGuid().ToString("N");
        string profile = $"StrategyLab.{id}";
        string temp = WorkerProcess.WindowsTempDirectory(launchingWorker: false);
        string path = Path.Combine(temp, $"sl-owner-{id}.lease");
        var folder = new DirectoryInfo(Path.Combine(temp, "sl-model-" + Path.GetRandomFileName()));
        bool released;
        // A crash can happen inside either native creation call. Persist both
        // intended names first and keep the record locked through cleanup.
        using (var marker = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None))
        {
            marker.Write(JsonSerializer.SerializeToUtf8Bytes(new { schema = 1, profile, folder = folder.Name }));
            marker.Flush(flushToDisk: true);
            released = await LendProfile();
        }
        // Only a completed cleanup reaches this point, even on a lost parent.
        // Leave an unlocked record on failure. Never sweep previous owners.
        await Retry(() => File.Delete(path));
        return released;

        async Task<bool> LendProfile()
        {
            int hr = CreateAppContainerProfile(profile, profile, "Temporary StrategyLab model", 0, 0, out var sid);
            if (hr != 0) return false;
            try
            {
                FreeSid(sid);
                // The name is already recorded. Only enter the deletion scope
                // for an exclusively created directory, never an existing one.
                if (!CreateDirectoryW(@"\\?\" + folder.FullName, 0)) return false;
                try
                {
                    Console.WriteLine(JsonSerializer.Serialize(new[] { profile, folder.FullName }));
                    // Match the server's maximum lifetime for one calculation.
                    return await Task.Run(control.ReadByte).WaitAsync(TimeSpan.FromMinutes(15)) == 2;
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

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    static extern bool CreateDirectoryW(string path, nint securityAttributes);

    [DllImport("userenv.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern int CreateAppContainerProfile(string name, string display, string description,
        nint capabilities, uint count, out nint sid);

    [DllImport("userenv.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern int DeleteAppContainerProfile(string name);

    [DllImport("advapi32.dll", ExactSpelling = true)]
    static extern nint FreeSid(nint sid);
}
