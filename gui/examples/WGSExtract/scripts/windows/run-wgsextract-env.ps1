$ErrorActionPreference = "Stop"

if ($args.Count -lt 1) {
    Write-Error "Usage: run-wgsextract-env.ps1 COMMAND [ARG...]"
    exit 64
}

$scriptDir = Split-Path -Parent $PSCommandPath
$scriptsRoot = Split-Path -Parent $scriptDir
$bundleRoot = Split-Path -Parent $scriptsRoot
# Setup installs the runtime in the app's data folder; run outside the app, the workspace's own runtime
# folder (where apps up to 0.8.6 installed it).
$runtimeRoot = if ($env:WGSEXTRACT_GUI_APP_DATA) { $env:WGSEXTRACT_GUI_APP_DATA } else { $bundleRoot }
$appDir = if ($env:WGSEXTRACT_APP_DIR) { $env:WGSEXTRACT_APP_DIR } else { Join-Path $runtimeRoot "runtime\wgsextract-cli\app" }
$installDir = Split-Path -Parent $appDir
$journal = Join-Path $installDir ".setup-transaction.json"
. (Join-Path $scriptDir "setup-transaction.ps1")
if (Test-Path -LiteralPath $journal) {
    # Windows cancels Setup by killing PowerShell, so its finally block may not run.
    $lock = Open-AppSetupLock $installDir -TimeoutSeconds 60
    try { Complete-AppSetupTransaction $journal $appDir }
    finally { $lock.Dispose() }
}
# The CLI finds the MSYS2 tools setup installed through MSYS2_ROOT (its own
# default is C:\msys64, and the bundle's config.toml doesn't record one).
. (Join-Path $scriptDir "wgsextract-msys2.ps1")
$env:MSYS2_ROOT = Get-WGSExtractMsys2Root

function Get-PacmanBinDirectories {
    $directories = @()
    foreach ($configured in @($env:WGSEXTRACT_PACMAN_UCRT64_BIN, $env:UCRT64_BIN)) {
        if ($configured) {
            $directories += $configured
        }
    }
    if ($env:MSYS2_ROOT) {
        $directories += (Join-Path $env:MSYS2_ROOT "ucrt64\bin")
    }
    $directories += "C:\msys64\ucrt64\bin"
    if ($env:LOCALAPPDATA) {
        $directories += (Join-Path $env:LOCALAPPDATA "Programs\msys64\ucrt64\bin")
    }

    $result = @()
    foreach ($directory in $directories) {
        if (-not $directory) {
            continue
        }
        $result += $directory
        $parent = Split-Path -Parent $directory
        if ($parent -and (Split-Path -Leaf $parent).ToLowerInvariant() -eq "ucrt64") {
            $result += (Join-Path (Split-Path -Parent $parent) "usr\bin")
        }
    }
    return $result | Select-Object -Unique
}

function Resolve-NativeCommand {
    param([Parameter(Mandatory = $true)][string]$Name)

    if ([System.IO.Path]::IsPathRooted($Name)) {
        if (Test-Path -LiteralPath $Name -PathType Leaf) {
            return $Name
        }
        if (-not [System.IO.Path]::HasExtension($Name)) {
            $withExe = "$Name.exe"
            if (Test-Path -LiteralPath $withExe -PathType Leaf) {
                return $withExe
            }
        }
        return $null
    }

    $command = Get-Command $Name -ErrorAction SilentlyContinue
    if ($command -and $command.CommandType -in @("Application", "ExternalScript")) {
        if ($command.Path) {
            return $command.Path
        }
        if ($command.Source -and (Test-Path -LiteralPath $command.Source -PathType Leaf)) {
            return $command.Source
        }
    }

    $names = @($Name)
    if (-not [System.IO.Path]::HasExtension($Name)) {
        $names += "$Name.exe"
    }
    foreach ($directory in Get-PacmanBinDirectories) {
        foreach ($candidateName in $names) {
            $candidate = Join-Path $directory $candidateName
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                return $candidate
            }
        }
    }
    return $null
}

