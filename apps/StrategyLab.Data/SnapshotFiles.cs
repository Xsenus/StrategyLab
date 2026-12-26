using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace StrategyLab.Data;

// Directory.Move on Unix can replace an empty directory created during the move.
// FileInfo has no link count. Both snapshot import and queue control use
// the same handle-based check for a regular file with a single name.
internal static class SnapshotFiles
{
    public static void MoveNew(string source, string target)
    {
        if (OperatingSystem.IsWindows())
        {
            Directory.Move(source, target);
            return;
        }
        const int currentDirectory = -100; // AT_FDCWD
        const uint noReplace = 1; // Linux RENAME_NOREPLACE
        const uint exclusive = 4; // Darwin RENAME_EXCL
        int result = OperatingSystem.IsLinux()
            ? renameat2(currentDirectory, source, currentDirectory, target, noReplace)
            : OperatingSystem.IsMacOS() ? renamex_np(source, target, exclusive)
            : throw new IOException("Exclusive rename unavailable");
        if (result != 0) throw new IOException("Exclusive rename failed");
    }

    public static bool IsSingleRegularFile(SafeFileHandle handle)
    {
        const int typeMask = 0xf000, regular = 0x8000;
        if (OperatingSystem.IsWindows())
        {
            const int standardInfo = 1; // FILE_INFO_BY_HANDLE_CLASS.FileStandardInfo
            if (!GetFileInformationByHandleEx(handle, standardInfo, out var info, Marshal.SizeOf<WindowsInfo>()))
                throw new IOException("Cannot read file information");
            return info.Links == 1;
        }
        if (OperatingSystem.IsLinux())
        {
            const int emptyPath = 0x1000; // AT_EMPTY_PATH, inspect the open descriptor
            const uint fields = 1 | 4; // STATX_TYPE | STATX_NLINK
            if (statx(handle, "", emptyPath, fields, out var info) != 0 || (info.Mask & fields) != fields)
                throw new IOException("Cannot read file information");
            return info.Links == 1 && (info.Mode & typeMask) == regular;
        }
        if (OperatingSystem.IsMacOS())
        {
            int result = RuntimeInformation.ProcessArchitecture == Architecture.X64
                ? FStat64(handle, out var info) : FStat(handle, out info);
            if (result != 0) throw new IOException("Cannot read file information");
            return info.Links == 1 && (info.Mode & typeMask) == regular;
        }
        throw new IOException("File information unavailable");
    }

    // Fixed layouts from FILE_STANDARD_INFO, Linux struct statx and Darwin
    // struct stat (64-bit inode). Reserve space for all fields written by the OS.
    [StructLayout(LayoutKind.Explicit, Size = 24)]
    struct WindowsInfo
    {
        [FieldOffset(16)] public uint Links;
    }

    [StructLayout(LayoutKind.Explicit, Size = 256)]
    struct LinuxInfo
    {
        [FieldOffset(0)] public uint Mask;
        [FieldOffset(16)] public uint Links;
        [FieldOffset(28)] public ushort Mode;
    }

    [StructLayout(LayoutKind.Explicit, Size = 144)]
    struct MacInfo
    {
        [FieldOffset(4)] public ushort Mode;
        [FieldOffset(6)] public ushort Links;
    }

    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind, out WindowsInfo info, int size);

    [DllImport("libc")]
    static extern int renameat2(int from, string source, int to, string target, uint flags);

    [DllImport("libc")]
    static extern int statx(SafeFileHandle fd, string path, int flags, uint mask, out LinuxInfo info);

    [DllImport("libc")]
    static extern int renamex_np(string source, string target, uint flags);

    [DllImport("libc", EntryPoint = "fstat$INODE64")]
    static extern int FStat64(SafeFileHandle fd, out MacInfo info);

    [DllImport("libc", EntryPoint = "fstat")]
    static extern int FStat(SafeFileHandle fd, out MacInfo info);
}
