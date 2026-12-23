using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

// One Windows job per queue lease. The runner owns the last persistent handle.
// The Python interpreter joins before loading the calculation or its verifier.
internal sealed class WorkerBudget : IDisposable
{
    internal const long DefaultBytes = 4L << 30;
    private const int AssociateCompletionPort = 7, ExtendedLimitInformation = 9;
    private const uint JobMemory = 0x200, KillOnClose = 0x2000, MemoryLimitMessage = 10;
    private const int WaitTimeout = 258;
    private readonly SafeFileHandle job;
    private readonly SafeFileHandle port;
    private bool exceeded;

    internal static WorkerBudget? Prepare(ProcessStartInfo start, long bytes = DefaultBytes)
    {
        if (!OperatingSystem.IsWindows()) return null;
        if (!Environment.Is64BitProcess) throw new Win32Exception(50); // ERROR_NOT_SUPPORTED
        if (bytes <= 0 || bytes > DefaultBytes) throw new ArgumentOutOfRangeException(nameof(bytes));
        int index = start.ArgumentList.IndexOf("src/search.py");
        if (index < 0) throw new InvalidOperationException("Missing worker entry point");
        string name = $@"Local\StrategyLab-{Guid.NewGuid():N}";
        start.ArgumentList[index] = "src/worker_windows.py";
        start.ArgumentList.Insert(index + 1, name);
        return new WorkerBudget(name, (nuint)bytes);
    }

    private WorkerBudget(string name, nuint bytes)
    {
        job = CreateJobObjectW(0, name);
        int error = Marshal.GetLastPInvokeError();
        if (job.IsInvalid || error == 183) // ERROR_ALREADY_EXISTS
        {
            job.Dispose();
            throw new Win32Exception(error);
        }
        try
        {
            port = CreateIoCompletionPort(-1, 0, 0, 1);
            if (port.IsInvalid) throw new Win32Exception(Marshal.GetLastPInvokeError());
            var association = new Association { Key = 1, Port = port.DangerousGetHandle() };
            if (!SetInformationJobObject(job, AssociateCompletionPort, ref association, Marshal.SizeOf<Association>()))
                throw new Win32Exception(Marshal.GetLastPInvokeError());
            var limits = new Limits { Flags = JobMemory | KillOnClose, JobBytes = bytes };
            if (!SetInformationJobObject(job, ExtendedLimitInformation, ref limits, Marshal.SizeOf<Limits>()))
                throw new Win32Exception(Marshal.GetLastPInvokeError());
        }
        catch
        {
            port?.Dispose();
            job.Dispose();
            throw;
        }
    }

    internal bool Exceeded()
    {
        // The kernel enforces the limit. Notifications also catch allocation
        // failures in a descendant before a successful-looking result is used.
        while (!exceeded)
        {
            if (!GetQueuedCompletionStatus(port, out uint message, out _, out _, 0))
            {
                int error = Marshal.GetLastPInvokeError();
                if (error == WaitTimeout) break;
                throw new Win32Exception(error);
            }
            exceeded = message == MemoryLimitMessage;
        }
        return exceeded;
    }

    internal static bool Exceeded(WorkerBudget? budget, Process worker)
    {
        if (budget != null) return budget.Exceeded();
        // Non-Windows fallback is sampled and applies only to the main process.
        worker.Refresh();
        try { return !worker.HasExited && worker.WorkingSet64 > DefaultBytes; }
        catch (Exception e) when ((e is InvalidOperationException or Win32Exception) && worker.HasExited)
        {
            return false;
        }
    }

    internal string? Failure(int exitCode) =>
        Exceeded() || exitCode == 85 ? "MEMORY_LIMIT" : exitCode == 84 ? "WORKER_UNAVAILABLE" : null;

    public void Dispose()
    {
        job.Dispose();
        port.Dispose();
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Association { public nint Key, Port; }

    // JOBOBJECT_EXTENDED_LIMIT_INFORMATION (basic limits, IO counters, memory).
    [StructLayout(LayoutKind.Sequential)]
    private struct Limits
    {
        public long ProcessTime, JobTime;
        public uint Flags;
        public nuint MinimumWorkingSet, MaximumWorkingSet;
        public uint ActiveProcesses;
        public nuint Affinity;
        public uint PriorityClass, SchedulingClass;
        public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
        public nuint ProcessBytes, JobBytes, PeakProcessBytes, PeakJobBytes;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern SafeFileHandle CreateJobObjectW(nint attributes, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern SafeFileHandle CreateIoCompletionPort(nint file, nint existing, nuint key, uint threads);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int type, ref Limits data, int length);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int type, ref Association data, int length);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetQueuedCompletionStatus(SafeFileHandle port, out uint message, out nuint key,
        out nint value, uint timeout);
}
