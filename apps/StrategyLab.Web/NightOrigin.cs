using System.Diagnostics;
using System.Text.Json;

static class NightOrigin
{
    // Called only for a newly inserted job, never for a replay or a web submission.
    // Windows event 129 independently supplies the scheduler's actual launcher PID.
    public static bool Record(Guid id, string dataset, DateTime created)
    {
        var args = Environment.GetCommandLineArgs();
        if (args.Length != 4 || args[1] != "--nightly" || args[2] != "--launcher" ||
            !int.TryParse(args[3], out int pid) || pid <= 0) return false;
        var db = Environment.GetEnvironmentVariable("STRATEGYLAB_DATABASE") == "strategylab_test"
            ? "strategylab_test" : "strategylab_dev";
        try
        {
            using var launcher = Process.GetProcessById(pid);
            var started = launcher.StartTime.ToUniversalTime();
            var directory = Directory.CreateDirectory(Path.Combine("runs", "night-origin", db));
            var path = Path.Combine(directory.FullName, $"{id:D}.json");
            using var file = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None);
            JsonSerializer.Serialize(file, new { id, dataset, created, pid, started });
            file.Flush(true);
            return true;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or
                                   ArgumentException or InvalidOperationException or
                                   System.ComponentModel.Win32Exception)
        {
            // The INSERT already committed. Leave the queue usable and the audit unconfirmed.
            Console.Error.WriteLine("Night origin unavailable. Check the launcher and local receipt.");
            return false;
        }
    }
}
