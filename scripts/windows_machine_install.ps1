# The machine-wide (all users) part of install_windows.bat --scope machine.
#
# Prepare: checks the installer runs as an administrator, makes the shared data
#   folder (%ProgramData%\WGSExtract) safe, and copies the CLI's source into
#   its program folder (%ProgramFiles%\WGSExtract\CLI).
# Finalize: writes the install record the CLI reads (install.toml), the
#   machine's default config.toml, the wgsextract launcher, and puts the
#   launcher's folder on the machine PATH; optionally enables long paths.
# Uninstall: removes what Prepare and Finalize installed (uninstall_windows.bat
#   --scope machine): the program folder, WGS Extract's Pixi, its environments
#   and cache, jartools and the PATH entry. The shared reference library and
#   the machine's config.toml stay unless asked for, and the long paths setting
#   always stays: other programs may rely on it.
#
# Programs (the program folder, Pixi, its environments and cache, jartools)
# are writable by administrators only: a folder of programs that other users
# could change, and that administrators also run, would let any user take over
# the computer. Only the shared reference library (reference\, genomes\),
# which holds data, is writable by every user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Prepare', 'Finalize', 'Uninstall')]
    [string]$Action,
    [Parameter(Mandatory)][string]$InstallDir,
    [Parameter(Mandatory)][string]$DataRoot,
    [string]$Source,
    [string]$PixiExe,
    [switch]$EnableLongPaths,
    [switch]$RemoveConfig,
    [switch]$RemoveSharedData
)

$ErrorActionPreference = 'Stop'

# Well-known SIDs, so this works in every Windows display language.
$SystemSid = 'S-1-5-18'
$AdministratorsSid = 'S-1-5-32-544'
$UsersSid = 'S-1-5-32-545'

function Assert-Administrator {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'A machine-wide install needs an administrator: run install_windows.bat (or uninstall_windows.bat) --scope machine from PowerShell opened with "Run as administrator", or install for yourself only without --scope machine.'
    }
}

