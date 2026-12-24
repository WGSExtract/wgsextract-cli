# The runtime ID survives a failed setup and a retry, independently of the
# install manifest. Never infer ownership from a path or an environment setting.
function Get-SetupInstallId([string]$InstallDir) {
    $file = Join-Path $InstallDir ".wgsextract-install-id"
    if (-not [IO.File]::Exists($file)) {
        $stream = [IO.File]::Open($file, "CreateNew", "Write", "None")
        try {
            $id = [Text.Encoding]::ASCII.GetBytes([guid]::NewGuid().ToString("N"))
            $stream.Write($id, 0, $id.Length)
        } finally { $stream.Dispose() }
    }
    $id = Read-SetupInstallId $InstallDir
    if (-not $id) { throw "Invalid WGS Extract install ID in $InstallDir" }
    return $id
}

function Read-SetupInstallId([string]$InstallDir) {
    $file = [IO.FileInfo]::new([IO.Path]::Combine($InstallDir, ".wgsextract-install-id"))
    if ($file.Exists -and -not ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $file.Length -eq 32) {
        $id = [IO.File]::ReadAllText($file.FullName)
        if ($id -cmatch '\A[0-9a-f]{32}\z') { return $id }
    }
}

# Not Get-FileHash: Windows PowerShell 5.1 started from PowerShell 7 inherits a
# PSModulePath that hides it.
function Get-SetupFileHash([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    try {
        $sha256 = [Security.Cryptography.SHA256]::Create()
        try { return [BitConverter]::ToString($sha256.ComputeHash($stream)).Replace("-", "") }
        finally { $sha256.Dispose() }
    } finally { $stream.Dispose() }
}

function Test-LocalSetupPath([string]$Path) {
    if ([IO.Path]::DirectorySeparatorChar -eq "/") { return $Path -match '^/[^/\\]' }
    # Reject UNC, device and drive-relative names before probing the filesystem.
    if ($Path -notmatch '^[a-zA-Z]:[\\/]') { return $false }
    return [IO.DriveInfo]::new($Path.Substring(0, 1)).DriveType -in "Fixed", "Removable", "Ram"
}

function Test-SetupDirectoryOwner([string]$Path, [string]$InstallId) {
    if ($InstallId -cnotmatch '\A[0-9a-f]{32}\z' -or -not (Test-LocalSetupPath $Path)) { return $false }
    $full = [IO.Path]::GetFullPath($Path).TrimEnd([IO.Path]::DirectorySeparatorChar)
    $marker = [IO.FileInfo]::new([IO.Path]::Combine($full, ".wgsextract-owner"))
    if (-not $marker.Exists -or ($marker.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    # Bind the marker to the original path too: a copy isn't ours to remove.
    $expected = "$InstallId`n$full"
    return $marker.Length -eq [Text.Encoding]::UTF8.GetByteCount($expected) -and
        [IO.File]::ReadAllText($marker.FullName).Equals($expected, [StringComparison]::Ordinal)
}

function New-SetupDirectory([string]$Path, [string]$InstallId, $Created) {
    # Existing overrides may point to shared storage. Setup can still use it,
    # but must not claim it for automatic removal.
    if (-not (Test-LocalSetupPath $Path)) {
        [IO.Directory]::CreateDirectory($Path) | Out-Null
        return $false
    }
    if ([IO.Directory]::Exists($Path)) { return Test-SetupDirectoryOwner $Path $InstallId }
    $full = [IO.Path]::GetFullPath($Path).TrimEnd([IO.Path]::DirectorySeparatorChar)
    # Publish the marker and folder together. Move fails rather than claiming a
    # directory created by somebody else after the existence check.
    $stage = [IO.Path]::Combine([IO.Path]::GetDirectoryName($full), ".wgse-" + [guid]::NewGuid().ToString("N"))
    $marker = [IO.Path]::Combine($stage, ".wgsextract-owner")
    [IO.Directory]::CreateDirectory($stage) | Out-Null
    try {
        [IO.File]::WriteAllText($marker, "$InstallId`n$full")
        [IO.Directory]::Move($stage, $full)
    } catch {
        [IO.File]::Delete($marker)
        [IO.Directory]::Delete($stage)
        throw
    }
    if ($null -ne $Created) { $Created.Add($full) }
    return $true
}

function Write-SetupInventoryEntries([string]$Root, [IO.StreamWriter]$Writer, [string]$Temporary) {
    $pending = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
    $pending.Push([IO.DirectoryInfo]::new($Root))
    while ($pending.Count) {
        foreach ($child in $pending.Pop().EnumerateFileSystemInfos()) {
            if ($child.FullName -eq $Temporary -or ($child.Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
            if ($child -is [IO.DirectoryInfo]) { $pending.Push($child) }
            $Writer.WriteLine($child.FullName.Substring($Root.Length + 1))
        }
    }
}

# Only for the freshly unpacked archive or cache/env folders created by this
# Setup. Re-scanning pre-existing directories could adopt users' files.
function Write-SetupFileInventory([string]$Root, [string]$InstallId) {
    $temporary = $null
    try {
        # Enumeration returns long names even when $Root has 8.3 ones.
        $Root = [IO.Path]::GetFullPath($Root).TrimEnd([IO.Path]::DirectorySeparatorChar)
        if ([IO.File]::GetAttributes($Root) -band [IO.FileAttributes]::ReparsePoint) { return }
        $index = [IO.Path]::Combine($Root, ".wgsextract-installed-files")
        $candidate = [IO.Path]::Combine($Root, [IO.Path]::GetRandomFileName())
        $stream = [IO.File]::Open($candidate, "CreateNew", "Write", "None")
        $temporary = $candidate
        try {
            $writer = [IO.StreamWriter]::new($stream)
            try {
                $writer.WriteLine($InstallId)
                $writer.WriteLine(".wgsextract-installed-files")
                Write-SetupInventoryEntries $Root $writer $temporary
            } finally { $writer.Dispose() }
        } finally { $stream.Dispose() }
        # Publish only a complete scan. File.Move never replaces an existing record.
        [IO.File]::Move($temporary, $index)
    } catch {
        Write-Warning "Could not record installed files in ${Root}. Setup will continue. Uninstall may keep more files. $_"
        if ($temporary) {
            try { [IO.File]::Delete($temporary) }
            catch { Write-Warning "Could not remove unfinished inventory ${temporary}: $_" }
        }
    }
}

function Initialize-SetupPixiDirectories([string]$Base, [string]$InstallId, $Created) {
    $ownBase = New-SetupDirectory $Base $InstallId
    foreach ($name in "cache", "envs") {
        $child = Join-Path $Base $name
        if ((New-SetupDirectory $child $InstallId $Created) -and -not $ownBase) { $child }
    }
    if ($ownBase) { $Base }
}
