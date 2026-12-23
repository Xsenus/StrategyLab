using System.Diagnostics;
using System.Text.Json;

// Offline recovery only. The caller supplies a private staging directory with
// one pinned input and no results. It publishes only after comparing the digest.
internal static class ReportReplay
{
    internal static async Task<int> Run(string[] args)
    {
        if (!OperatingSystem.IsWindows() || args is not ["--recover-research", var stage] ||
            !Console.IsInputRedirected || !Console.IsOutputRedirected ||
            !Path.IsPathFullyQualified(stage) || !Path.GetFileName(stage).StartsWith(".restore-", StringComparison.Ordinal))
            return 2;
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(15));
            var token = timeout.Token;
            // The producer limits the UTF-8 request to 512 KiB. Enforce that
            // independently, before decoding and without waiting for EOF on overflow.
            var bytes = new byte[512 * 1024 + 1];
            using var source = Console.OpenStandardInput();
            int length = await source.ReadAtLeastAsync(bytes, bytes.Length, throwOnEndOfStream: false,
                cancellationToken: token).AsTask().WaitAsync(token);
            if (length == bytes.Length) return 2;
            var input = new System.Text.UTF8Encoding(false, true).GetString(bytes, 0, length);
            using var job = JsonDocument.Parse(input);
            var spec = job.RootElement.GetProperty("spec").Deserialize<Spec>(JsonSerializerOptions.Web);
            if (spec?.Day == null || spec != Nightly.ForDay(spec.Day).Spec) return 2;
            var version = job.RootElement.GetProperty("dataset").GetString();
            if (!Storage.IsDigest(version) || (File.GetAttributes(stage) & FileAttributes.ReparsePoint) != 0 ||
                Directory.EnumerateFileSystemEntries(stage).Any(p => Path.GetFileName(p) is not ("versions" or "snapshots")))
                return 2;
            var storage = new Storage(stage);
            using var snapshot = await storage.OpenSnapshot("research", version!, token);
            if (snapshot == null) return 3;
            var digest = await Replay(input, storage, token);
            token.ThrowIfCancellationRequested();
            Console.WriteLine(digest);
            return 0;
        }
        catch (Exception)
        {
            // Do not echo paths, request data, or diagnostics from a failed worker.
            return 3;
        }
    }

    static async Task<string> Replay(string input, Storage storage, CancellationToken token)
    {
        var start = WorkerProcess.Create(storage.Root);
        await using var model = ModelProfiles.Prepare(start) ?? throw new InvalidOperationException();
        await using var roles = ModelProfiles.PrepareResearch(start) ?? throw new InvalidOperationException();
        using var budget = WorkerBudget.Prepare(start) ?? throw new InvalidOperationException();
        using var worker = Process.Start(start) ?? throw new IOException();
        try
        {
            var errors = worker.StandardError.BaseStream.CopyToAsync(Stream.Null, token);
            var sent = WorkerPipe.Send(worker, input);
            string? digest = null;
            while (await worker.StandardOutput.ReadLineAsync(token).AsTask().WaitAsync(token) is { } line)
            {
                if (digest != null) throw new InvalidDataException();
                if (Storage.IsDigest(line)) digest = line;
                else if (!int.TryParse(line, out int progress) || progress is < 1 or > 95) throw new InvalidDataException();
            }
            await Task.WhenAll(worker.WaitForExitAsync(token), errors, sent).WaitAsync(token);
            if (worker.ExitCode != 0 || !await sent || budget.Failure(worker.ExitCode) != null ||
                digest == null || !await roles.ConfirmAsync(true, token))
                throw new InvalidDataException();
            using var summary = JsonDocument.Parse(storage.Summary(digest));
            var enabled = summary.RootElement.GetProperty("research").GetProperty("model").GetBoolean();
            if (!await model.ConfirmAsync(enabled, token)) throw new InvalidDataException();
            return digest;
        }
        finally
        {
            if (!worker.HasExited)
            {
                worker.Kill(entireProcessTree: true);
                await worker.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
            }
        }
    }
}
