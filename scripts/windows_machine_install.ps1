# The machine-wide (all users) part of install_windows.bat --scope machine.
#
# Prepare: checks the installer runs as an administrator, makes the shared data
#   folder (%ProgramData%\WGSExtract) safe, and copies the CLI's source into
#   its program folder (%ProgramFiles%\WGSExtract\CLI).
# Finalize: writes the install record the CLI reads (install.toml), the
#   machine's default config.toml, the wgsextract launcher, and puts the
#   launcher's folder on the machine PATH; optionally enables long paths.
#
# Programs (the program folder, Pixi, its environments and cache, jartools)
# are writable by administrators only: a folder of programs that other users
# could change, and that administrators also run, would let any user take over
# the computer. Only the shared reference library (reference\, genomes\),
# which holds data, is writable by every user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Prepare', 'Finalize')]
    [string]$Action,
    [Parameter(Mandatory)][string]$InstallDir,
    [Parameter(Mandatory)][string]$DataRoot,
    [string]$Source,
    [string]$PixiExe,
    [switch]$EnableLongPaths
)

$ErrorActionPreference = 'Stop'

# Well-known SIDs, so this works in every Windows display language.
$SystemSid = 'S-1-5-18'
$AdministratorsSid = 'S-1-5-32-544'
$UsersSid = 'S-1-5-32-545'

function Assert-Administrator {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'A machine-wide install needs an administrator: run install_windows.bat --scope machine from PowerShell opened with "Run as administrator", or install for yourself only without --scope machine.'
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
    # Folders of a working copy or of an earlier install that are not the
    # program: never copied, and never deleted from the program folder.
    $excluded = @('.git', '.pixi', 'tmp', 'out', 'scratch', 'log', 'external', 'local_bin',
        'runtime', 'reference', 'reference_bootstrap', 'genomes', 'mygenomes', 'datasets',
        'state', 'node_modules', 'target', '.venv', '.tmp_home', 'bin')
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
        "`"$PixiExe`" run --no-install --frozen --manifest-path `"$(Join-Path $InstallDir 'pixi.toml')`" wgsextract %*",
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

function Enable-LongPaths {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
    if ((Get-ItemProperty -LiteralPath $key -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled -eq 1) { return }
    Set-ItemProperty -LiteralPath $key -Name LongPathsEnabled -Value 1 -Type DWord
    Write-Host 'Enabled Windows long paths (LongPathsEnabled = 1) for programs that support them.'
}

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
    }
} catch {
    [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
    exit 1
}
