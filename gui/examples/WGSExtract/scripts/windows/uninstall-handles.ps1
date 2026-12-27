# Windows PowerShell 5.1 has no managed API for opening a child relative to
# a directory handle. Keep the same boundary as daemon/internal/confined:
# one component per NtOpenFile, no reparse, and delete on the checked handle.
if ("WgsUninstallEntry" -as [type]) { return }
Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

public sealed class WgsUninstallEntry : IDisposable {
    [StructLayout(LayoutKind.Sequential)]
    struct UnicodeName { public ushort Length, MaximumLength; public IntPtr Buffer; }
    [StructLayout(LayoutKind.Sequential)]
    struct ObjectAttributes {
        public int Length;
        public IntPtr RootDirectory, ObjectName;
        public uint Attributes;
        public IntPtr SecurityDescriptor, SecurityQualityOfService;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct IoStatus { public IntPtr Status, Information; }
    [StructLayout(LayoutKind.Sequential)]
    struct TagInfo { public FileAttributes Attributes; public uint Tag; }

    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern SafeFileHandle CreateFile(string path, uint access, FileShare share,
        IntPtr security, FileMode creation, uint flags, IntPtr template);
    [DllImport("ntdll.dll")]
    static extern int NtOpenFile(out SafeFileHandle file, uint access, ref ObjectAttributes attrs,
        out IoStatus status, FileShare share, uint options);
    [DllImport("ntdll.dll")]
    static extern int RtlNtStatusToDosError(int status);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind, out TagInfo info, int size);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool SetFileInformationByHandle(SafeFileHandle file, int kind, ref uint flags, int size);

    const uint ReadAttributes = 0x80, ListDirectory = 1, DeleteAccess = 0x10000;
    const uint OpenReparsePoint = 0x00200000, BackupSemantics = 0x02000000;
    const int FileAttributeTagInfo = 9, FileDispositionInfo = 4, FileDispositionInfoEx = 21;
    const uint DeleteEntry = 1, PosixSemantics = 2, IgnoreReadOnly = 0x10;
    readonly SafeFileHandle file;
    readonly string path;
    WgsUninstallEntry ancestor;

    WgsUninstallEntry(SafeFileHandle handle, string name) { file = handle; path = name; }

    static IOException Failure(string path, int code) {
        return new IOException(path + ": " + new Win32Exception(code).Message);
    }

    public static string ReparseKind(uint tag) {
        // IO_REPARSE_TAG_CLOUD through IO_REPARSE_TAG_CLOUD_F.
        if ((tag & ~0x0000F000u) == 0x9000001A) return "cloud placeholder";
        if (tag == 0xA0000003) return "junction";
        if (tag == 0xA000000C) return "symbolic link";
        return "reparse point";
    }

    TagInfo Inspect() {
        TagInfo info;
        if (!GetFileInformationByHandleEx(file, FileAttributeTagInfo, out info, Marshal.SizeOf(typeof(TagInfo))))
            throw Failure(path, Marshal.GetLastWin32Error());
        return info;
    }

    static void Check(TagInfo info, string path, bool directory) {
        if ((info.Attributes & FileAttributes.ReparsePoint) != 0)
            throw new InvalidDataException(path + ": " + ReparseKind(info.Tag));
        if (((info.Attributes & FileAttributes.Directory) != 0) != directory)
            throw new InvalidDataException(path + ": file type changed");
    }

    public static WgsUninstallEntry OpenRoot(string path, bool remove) {
        string drive = Path.GetPathRoot(path);
        if (drive.Length != 3 || drive[1] != ':' || path.Length <= drive.Length)
            throw new IOException("Expected a folder on a local drive: " + path);
        SafeFileHandle handle = CreateFile(drive, ReadAttributes, FileShare.ReadWrite | FileShare.Delete,
            IntPtr.Zero, FileMode.Open, BackupSemantics | OpenReparsePoint, IntPtr.Zero);
        if (handle.IsInvalid) throw Failure(drive, Marshal.GetLastWin32Error());
        WgsUninstallEntry current = new WgsUninstallEntry(handle, drive);
        try {
            Check(current.Inspect(), drive, true);
            string[] parts = path.Substring(drive.Length).Split('\\');
            for (int i = 0; i < parts.Length; ++i) {
                WgsUninstallEntry next = current.OpenChild(parts[i], true, remove && i == parts.Length - 1);
                next.ancestor = current;
                current = next;
            }
            return current;
        } catch { current.Dispose(); throw; }
    }