function Test-SamePath([string]$A, [string]$B) {
    $full = { param($p) [IO.Path]::GetFullPath($p).TrimEnd('\') }
    return [string]::Equals((& $full $A), (& $full $B), [StringComparison]::OrdinalIgnoreCase)
}

function Invoke-Icacls {
    & icacls.exe @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls $($args -join ' ') failed ($LASTEXITCODE)." }
}

# The shared data folder, which only administrators may change. Every user may
# create folders in %ProgramData%, so one could have made this one first and
# kept the right to change what an administrator later runs from it: a folder
# owned by anyone but the administrators or the system is refused, not adopted.
function Initialize-DataRoot([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($item) {
        if (-not $item.PSIsContainer) { throw "$Path is a file, not a folder." }
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "$Path is a link to another folder; remove it and run the installer again."
        }
        $owner = (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value
        if ($owner -notin @($SystemSid, $AdministratorsSid)) {
            throw "$Path already exists and belongs to another account ($owner). Check what it holds, remove it, and run the installer again."
        }
    } else {
        New-Item -ItemType Directory -Path $Path | Out-Null
        Invoke-Icacls $Path /setowner "*$AdministratorsSid" /C /Q
    }
    # Folders made in it from now on inherit these rights.
    Invoke-Icacls $Path /inheritance:r /grant:r "*${SystemSid}:(OI)(CI)F" "*${AdministratorsSid}:(OI)(CI)F" "*${UsersSid}:(OI)(CI)RX" /C /Q
}

# Shared data every user may add to and change.
function Initialize-SharedDataFolder([string]$Path) {
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    Invoke-Icacls $Path /grant "*${UsersSid}:(OI)(CI)M" /C /Q
}

function ConvertTo-TomlString([string]$Value) {
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"') + '"'
}

function Write-Utf8File([string]$LiteralPath, [string]$Value) {
    [IO.File]::WriteAllText($LiteralPath, $Value, (New-Object Text.UTF8Encoding($false)))
}

function Copy-Source {
    if (-not $Source -or -not (Test-Path -LiteralPath (Join-Path $Source 'pixi.toml') -PathType Leaf)) {
        throw 'A machine-wide install starts from an unpacked WGS Extract CLI folder (a release ZIP or a clone): run install_windows.bat --scope machine from that folder.'
    }
    if (Test-SamePath $Source $InstallDir) { return }
    Write-Host "Copying the WGS Extract CLI to $InstallDir..."
    # Build and version-control folders, wherever they are.
    $excluded = @('.git', 'node_modules', 'target', '.venv')
    # Top-level folders of a working copy or of an earlier install that are not
    # the program: never copied, and never deleted from the program folder.
    # By full path: the source has its own folders named reference and mygenomes.
    foreach ($name in @('.pixi', 'tmp', 'out', 'scratch', 'log', 'external', 'local_bin',
            'runtime', 'reference', 'reference_bootstrap', 'genomes', 'mygenomes', 'datasets',
            'state', '.tmp_home', 'bin')) {
        $excluded += (Join-Path $Source $name), (Join-Path $InstallDir $name)
    }
    & robocopy.exe $Source $InstallDir /MIR /NFL /NDL /NJH /NJS /NP /R:2 /W:1 /XJ /XD @excluded /XF install.toml | Out-Null
    # robocopy: 0-7 mean success, 8 and up a failure.
    if ($LASTEXITCODE -ge 8) { throw "Copying the CLI to $InstallDir failed (robocopy $LASTEXITCODE)." }
}

function Add-MachinePath([string]$Directory) {
    $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('SYSTEM\CurrentControlSet\Control\Session Manager\Environment', $true)
    try {
        $current = [string]$key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $entries = @($current -split ';' | ForEach-Object { [Environment]::ExpandEnvironmentVariables($_).Trim().TrimEnd('\') })
        if ($entries -contains $Directory.TrimEnd('\')) { return $false }
        $value = if ($current) { "$($current.TrimEnd(';'));$Directory" } else { $Directory }
        $key.SetValue('Path', $value, [Microsoft.Win32.RegistryValueKind]::ExpandString)
    } finally {
        $key.Dispose()
    }
    # Tell running programs (Explorer, new terminals) that PATH changed.
    [Environment]::SetEnvironmentVariable('WGSE_PATH_REFRESH', $null, 'Machine')
    return $true
}

function Write-Launcher {
    if (-not $PixiExe -or -not (Test-Path -LiteralPath $PixiExe -PathType Leaf)) { throw "Pixi was not found at $PixiExe." }
    $bin = Join-Path $InstallDir 'bin'
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    # As the standalone macOS/Linux launcher does: run the installed
    # environment as it is. Users can't change it, so Pixi must never try to.
    $launcher = @(
        '@echo off',
        'setlocal DisableDelayedExpansion',
        "set `"PIXI_CACHE_DIR=$(Join-Path $DataRoot 'pixi\cache')`"",
        "`"$PixiExe`" run --no-install --frozen --environment default --manifest-path `"$(Join-Path $InstallDir 'pixi.toml')`" wgsextract %*",
        ''
    ) -join "`r`n"
    Write-Utf8File (Join-Path $bin 'wgsextract.cmd') $launcher
    return $bin
}

function Write-MachineConfig {
    $config = Join-Path $DataRoot 'config.toml'
    # An administrator's later edits are kept.
    if (Test-Path -LiteralPath $config -PathType Leaf) { return }
    $text = @(
        '# Defaults for every user of this computer. A user''s own config.toml',
        '# (in their wgs-extract folder) overrides any of them.',
        "reference_library = $(ConvertTo-TomlString (Join-Path $DataRoot 'reference'))",
        "reference_genome_library = $(ConvertTo-TomlString (Join-Path $DataRoot 'genomes'))",
        "jar_directory = $(ConvertTo-TomlString (Join-Path $DataRoot 'jartools'))",
        ''
    ) -join "`n"
    Write-Utf8File $config $text
}

function Write-InstallRecord {
    $version = ''
    $pyproject = Join-Path $InstallDir 'pyproject.toml'
    $match = [regex]::Match((Get-Content -LiteralPath $pyproject -Raw), '(?m)^version\s*=\s*"([^"]+)"')
    if ($match.Success) { $version = $match.Groups[1].Value }
    $text = @(
        '# Written by install_windows.bat --scope machine. The CLI reads it to find',
        '# its shared data; uninstall_windows.bat reads it to remove the install.',
        'scope = "machine"',
        "data_root = $(ConvertTo-TomlString $DataRoot)",
        "version = $(ConvertTo-TomlString $version)",
        "pixi = $(ConvertTo-TomlString $PixiExe)",
        ''
    ) -join "`n"
    Write-Utf8File (Join-Path $InstallDir 'install.toml') $text
}

function Read-InstallRecord {
    $record = Join-Path $InstallDir 'install.toml'
    if (-not (Test-Path -LiteralPath $record -PathType Leaf)) {
        throw "No machine-wide install was found in $InstallDir (it has no install.toml)."
    }
    $text = Get-Content -LiteralPath $record -Raw
    if ($text -notmatch '(?m)^scope\s*=\s*"machine"\s*$') { throw "$record does not record a machine-wide install." }
    $values = @{}
    foreach ($key in 'data_root', 'pixi') {
        $match = [regex]::Match($text, '(?m)^' + $key + '\s*=\s*"((?:[^"\\]|\\.)*)"')
        if ($match.Success) { $values[$key] = $match.Groups[1].Value -replace '\\(["\\])', '$1' }
    }
    return $values
}

# Removal goes through windows_install_layout.ps1, which refuses protected
# folders (a drive, Windows, Program Files, ProgramData, a user's profile) and
# never follows a junction or symbolic link out of the folder it removes.
function Remove-Tree([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    & (Join-Path $PSScriptRoot 'windows_install_layout.ps1') -Action RemoveTree -Root $env:SystemRoot -Path $Path
}

function Remove-EmptyFolder([string]$Path) {
    if ((Test-Path -LiteralPath $Path -PathType Container) -and -not (Get-ChildItem -LiteralPath $Path -Force | Select-Object -First 1)) {
        Remove-Item -LiteralPath $Path -Force
        Write-Host "Removing: $Path"
    }
}

function Remove-MachinePath([string]$Directory) {
    $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('SYSTEM\CurrentControlSet\Control\Session Manager\Environment', $true)
    try {
        $current = [string]$key.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $kept = @($current -split ';' | Where-Object {
            $_ -and [Environment]::ExpandEnvironmentVariables($_).Trim().TrimEnd('\') -ine $Directory.TrimEnd('\')
        })
        $value = $kept -join ';'
        if ($value -eq $current.TrimEnd(';')) { return }
        $key.SetValue('Path', $value, [Microsoft.Win32.RegistryValueKind]::ExpandString)
        Write-Host "Removed $Directory from the PATH of every user."
    } finally {
        $key.Dispose()
    }
    [Environment]::SetEnvironmentVariable('WGSE_PATH_REFRESH', $null, 'Machine')
}

# Programs started from the install (a wgsextract run, its tools) hold their
# files open, so they are stopped first.
function Stop-InstalledProcesses([string[]]$Roots) {
    $prefixes = @($Roots | Where-Object { $_ } | ForEach-Object { [IO.Path]::GetFullPath($_).TrimEnd('\') + '\' })
    Get-Process | Where-Object {
        $path = $_.Path
        $path -and ($prefixes | Where-Object { $path.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) })
    } | ForEach-Object {
        Write-Host "Stopping $($_.Path)"
        Stop-Process -Id $_.Id -Force
        $_.WaitForExit(10000) | Out-Null
    }
}

function Uninstall-Machine {
    $record = Read-InstallRecord
    $data = if ($record['data_root']) { $record['data_root'] } else { $DataRoot }
    # The installer always names it WGSExtract; anything else is not one of its folders to clear.
    if (-not [IO.Path]::IsPathRooted($data) -or (Split-Path -Leaf $data) -ine 'WGSExtract') {
        throw "Refusing to clear $data, the data folder named in $InstallDir\install.toml: it is not a WGSExtract folder."
    }
    $pixiDir = $null
    if ($record['pixi']) {
        # ...\WGSExtract\pixi\bin\pixi.exe: WGS Extract's own Pixi, beside the program folder.
        $candidate = Split-Path -Parent (Split-Path -Parent $record['pixi'])
        if ((Split-Path -Leaf $candidate) -ieq 'pixi' -and (Test-SamePath (Split-Path -Parent $candidate) (Split-Path -Parent $InstallDir))) {
            $pixiDir = $candidate
        }
    }
    Stop-InstalledProcesses @($InstallDir, (Join-Path $data 'pixi'), $pixiDir)
    Remove-MachinePath (Join-Path $InstallDir 'bin')
    Remove-Tree (Join-Path $data 'pixi')
    Remove-Tree (Join-Path $data 'jartools')
    if ($pixiDir) { Remove-Tree $pixiDir }
    $config = Join-Path $data 'config.toml'
    if ($RemoveConfig -and (Test-Path -LiteralPath $config -PathType Leaf)) {
        Remove-Item -LiteralPath $config -Force
        Write-Host "Removing: $config"
    }
    foreach ($folder in 'reference', 'genomes') {
        $shared = Join-Path $data $folder
        if ($RemoveSharedData) { Remove-Tree $shared } else { Remove-EmptyFolder $shared }
    }
    foreach ($kept in @(Get-ChildItem -LiteralPath $data -Force -ErrorAction SilentlyContinue)) {
        Write-Host "Keeping: $($kept.FullName)"
    }
    Remove-EmptyFolder $data
    Remove-Tree $InstallDir
    # The vendor folder may also hold the desktop app installed for every user.
    Remove-EmptyFolder (Split-Path -Parent $InstallDir)
}

function Enable-LongPaths {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
    if ((Get-ItemProperty -LiteralPath $key -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled -eq 1) { return }
    Set-ItemProperty -LiteralPath $key -Name LongPathsEnabled -Value 1 -Type DWord
    Write-Host 'Enabled Windows long paths (LongPathsEnabled = 1) for programs that support them.'
}

# Dot-sourced (by its tests), it only defines its functions.
if ($MyInvocation.InvocationName -eq '.') { return }

try {
    Assert-Administrator
    switch ($Action) {
        'Prepare' {
            Initialize-DataRoot $DataRoot
            foreach ($folder in 'pixi', 'pixi\cache', 'pixi\envs', 'jartools') {
                New-Item -ItemType Directory -Force -Path (Join-Path $DataRoot $folder) | Out-Null
            }
            foreach ($folder in 'reference', 'genomes') {
                Initialize-SharedDataFolder (Join-Path $DataRoot $folder)
            }
            # In %ProgramFiles%, which already lets only administrators change it.
            New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
            Copy-Source
        }
        'Finalize' {
            Write-MachineConfig
            Write-InstallRecord
            $bin = Write-Launcher
            if (Add-MachinePath $bin) {
                Write-Host "Added $bin to the PATH of every user; open a new terminal to use wgsextract."
            }
            if ($EnableLongPaths) { Enable-LongPaths }
        }
        'Uninstall' {
            Uninstall-Machine
        }
    }
} catch {
    [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
    exit 1
}
