$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $PSCommandPath
. (Join-Path $scriptDir "wgsextract-msys2.ps1")
. (Join-Path $scriptDir "install-ownership.ps1")
. (Join-Path $scriptDir "setup-transaction.ps1")
. (Join-Path $scriptDir "uninstall-content.ps1")
. (Join-Path $scriptDir "uninstall-inventory.ps1")
$scriptsRoot = Split-Path -Parent $scriptDir
$bundleRoot = if ($env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE) {
    $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE
} else {
    Split-Path -Parent $scriptsRoot
}
# Setup installs the runtime in the app's data folder; apps up to 0.8.6 installed it in the workspace.
$legacyRuntime = Join-Path $bundleRoot "runtime\wgsextract-cli"
$runtimes = @(
    if ($env:WGSEXTRACT_GUI_APP_DATA) { Join-Path $env:WGSEXTRACT_GUI_APP_DATA "runtime\wgsextract-cli" }
    $legacyRuntime
)

# Keep removing independent items and leave the retry records on a partial uninstall.
$script:incomplete = $false
function Write-Incomplete([string]$Message) {
    Write-Warning $Message
    $script:incomplete = $true
}

# Some cleanup could not run, rather than keeping something on purpose. The app
# stops when it sees the failure, so what is left can still be retried.
$script:failed = $false
function Write-Failed([string]$Message) {
    Write-Incomplete $Message
    $script:failed = $true
}

# A file that is locked or denied after the retries is kept, with its records.
# Any other error means the cleanup itself broke.
function Write-RemovalError([string]$Message, $ErrorRecord) {
    $cause = $ErrorRecord.Exception.GetBaseException()
    if ($cause -is [IO.IOException] -or $cause -is [UnauthorizedAccessException]) {
        Write-Incomplete "${Message}: $ErrorRecord"
    } else {
        Write-Failed "${Message}: $ErrorRecord"
    }
}

# The daemon's persistent preflight worker runs Python directly from the
# detached environment. Its command line doesn't mention the app checkout.
function Test-DetachedPreflightWorker($Process, [string]$RuntimePath) {
    if (-not $Process.ExecutablePath -or
        $Process.CommandLine -notmatch '^(?:"[^"]+"|\S+)\s+-m\s+wgsextract_cli\.server\.plan_helper\s+--serve\s*$') { return $false }
    $python = [IO.FileInfo]::new($Process.ExecutablePath)
    $prefix = $python.Directory
    if ($python.Name -ne "python.exe" -or $prefix.Name -ne "default" -or
        $prefix.Parent.Name -ne "envs" -or -not $prefix.Parent.Parent.Parent -or
        (Get-RecordedFolderKind $prefix.Parent.Parent.Parent.FullName) -ne "envs") { return $false }
    return Test-AppEnvironment $prefix.FullName $RuntimePath
}