function Invoke-ForwardedCommand {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [object[]]$InputObjects = @()
    )

    if ($env:WGSEXTRACT_FORWARD_STDIN -eq "1") {
        $InputObjects | & $FilePath @Arguments
    } else {
        & $FilePath @Arguments
    }
    exit $LASTEXITCODE
}

# Setup keeps the Pixi environments outside the workspace, in the folder it
# records as detached-environments in .pixi\config.toml (under %LOCALAPPDATA%).
# The workspace can say setup is done while that folder is empty: setup ran in
# another Windows account, or in an app sandbox (an MSIX app such as a store
# app) whose AppData\Local writes Windows keeps apart, or the folder was removed.
# Returns $null when config.toml sets that folder in a way this can't read; data
# sources and actions must refuse instead of running the host's programs.
function Get-PixiEnvironmentsDirectory {
    param([Parameter(Mandatory = $true)][string]$AppDir)
    $config = Join-Path $AppDir ".pixi\config.toml"
    if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
        return (Join-Path $AppDir ".pixi\envs")
    }
    foreach ($line in Get-Content -LiteralPath $config -Encoding UTF8) {
        if ($line -notmatch '^\s*detached-environments\s*=') {
            continue
        }
        # A TOML literal string, as Pixi writes a Windows path: no escapes.
        if ($line -match "^\s*detached-environments\s*=\s*'([^']+)'\s*(#.*)?$") {
            return $Matches[1]
        }
        # A TOML basic string, whose escapes are JSON's.
        if ($line -match '^\s*detached-environments\s*=\s*("(?:[^"\\]|\\.)+")\s*(#.*)?$') {
            try { return ($Matches[1] | ConvertFrom-Json) } catch { return $null }
        }
        return $null
    }
    return (Join-Path $AppDir ".pixi\envs")
}

# Pixi writes conda-meta\pixi once an environment is completely installed.
function Get-PixiDefaultEnvironment {
    param([Parameter(Mandatory = $true)][string]$AppDir, [Parameter(Mandatory = $true)][string]$EnvsDir)
    $prefix = Join-Path $EnvsDir "default"
    if (Test-Path -LiteralPath (Join-Path $prefix "conda-meta\pixi") -PathType Leaf) {
        return $prefix
    }
    # Detached: <envs>\<project>-<hash>\envs\default, recording the manifest it was installed for.
    $manifest = [System.IO.Path]::GetFullPath((Join-Path $AppDir "pixi.toml"))
    foreach ($project in Get-ChildItem -LiteralPath $EnvsDir -Directory -Force -ErrorAction SilentlyContinue) {
        $prefix = Join-Path $project.FullName "envs\default"
        $record = Join-Path $prefix "conda-meta\pixi"
        if (-not (Test-Path -LiteralPath $record -PathType Leaf)) {
            continue
        }
        try {
            $installedFor = (Get-Content -LiteralPath $record -Raw -Encoding UTF8 | ConvertFrom-Json).manifest_path
            if ($installedFor -and (Test-PixiManifestPath $installedFor $manifest)) {
                return $prefix
            }
        } catch {
            # Another checkout's unreadable record says nothing about this one.
        }
    }
    return $null
}

if (-not (Test-Path -LiteralPath $appDir -PathType Container)) {
    [Console]::Error.WriteLine("WGS Extract bundle runtime is not installed at $appDir. Run setup before running commands.")
    exit 127
}
$appDir = (Get-Item -LiteralPath $appDir).FullName

$commandName = [string]$args[0]
# Python is always the runtime's: a fresh Windows has none (its `python` is a
# Microsoft Store alias), and the bundle's scripts need the runtime's anyway.
if ($commandName -notin @("wgsextract", "python")) {
    $nativeCommand = Resolve-NativeCommand -Name $commandName
    if ($nativeCommand) {
        if ($env:WGSEXTRACT_FORWARD_STDIN -eq "1") {
            Invoke-ForwardedCommand -FilePath $nativeCommand -Arguments @($args | Select-Object -Skip 1) -InputObjects @($input)
        } else {
            Invoke-ForwardedCommand -FilePath $nativeCommand -Arguments @($args | Select-Object -Skip 1)
        }
    }
}