    SafeFileHandle Open(string name, uint access, FileShare share) {
        if (String.IsNullOrEmpty(name) || name == "." || name == ".." || name.Length > 32766 ||
            name.IndexOfAny(new char[] { '\\', '/', ':', '\0' }) >= 0)
            throw new IOException("Invalid child name: " + name);
        UnicodeName text = new UnicodeName();
        text.Length = (ushort)(name.Length * 2);
        text.MaximumLength = (ushort)(text.Length + 2);
        ObjectAttributes attrs = new ObjectAttributes();
        attrs.Length = Marshal.SizeOf(typeof(ObjectAttributes));
        attrs.RootDirectory = file.DangerousGetHandle();
        attrs.Attributes = 0x40; // OBJ_CASE_INSENSITIVE
        try {
            text.Buffer = Marshal.StringToHGlobalUni(name);
            attrs.ObjectName = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(UnicodeName)));
            Marshal.StructureToPtr(text, attrs.ObjectName, false);
            SafeFileHandle child;
            IoStatus io;
            int status = NtOpenFile(out child, access, ref attrs, out io, share, OpenReparsePoint);
            if (status < 0) throw Failure(Path.Combine(path, name), RtlNtStatusToDosError(status));
            return child;
        } finally {
            GC.KeepAlive(file);
            Marshal.FreeHGlobal(attrs.ObjectName);
            Marshal.FreeHGlobal(text.Buffer);
        }
    }

    public string DescribeReparse(string name) {
        using (var child = new WgsUninstallEntry(Open(name, ReadAttributes, FileShare.ReadWrite | FileShare.Delete), name))
            return ReparseKind(child.Inspect().Tag);
    }

    public WgsUninstallEntry OpenChild(string name, bool directory, bool remove) {
        // No FILE_SHARE_DELETE: a checked directory must not move out from
        // under its parent while its contents are being removed.
        uint access = ReadAttributes | (directory ? ListDirectory : 0) | (remove ? DeleteAccess : 0);
        var child = new WgsUninstallEntry(Open(name, access, remove ? FileShare.Read : FileShare.ReadWrite),
            Path.Combine(path, name));
        try {
            Check(child.Inspect(), child.path, directory);
            return child;
        } catch { child.Dispose(); throw; }
    }

    public void Delete(bool directory) {
        TagInfo info = Inspect();
        Check(info, path, directory);
        // Unlink on close even if a search handle still has the entry open.
        // Otherwise its parent can remain nonempty after the Pixi record is
        // gone, leaving nothing to identify the project on the next attempt.
        bool readOnly = (info.Attributes & FileAttributes.ReadOnly) != 0;
        uint flags = DeleteEntry | PosixSemantics | (readOnly ? IgnoreReadOnly : 0);
        if (SetFileInformationByHandle(file, FileDispositionInfoEx, ref flags, 4)) return;
        int code = Marshal.GetLastWin32Error();
        // Older Windows and non-NTFS volumes may lack the extended flags.
        // Never clear attributes shared by hard links or reopen by path.
        if (!readOnly && (code == 1 || code == 50 || code == 87)) {
            flags = DeleteEntry;
            if (SetFileInformationByHandle(file, FileDispositionInfo, ref flags, 4)) return;
            code = Marshal.GetLastWin32Error();
        }
        throw Failure(path, code);
    }

    public void RemoveFile(string name) {
        using (var child = OpenChild(name, false, true)) child.Delete(false);
    }

    public void Dispose() {
        file.Dispose();
        if (ancestor != null) ancestor.Dispose();
    }
}
'@