function Stop-RuntimeProcesses {
    param([Parameter(Mandatory = $true)][string]$RuntimePath)

    $escapedRuntime = $RuntimePath.Replace("\", "\\")
    $processes = @(Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and $_.CommandLine -and (
            $_.CommandLine -like "*$RuntimePath*" -or
            $_.CommandLine -like "*$escapedRuntime*" -or
            (Test-DetachedPreflightWorker $_ $RuntimePath)
        )
    })
    foreach ($process in $processes) {
        $name = $process.Name
        if ($process.CommandLine -match 'wgsextract_cli\.server\.plan_helper') {
            $name = "preflight worker"
            $modules = @(Get-Process -Id $process.ProcessId -Module -ErrorAction SilentlyContinue)
            if ($modules | Where-Object { $_.ModuleName -eq "pyexpat.pyd" }) { $name += " using pyexpat.pyd" }
        }
        Write-Host "Stopping WGS Extract runtime process $name (PID $($process.ProcessId))."
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
    if ($processes.Count -gt 0) {
        Start-Sleep -Seconds 1
    }
}

# Match Setup's locations independently of the manifest, and only for the
# operation Setup records. A PATH entry must never authorize directory removal.
function Test-SetupItemPath {
    param([string]$Path, [string]$ItemType)

    $pixiHome = if ($env:PIXI_HOME) { $env:PIXI_HOME } else { Join-Path $HOME ".pixi" }
    $allowed = switch ($ItemType) {
        "directory" {
            $pixiHome
            $base = if ($env:WGSEXTRACT_PIXI_BASE_DIR) { $env:WGSEXTRACT_PIXI_BASE_DIR }
                elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "WGSExtractPixi" }
            if ($base) {
                $base
                [IO.Path]::Combine($base, "cache")
                [IO.Path]::Combine($base, "envs")
                [IO.Path]::Combine($base, "cli-envs")
            }
        }
        "userPathEntry" { Join-Path $pixiHome "bin" }
        "msys2Install" { Get-WGSExtractMsys2Root }
        "msys2Package" { Get-WGSExtractMsys2Root }
    }
    foreach ($candidate in $allowed) {
        if ([IO.Path]::IsPathRooted($candidate) -and
            $Path.Equals([IO.Path]::GetFullPath($candidate).TrimEnd([IO.Path]::DirectorySeparatorChar), [StringComparison]::Ordinal)) {
            return $true
        }
    }
    if ($env:OS -eq "Windows_NT" -and $ItemType -in "directory", "directoryIfEmpty") {
        $userFolder = Get-WGSExtractUserFolder
        if ((Get-WGSExtractMsys2Root).StartsWith("$userFolder\", [StringComparison]::OrdinalIgnoreCase)) {
            if ($ItemType -eq "directory") { return $Path.Equals($userFolder, [StringComparison]::Ordinal) }
            return $Path.Equals((Split-Path -Parent $userFolder), [StringComparison]::Ordinal)
        }
    }
    return $false
}

# Pre-marker manifests recorded the dedicated Pixi base, not a private Pixi
# home. Never extend this exception to a shared home or an overridden path.
function Test-LegacySetupItem {
    param([string]$Path, [string]$ItemType)

    if (Test-Path -LiteralPath ([IO.Path]::Combine($Path, ".wgsextract-owner"))) { return $false }
    if ($env:PIXI_HOME) {
        $sep = [IO.Path]::DirectorySeparatorChar
        $homePath = [IO.Path]::GetFullPath($env:PIXI_HOME).TrimEnd($sep)
        if ($Path -ieq $homePath -or $homePath.StartsWith("$Path$sep", [StringComparison]::OrdinalIgnoreCase) -or
            $Path.StartsWith("$homePath$sep", [StringComparison]::OrdinalIgnoreCase)) { return $false }
    }
    if ($ItemType -eq "directory" -and $env:LOCALAPPDATA -and -not $env:WGSEXTRACT_PIXI_BASE_DIR) {
        $base = [IO.Path]::GetFullPath([IO.Path]::Combine($env:LOCALAPPDATA, "WGSExtractPixi"))
        foreach ($candidate in $base, [IO.Path]::Combine($base, "cache"), [IO.Path]::Combine($base, "envs")) {
            if ($Path.Equals($candidate, [StringComparison]::Ordinal)) { return $true }
        }
    }
    if ($env:WGSEXTRACT_MSYS2_ROOT) { return $false }
    if ($ItemType -eq "msys2Install") {
        return $Path.Equals((Get-WGSExtractMsys2Root), [StringComparison]::Ordinal)
    }
    if ($ItemType -eq "msys2StartMenu") {
        return $Path.Equals((Get-WGSExtractMsys2StartMenu), [StringComparison]::Ordinal)
    }
    if ($env:OS -eq "Windows_NT" -and $ItemType -in "directory", "directoryIfEmpty") {
        # The SID fallback has two wrapper directories. Only remove them empty.
        $userFolder = Get-WGSExtractUserFolder
        if ((Get-WGSExtractMsys2Root).StartsWith("$userFolder\", [StringComparison]::Ordinal)) {
            if ($ItemType -eq "directoryIfEmpty") {
                return $Path.Equals((Split-Path -Parent $userFolder), [StringComparison]::Ordinal)
            }
            return $Path.Equals($userFolder, [StringComparison]::Ordinal) -and
                -not (Get-ChildItem -LiteralPath $Path -Force | Select-Object -First 1)
        }
    }
    return $false
}

function Resolve-InstallPath {
    param([string]$Path, [string]$InstallRoot, [string]$ItemType, [string]$InstallId, [switch]$Legacy)

    try {
        if (-not (Test-LocalSetupPath $Path)) {
            throw "Expected an absolute path on a local drive."
        }
        $separator = [IO.Path]::DirectorySeparatorChar
        $absolute = [IO.Path]::GetFullPath($Path)
        $full = $absolute.TrimEnd($separator)
        if ($InstallRoot) {
            foreach ($protected in @([IO.Path]::GetPathRoot($absolute), $env:USERPROFILE, $HOME, $env:LOCALAPPDATA,
                    $env:APPDATA, $env:SystemRoot, $env:ProgramFiles, ${env:ProgramFiles(x86)}, $InstallRoot)) {
                if (-not $protected) { continue }
                $blocked = [IO.Path]::GetFullPath($protected).TrimEnd($separator)
                if ($blocked -ieq $full -or $blocked.StartsWith("$full$separator", [StringComparison]::OrdinalIgnoreCase)) {
                    throw "Protected folder."
                }
            }
            $inside = $ItemType -in "directory", "directoryIfEmpty" -and
                $full.StartsWith("$InstallRoot$separator", [StringComparison]::Ordinal)
            if (-not $inside -and -not (Test-SetupItemPath -Path $full -ItemType $ItemType)) {
                throw "Outside the install folder and not a Setup location for $ItemType."
            }
        }
        # Resolve from the top down. Resolve-Path alone does not detect junctions
        # in parent folders. Do not even probe a child through a reparse point.
        $current = [IO.Path]::GetPathRoot($full)
        foreach ($part in $full.Substring($current.Length).Split($separator)) {
            $current = [IO.Path]::Combine($current, $part)
            if ([IO.File]::GetAttributes($current) -band [IO.FileAttributes]::ReparsePoint) {
                throw "Reparse point: $current"
            }
        }
    } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
        # PATH is processed before the Pixi home. A retry can find both gone.
        if ($ItemType -ne "userPathEntry" -or -not [IO.Directory]::Exists([IO.Path]::GetDirectoryName($full))) { return $null }
    } catch {
        # The checks above throw text. Anything else means the path could not be inspected.
        if ($_.Exception.GetType() -eq [Management.Automation.RuntimeException]) {
            Write-Incomplete "Skipping removal. Kept ${Path}: $_"
        } else {
            Write-Failed "Could not inspect ${Path}: $_"
        }
        return $null
    }
    if ($InstallRoot -and -not $inside) {
        # An unowned Pixi home may contain an identifiable WGS Extract
        # environment. It is never permission to remove the home or its PATH.
        if ($ItemType -eq "directory" -and (Get-RecordedFolderKind $full) -eq "pixiHome") { return $full }
        $owner = if ($ItemType -eq "userPathEntry") { [IO.Path]::GetDirectoryName($full) } else { $full }
        if (-not (Test-SetupDirectoryOwner $owner $InstallId) -and
            -not ($Legacy -and (Test-LegacySetupItem $full $ItemType))) {
            Write-Incomplete "Kept ${full}: no matching WGS Extract ownership marker. Check this folder before removing it manually."
            return $null
        }
    }
    return $full
}

# Windows PowerShell's recursive removal can enter a junction. Inspect each
# child instead. This path-based check cannot prevent another process from
# replacing a directory between the attribute check and enumeration.
function Remove-InstallTree {
    param([IO.DirectoryInfo]$Directory, [string]$Kind, [string]$InstallRoot,
        [string]$InstallId, $InstalledFiles, $Snapshot, [switch]$KeepManifest, [switch]$KeepDirectory,
        [switch]$PythonPackage)

    $empty = $true
    $marker = $null
    $inventoryFile = $null
    $condaMeta = $null
    $pixiRecord = $null
    $environment = $Kind -eq "condaEnv"
    $metadata = $Kind -eq "condaMeta"
    if ($Kind -in "condaEnv", "condaPackage", "appSource") { $PythonPackage = $true }
    if ($Kind -in "appPixi", "cliState", "cliTmp") { $PythonPackage = $false }
    if ([IO.File]::Exists([IO.Path]::Combine($Directory.FullName, ".wgsextract-owner")) -and
        -not (Test-SetupDirectoryOwner $Directory.FullName $InstallId)) {
        Write-Incomplete "Kept $($Directory.FullName): the ownership marker does not match."
        return $false
    }
    switch ($Kind) {
        { $_ -in "cache", "envs" } {
            if ($InstallId -and (Test-SetupDirectoryOwner $Directory.FullName $InstallId)) {
                $Snapshot = Get-SetupFileInventory $Directory.FullName $InstallId
            }
        }
        "appSource" { $InstalledFiles = Get-AppSourceFiles $Directory.FullName }
        "condaPackage" { $InstalledFiles = Get-CondaPackageFiles $Directory.FullName; $Kind = "indexed" }
        "condaEnv" { $InstalledFiles = Get-CondaEnvironmentFiles $Directory.FullName; $Kind = "indexed" }
        "condaMeta" { $Kind = "indexed" }
    }
    foreach ($child in $Directory.EnumerateFileSystemInfos()) {
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Write-Incomplete "Skipping reparse point. Kept $($child.FullName)"
            $empty = $false
            continue
        } elseif ($KeepManifest -and $child.Name -in "install-manifest.json", ".wgsextract-install-id") {
            continue
        } elseif ($environment -and $child -is [IO.DirectoryInfo] -and $child.Name -eq "conda-meta") {
            # Retrying a locked package needs both its file lists and the Pixi
            # record that ties this environment to the app's manifest.
            $condaMeta = $child
            continue
        } elseif ($metadata -and $child -is [IO.FileInfo] -and $child.Name -eq "pixi") {
            $pixiRecord = $child
            continue
        } elseif ($child -is [IO.FileInfo] -and $child.Name -ieq ".wgsextract-owner") {
            # Keep the proof of ownership if any sibling has to stay.
            $marker = $child
            continue
        }
        $childKind = if ($PythonPackage -and $child -is [IO.DirectoryInfo] -and $child.Name -eq "__pycache__") {
            "bytecode"
        } elseif ($PythonPackage -and $child -is [IO.FileInfo] -and $child.Extension -eq ".pyc") {
            "file"
        } elseif ($Kind -eq "indexed") {
            if ($InstalledFiles.Contains($child.FullName)) { "indexed" }
        } else { Get-SetupChildKind $child $Kind $InstallRoot }
        if (-not $childKind -and $Kind -in "appSource", "appPixi" -and $InstalledFiles.Contains($child.FullName)) {
            $childKind = "indexed"
        }
        # Setup's initial inventory supplements the live package records.
        # It must not replace recognition of new caches or foreign environments.
        if (-not $childKind -and $null -ne $Snapshot -and $Snapshot.Contains($child.FullName) -and
            -not ($Kind -in "envs", "projectEnvs" -and $child -is [IO.DirectoryInfo])) {
            $childKind = "snapshot"
        }
        if (-not $childKind) {
            Write-Incomplete "Kept $($child.FullName): not identified as Setup content."
            $empty = $false
        } elseif ($child -is [IO.DirectoryInfo]) {
            if (-not (Remove-InstallTree $child $childKind $InstallRoot $InstallId $InstalledFiles $Snapshot -PythonPackage:$PythonPackage)) { $empty = $false }
        } elseif ($child.Name -eq ".wgsextract-installed-files") {
            $inventoryFile = $child
        } else {
            if ($child.IsReadOnly) { $child.IsReadOnly = $false }
            $child.Delete()
        }
    }
    if ($empty -and $condaMeta) {
        $empty = Remove-InstallTree $condaMeta "condaMeta" $InstallRoot $InstallId $InstalledFiles $Snapshot
    }
    if ($empty -and -not $KeepManifest -and -not $KeepDirectory) {
        $Directory.Attributes = "Normal"
        if ($pixiRecord) {
            if ($pixiRecord.IsReadOnly) { $pixiRecord.IsReadOnly = $false }
            $pixiRecord.Delete()
        }
        if ($inventoryFile) { $inventoryFile.Delete() }
        if ($marker) { $marker.Delete() }
        $Directory.Delete()
    }
    return $empty
}

