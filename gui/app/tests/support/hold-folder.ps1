# Keeps a folder or junction from being removed until this process's input closes, for nsis-uninstall.test.mjs.
param([Parameter(Mandatory = $true)][string]$Path)

$ErrorActionPreference = "Stop"
Add-Type -Namespace Native -Name Files -MemberDefinition @"
[DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
public static extern Microsoft.Win32.SafeHandles.SafeFileHandle CreateFileW(
    string name, uint access, uint share, IntPtr security, uint disposition, uint flags, IntPtr template);
"@
# FILE_LIST_DIRECTORY, shared for reading and writing but not deleting, OPEN_EXISTING, and
# FILE_FLAG_BACKUP_SEMANTICS with FILE_FLAG_OPEN_REPARSE_POINT: the junction, not what it points to.
$handle = [Native.Files]::CreateFileW($Path, 1, 3, [IntPtr]::Zero, 3, 0x02200000, [IntPtr]::Zero)
if ($handle.IsInvalid) { throw "Could not open $Path." }
[Console]::Out.WriteLine("held")
[void][Console]::In.ReadLine()
$handle.Close()