# Never let analysis fall back to the host's programs.
$shim = Join-Path (Split-Path -Parent $appDir) "bin\wgsextract.cmd"
if (-not (Test-Path -LiteralPath $shim -PathType Leaf)) {
    [Console]::Error.WriteLine("WGS Extract CLI setup has not finished ($shim is missing). Run the WGS Extract setup action again.")
    exit 127
}
$envsDir = Get-PixiEnvironmentsDirectory -AppDir $appDir
$prefix = if ($envsDir) { Get-PixiDefaultEnvironment -AppDir $appDir -EnvsDir $envsDir }
if (-not $prefix) {
    [Console]::Error.WriteLine("WGS Extract's tools are missing from $envsDir. Run Setup again on the Settings page to install them.")
    exit 127
}

# Use the package cache setup-wgsextract-pixi.ps1 installed the environment with.
if (-not $env:PIXI_CACHE_DIR) {
    $pixiBaseDir = if ($env:WGSEXTRACT_PIXI_BASE_DIR) { $env:WGSEXTRACT_PIXI_BASE_DIR } else { Join-Path $env:LOCALAPPDATA "WGSExtractPixi" }
    $env:PIXI_CACHE_DIR = Join-Path $pixiBaseDir "cache"
}

# Pixi resolution: an explicit $env:PIXI, then the Pixi on PATH or in Pixi's
# home (PIXI_HOME, else ~\.pixi), where install_windows.bat installs it
# (Windows setup does not embed Pixi).
$pixi = $env:PIXI
if ($pixi -and -not (Test-Path -LiteralPath $pixi -PathType Leaf)) {
    Write-Error "PIXI is set but is not executable: $pixi"
    exit 127
}
if (-not $pixi) {
    $command = Get-Command pixi -ErrorAction SilentlyContinue
    if ($command -and $command.CommandType -in @("Application", "ExternalScript")) {
        $pixi = if ($command.Path) { $command.Path } else { $command.Source }
    }
}
if (-not $pixi) {
    foreach ($pixiHome in @($env:PIXI_HOME, (Join-Path $HOME ".pixi"))) {
        if (-not $pixiHome) { continue }
        $homePixi = Join-Path $pixiHome "bin\pixi.exe"
        if (Test-Path -LiteralPath $homePixi -PathType Leaf) {
            $pixi = $homePixi
            break
        }
    }
}
$activation = Join-Path $appDir ".pixi\wgsextract-activation.json"
$python = Join-Path $prefix "python.exe"
$executable = $pixi
$arguments = @("run", "--no-install", "--frozen", "--environment", "default") + $args
# Batch and PowerShell Pixi shims must be invoked by PowerShell, not by the
# direct launcher's fallback subprocess.
if ($commandName -eq "wgsextract" -and -not $env:PIXI -and
    (-not $pixi -or [System.IO.Path]::GetExtension($pixi) -eq ".exe") -and
    (Test-Path -LiteralPath $python -PathType Leaf) -and (Test-Path -LiteralPath $activation -PathType Leaf)) {
    $executable = $python
    $fallback = if ($pixi) { $pixi } else { "-" }
    $arguments = @("-X", "utf8", (Join-Path $scriptsRoot "installed_cli.py"), "launch", $activation, $fallback) + @($args | Select-Object -Skip 1)
}
if (-not $executable) {
    Write-Error "Pixi was not found. Run the WGS Extract setup action again."
    exit 127
}

Push-Location $appDir
try {
    if ($env:WGSEXTRACT_FORWARD_STDIN -eq "1") {
        Invoke-ForwardedCommand -FilePath $executable -Arguments $arguments -InputObjects @($input)
    } else {
        Invoke-ForwardedCommand -FilePath $executable -Arguments $arguments
    }
} finally {
    Pop-Location
}