function Remove-TreeWithRetry {
    param([Parameter(Mandatory = $true)][string]$LiteralPath,
        [Parameter(Mandatory = $true)][string]$Kind, [string]$InstallRoot,
        [switch]$KeepManifest, [string]$InstallId, [switch]$KeepDirectory, $InstalledFiles)

    for ($attempt = 1; $attempt -le 8; $attempt += 1) {
        $resolved = Resolve-InstallPath -Path $LiteralPath
        if (-not $resolved) { return $false }
        if ($InstallId -and -not (Test-SetupDirectoryOwner $resolved $InstallId)) {
            Write-Incomplete "Kept ${resolved}: no matching WGS Extract ownership marker."
            return $false
        }
        try {
            return Remove-InstallTree ([IO.DirectoryInfo]::new($resolved)) $Kind $InstallRoot $InstallId $InstalledFiles `
                -KeepManifest:$KeepManifest -KeepDirectory:$KeepDirectory
        } catch {
            if ($InstallRoot) { Stop-RuntimeProcesses -RuntimePath $InstallRoot }
            if ($attempt -eq 8) {
                throw
            }
            Start-Sleep -Milliseconds (500 * $attempt)
        }
    }
}

function Remove-UserPathEntry {
    param([Parameter(Mandatory = $true)][string]$Entry)

    # The raw value and its type: Windows' default user Path is REG_EXPAND_SZ with
    # %USERPROFILE% in it, which [Environment]::SetEnvironmentVariable would turn
    # into an expanded REG_SZ.
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
    if (-not $key) {
        return $false
    }
    try {
        $userPath = $key.GetValue("Path", $null, "DoNotExpandEnvironmentNames")
        if (-not $userPath) {
            return $false
        }
        $kind = $key.GetValueKind("Path")
        $normalizedEntry = $Entry.TrimEnd("\")
        $entries = $userPath -split ";"
        $filtered = @($entries | Where-Object {
            -not $_ -or ([Environment]::ExpandEnvironmentVariables($_).TrimEnd("\") -ine $normalizedEntry)
        })
        if ($filtered.Count -eq $entries.Count) {
            return $false
        }
        $key.SetValue("Path", ($filtered -join ";"), $kind)
    } finally {
        $key.Close()
    }
    # Tell running programs (Explorer) that the environment changed, as
    # SetEnvironmentVariable does (clearing an unset variable still broadcasts).
    [Environment]::SetEnvironmentVariable("WGSEXTRACT_UNINSTALL_NOTIFY", $null, "User")
    return $true
}

function Test-MsysRootSafeToRemove {
    param([Parameter(Mandatory = $true)][string]$Root)

    if (-not $Root) { return $false }
    try {
        $normalized = [System.IO.Path]::GetFullPath($Root).TrimEnd("\")
    } catch {
        return $false
    }
    $driveRoot = [System.IO.Path]::GetPathRoot($normalized).TrimEnd("\")
    $blocked = @($driveRoot, $env:SystemRoot, $env:USERPROFILE, $env:ProgramFiles, ${env:ProgramFiles(x86)})
    foreach ($entry in $blocked) {
        if (-not $entry) { continue }
        try {
            $blockedNormalized = [System.IO.Path]::GetFullPath($entry).TrimEnd("\")
        } catch {
            continue
        }
        if ($normalized -ieq $blockedNormalized) { return $false }
    }
    # Refuse to remove anything that is not a recognizable MSYS2 root.
    $pacman = Join-Path $normalized "usr\bin\pacman.exe"
    $bash = Join-Path $normalized "usr\bin\bash.exe"
    return (Resolve-InstallPath -Path $pacman) -and (Resolve-InstallPath -Path $bash) -and
        (Test-Path -LiteralPath $pacman -PathType Leaf) -and (Test-Path -LiteralPath $bash -PathType Leaf)
}

function Invoke-Msys2Uninstall {
    param([Parameter(Mandatory = $true)][string]$Root, [string]$InstallId, [switch]$Legacy)

    if (-not (Test-Path -LiteralPath $Root -PathType Container)) {
        Write-Output "MSYS2 root not present, nothing to remove: $Root"
        return
    }
    if (-not (Test-MsysRootSafeToRemove -Root $Root)) {
        Write-Incomplete "Kept ${Root}: could not identify an MSYS2 installation."
        return
    }

    try {
        $files = Get-MsysInstallFiles $Root
        if (Remove-TreeWithRetry -LiteralPath $Root -Kind indexed -InstallId $InstallId -InstalledFiles $files) {
            Write-Output "Removed MSYS2 directory: $Root"
        }
    } catch {
        Write-RemovalError "Could not fully remove MSYS2 root $Root" $_
    }
    $startMenu = Resolve-InstallPath -Path (Get-WGSExtractMsys2StartMenu)
    if ($startMenu -and (Test-Path -LiteralPath $startMenu -PathType Container)) {
        if (-not (Test-SetupDirectoryOwner $startMenu $InstallId) -and
            -not ($Legacy -and (Test-LegacySetupItem $startMenu "msys2StartMenu"))) {
            Write-Incomplete "Kept ${startMenu}: no matching WGS Extract ownership marker."
            return
        }
        try {
            if (Remove-TreeWithRetry -LiteralPath $startMenu -Kind startMenu -InstallId $InstallId) {
                Write-Output "Removed MSYS2 Start Menu folder"
            }
        } catch {
            Write-RemovalError "Could not remove $startMenu" $_
        }
    }
}

# Without the manifest nothing says what to remove, so leave everything in place.
function Stop-UnreadableManifest([string]$Path, [string]$Reason) {
    [Console]::Error.WriteLine("Uninstall stopped: could not read the install manifest at ${Path}: $Reason")
    exit 1
}

function Invoke-ManifestItems {
    param([Parameter(Mandatory = $true)][string]$ManifestPath)

    $requested = $ManifestPath
    $earlier = $script:incomplete
    $script:incomplete = $false
    $ManifestPath = Resolve-InstallPath -Path $requested
    if (-not $ManifestPath) {
        # A missing manifest means Setup never ran. A refused one still needs cleanup.
        if ($script:incomplete) { Stop-UnreadableManifest $requested "its path was refused" }
        $script:incomplete = $earlier
        return
    }
    $script:incomplete = $earlier
    # Setup writes install-manifest.json directly inside its install directory.
    $installRoot = [IO.Path]::GetDirectoryName($ManifestPath)
    try {
        $manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
        if ($null -eq $manifest -or -not $manifest.PSObject.Properties["items"] -or $null -eq $manifest.items) {
            throw "It has no list of installed items."
        }
    } catch {
        Stop-UnreadableManifest $ManifestPath $_
    }
    $installId = Read-SetupInstallId $installRoot
    $legacy = -not $manifest.PSObject.Properties["installId"] -and
        -not (Test-Path -LiteralPath (Join-Path $installRoot ".wgsextract-install-id"))
    if ($installId -cne $manifest.installId) { $installId = $null }
    # The app launches installed_cli.py with the runtime's activation file, but
    # Python loads its DLLs from the detached Pixi tree removed in this loop.
    try { Stop-RuntimeProcesses -RuntimePath $installRoot }
    catch { Write-Failed "Could not stop processes for ${installRoot}: $_"; return }
    foreach ($item in $manifest.items) {
        if ($item.type -notin "directory", "directoryIfEmpty", "userPathEntry", "msys2Install", "msys2Package") {
            Write-Failed "Unknown install-manifest item type '$($item.type)'; skipping."
            continue
        }
        $rawPath = switch ($item.type) {
            "msys2Package" { $item.msys2Root }
            "msys2Install" { $item.root }
            default { $item.path }
        }
        $path = Resolve-InstallPath -Path $rawPath -InstallRoot $installRoot -ItemType $item.type -InstallId $installId -Legacy:$legacy
        if (-not $path) { continue }
        # The runtime pass below decides which of its contents are known.
        if ($path.StartsWith($installRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::Ordinal)) { continue }
        switch ($item.type) {
            "directory" {
                try {
                    $kind = Get-RecordedFolderKind $path
                    if ($kind -eq "pixiHome" -and -not (Test-PrivatePixiHome $path $installId $item)) {
                        $envs = Resolve-InstallPath -Path (Join-Path $path "envs")
                        if ($envs) {
                            $null = Remove-TreeWithRetry -LiteralPath $envs -Kind envs -InstallRoot $installRoot -KeepDirectory
                        }
                        Write-Incomplete "Kept ${path}: shared Pixi home."
                        continue
                    }
                    if (Remove-TreeWithRetry -LiteralPath $path -Kind $kind -InstallRoot $installRoot -InstallId $installId) {
                        Write-Output "Removed directory: $path"
                    }
                } catch {
                    Write-RemovalError "Could not remove $path" $_
                }
            }
            "directoryIfEmpty" {
                try {
                    if (Remove-TreeWithRetry -LiteralPath $path -Kind emptyOnly -InstallId $installId) {
                        Write-Output "Removed empty directory: $path"
                    }
                } catch {
                    Write-RemovalError "Could not remove $path" $_
                }
            }
            "userPathEntry" {
                try {
                    if (-not (Test-PrivatePixiHome ([IO.Path]::GetDirectoryName($path)) $installId $item)) {
                        Write-Incomplete "Kept PATH entry for shared Pixi: $path"
                    } elseif (Remove-UserPathEntry -Entry $path) {
                        Write-Output "Removed user PATH entry: $path"
                    }
                } catch {
                    Write-RemovalError "Kept PATH entry $path" $_
                }
            }
            "msys2Package" {
                Write-Incomplete "Kept MSYS2 package $($item.name) in ${path}: shared package dependencies."
            }
            "msys2Install" {
                Invoke-Msys2Uninstall -Root $path -InstallId $installId -Legacy:$legacy
            }
        }
    }
}

foreach ($runtime in $runtimes) {
    Invoke-ManifestItems -ManifestPath (Join-Path $runtime "install-manifest.json")
}

# Keep the retry records until both current and legacy cleanup have succeeded.
foreach ($runtime in $runtimes) {
    if (Resolve-InstallPath -Path $runtime) {
        try {
            Stop-RuntimeProcesses -RuntimePath $runtime
            $null = Remove-TreeWithRetry -LiteralPath $runtime -Kind runtime -InstallRoot $runtime -KeepManifest
        } catch {
            Write-RemovalError "Kept $runtime" $_
        }
    }
}
foreach ($runtime in $runtimes) {
    if ($script:incomplete) { break }
    try {
        if ((Resolve-InstallPath -Path $runtime) -and (Remove-TreeWithRetry -LiteralPath $runtime -Kind runtime -InstallRoot $runtime)) {
            Write-Output "Removed WGS Extract runtime: $runtime"
        }
    } catch {
        Write-RemovalError "Kept $runtime" $_
        break
    }
    $parent = Split-Path -Parent $runtime
    if ((Resolve-InstallPath -Path $parent) -and -not (Get-ChildItem -LiteralPath $parent -Force | Select-Object -First 1)) {
        Remove-Item -LiteralPath $parent -Force -ErrorAction SilentlyContinue
    }
}
if ($script:incomplete) {
    [Console]::Error.WriteLine("Some of what setup installed could not be removed (see the warnings above).")
    if ($script:failed) { exit 1 }
    # The app reads 10 as "finished, but kept files" (uninstallPartialExitCode).
    exit 10
}
