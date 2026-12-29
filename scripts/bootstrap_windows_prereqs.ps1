# Installs Pixi for the current user when it's missing: the one prerequisite of
# install_windows.bat. Every tool, Python included, then comes from Pixi.
[CmdletBinding()]
param(
    [string]$PixiInstallUrl = $(if ($env:WGSEXTRACT_PIXI_INSTALL_URL) { $env:WGSEXTRACT_PIXI_INSTALL_URL } else { "" }),
    [string]$PixiInstallSha256 = $(if ($env:WGSEXTRACT_PIXI_INSTALL_SHA256) { $env:WGSEXTRACT_PIXI_INSTALL_SHA256 } else { "" }),
    [switch]$SkipPixiInstall,
    # For a launcher that only reads the exit code (install_windows.bat): on
    # failure print just the message and exit 1. Without it errors are thrown,
    # so a calling script (dev_setup.ps1) stops too.
    [switch]$PlainErrors,
    [switch]$RecordInstallerLayout,
    # install_windows.bat --scope machine: WGS Extract's own Pixi in PIXI_HOME
    # (under Program Files), never one found on PATH, and no change to the
    # user's PATH: the launcher names it directly.
    [switch]$MachineScope
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Message)
    Write-Host $Message
}

function Copy-UrlOrFile {
    param(
        [string]$Source,
        [string]$Destination
    )

    if (Test-Path -LiteralPath $Source) {
        Copy-Item -LiteralPath $Source -Destination $Destination -Force
        return
    }

    $releaseAsset = Resolve-GitHubReleaseAsset -Source $Source
    if ($releaseAsset) {
        try {
            Copy-GitHubReleaseAsset -Asset $releaseAsset -Destination $Destination
            return
        }
        catch {
            Write-Warning "GitHub API release-asset download failed for ${Source}: $($_.Exception.Message). Falling back to direct URL."
        }
    }

    $invokeParams = @{
        Uri = $Source
        OutFile = $Destination
        Headers = @{ "User-Agent" = "wgsextract-cli-installer" }
        TimeoutSec = 60
    }
    if ((Get-Command Invoke-WebRequest).Parameters.ContainsKey("UseBasicParsing")) {
        $invokeParams.UseBasicParsing = $true
    }
    Invoke-BootstrapRequestWithRetry -Parameters $invokeParams -Description "direct Pixi download"
}

function Invoke-BootstrapRequestWithRetry {
    param(
        [hashtable]$Parameters,
        [string]$Description
    )
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Invoke-WebRequest @Parameters
            return
        }
        catch {
            Remove-Item -LiteralPath $Parameters.OutFile -ErrorAction SilentlyContinue
            Write-Warning "$Description attempt ${attempt}/3 failed: $($_.Exception.Message)"
            if ($attempt -eq 3) { throw }
            Start-Sleep -Seconds (2 * $attempt)
        }
    }
}

function Resolve-GitHubReleaseAsset {
    param([string]$Source)

    try {
        $uri = [System.Uri]$Source
    }
    catch {
        return $null
    }
    if ($uri.Host -ne "github.com") {
        return $null
    }

    $path = $uri.AbsolutePath.Trim("/")
    $taggedMatch = [regex]::Match($path, "^([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$")
    $latestMatch = [regex]::Match($path, "^([^/]+)/([^/]+)/releases/latest/download/(.+)$")
    if ($taggedMatch.Success) {
        return [pscustomobject]@{
            ApiUrl = "https://api.github.com/repos/$([System.Uri]::UnescapeDataString($taggedMatch.Groups[1].Value))/$([System.Uri]::UnescapeDataString($taggedMatch.Groups[2].Value))/releases/tags/$([System.Uri]::UnescapeDataString($taggedMatch.Groups[3].Value))"
            AssetName = [System.Uri]::UnescapeDataString($taggedMatch.Groups[4].Value)
        }
    }
    if ($latestMatch.Success) {
        return [pscustomobject]@{
            ApiUrl = "https://api.github.com/repos/$([System.Uri]::UnescapeDataString($latestMatch.Groups[1].Value))/$([System.Uri]::UnescapeDataString($latestMatch.Groups[2].Value))/releases/latest"
            AssetName = [System.Uri]::UnescapeDataString($latestMatch.Groups[3].Value)
        }
    }
    return $null
}

function Copy-GitHubReleaseAsset {
    param(
        [Parameter(Mandatory = $true)]$Asset,
        [Parameter(Mandatory = $true)][string]$Destination
    )

    $headers = @{
        Accept = "application/vnd.github+json"
        "User-Agent" = "wgsextract-cli-installer"
    }
    if ($env:GITHUB_TOKEN) {
        $headers["Authorization"] = "Bearer $env:GITHUB_TOKEN"
    }

    $release = $null
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            $release = Invoke-RestMethod -UseBasicParsing -Uri $Asset.ApiUrl -Headers $headers -TimeoutSec 15
            break
        }
        catch {
            Write-Warning "Pixi release metadata attempt ${attempt}/3 failed: $($_.Exception.Message)"
            if ($attempt -eq 3) { throw }
            Start-Sleep -Seconds (2 * $attempt)
        }
    }

    $releaseAsset = $release.assets | Where-Object { $_.name -eq $Asset.AssetName } | Select-Object -First 1
    if (-not $releaseAsset) {
        throw "Release $($release.tag_name) does not include asset $($Asset.AssetName)."
    }

    $assetHeaders = @{
        Accept = "application/octet-stream"
        "User-Agent" = "wgsextract-cli-installer"
    }
    if ($env:GITHUB_TOKEN) {
        $assetHeaders["Authorization"] = "Bearer $env:GITHUB_TOKEN"
    }

    $invokeParams = @{
        Uri = $releaseAsset.url
        Headers = $assetHeaders
        OutFile = $Destination
        TimeoutSec = 60
        UseBasicParsing = $true
    }
    Invoke-BootstrapRequestWithRetry -Parameters $invokeParams -Description "Pixi GitHub release API download"
    Write-Step "Downloaded $($Asset.AssetName) from GitHub Releases API release $($release.tag_name)."
}

function Add-PathForCurrentProcess {
    param([string]$PathToAdd)

    # Compared entry by entry: -like would read [ ] in a folder name as a wildcard.
    $entries = @($env:Path -split ";" | ForEach-Object { $_.TrimEnd('\') })
    if ((Test-Path -LiteralPath $PathToAdd) -and ($entries -notcontains $PathToAdd.TrimEnd('\'))) {
        $env:Path = "$PathToAdd;$env:Path"
    }
}

# Pixi's bin folder: under PIXI_HOME, Pixi's own setting for where it lives (for
# example D:\Tools\pixi), else under ~\.pixi, where Pixi's installer puts it.
function Get-PixiBinDirectory {
    $pixiHome = if ($env:PIXI_HOME) { $env:PIXI_HOME } else { Join-Path $env:USERPROFILE ".pixi" }
    return Join-Path $pixiHome "bin"
}

function Assert-FileSha256 {
    param(
        [string]$Path,
        [string]$ExpectedSha256,
        [string]$Label
    )

    if (-not $ExpectedSha256) {
        throw "$Label requires a trusted SHA-256 digest."
    }
    if ($ExpectedSha256 -notmatch '^[0-9a-fA-F]{64}$') {
        throw "$Label SHA-256 must be a 64-character hexadecimal digest."
    }

    # Not Get-FileHash: Windows PowerShell 5.1 started from PowerShell 7 (as the
    # GUI installer does) inherits a PSModulePath that hides it.
    $stream = [System.IO.File]::OpenRead((Convert-Path -LiteralPath $Path))
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $actual = [System.BitConverter]::ToString($sha256.ComputeHash($stream)).Replace("-", "")
    }
    finally {
        $sha256.Dispose()
        $stream.Dispose()
    }
    if ($actual -ine $ExpectedSha256) {
        throw "$Label SHA-256 mismatch. Expected $ExpectedSha256 but got $actual."
    }
    Write-Step "$Label SHA-256 verified."
}

function Add-PixiToUserPath {
    param([string]$Directory, [Microsoft.Win32.RegistryKey]$Key)
    $userPath = [string]$Key.GetValue(
        "Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames
    )
    $entries = @($userPath -split ";" | ForEach-Object {
        [Environment]::ExpandEnvironmentVariables($_).Trim().TrimEnd('\')
    })
    if ($entries -notcontains $Directory.TrimEnd('\')) {
        $Key.SetValue(
            "Path", "$Directory;$userPath", [Microsoft.Win32.RegistryValueKind]::ExpandString
        )
        return $true
    }
    return $false
}

function Ensure-Pixi {
    if ($MachineScope) {
        $own = Join-Path (Get-PixiBinDirectory) "pixi.exe"
        Add-PathForCurrentProcess (Get-PixiBinDirectory)
        $pixi = if (Test-Path -LiteralPath $own -PathType Leaf) { Get-Command $own } else { $null }
    } else {
        # A Pixi already in ~\.pixi still counts when PIXI_HOME names another folder.
        Add-PathForCurrentProcess (Join-Path $env:USERPROFILE ".pixi\bin")
        Add-PathForCurrentProcess (Get-PixiBinDirectory)
        $pixi = Get-Command pixi -ErrorAction SilentlyContinue
    }
    if ($pixi) {
        Assert-PixiVersion -Executable $pixi.Source
        Write-Step "Pixi found: $($pixi.Source)"
        return
    }
    if ($SkipPixiInstall) {
        throw "Pixi was not found. Install Pixi or rerun without --skip-pixi-bootstrap."
    }

    Write-Step "Pixi was not found; installing Pixi..."
    $bootstrapVersion = "0.84.1"
    if ($env:PIXI_VERSION -and $env:PIXI_VERSION -notin @("v$bootstrapVersion", $bootstrapVersion)) {
        throw "No trusted Pixi checksums for $env:PIXI_VERSION; use v$bootstrapVersion."
    }
    $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    switch ($arch) {
        "AMD64" {
            $asset = "pixi-x86_64-pc-windows-msvc.exe"
            $expected = "c70256c52b93f8012282bac0986c35f31731ff3a74298c8ed047d11a7b997199"
        }
        "ARM64" {
            $asset = "pixi-aarch64-pc-windows-msvc.exe"
            $expected = "05b6a46a57802b6d46a605571739c0be4652012f8404bfaba51c21fc3825bda6"
        }
        default { throw "Unsupported Pixi architecture: $arch" }
    }
    $url = if ($PixiInstallUrl) { $PixiInstallUrl } else { "https://github.com/prefix-dev/pixi/releases/download/v$bootstrapVersion/$asset" }
    if ($PixiInstallSha256) { $expected = $PixiInstallSha256 }
    $bin = Get-PixiBinDirectory
    New-Item -ItemType Directory -Path $bin -Force | Out-Null
    $download = Join-Path $bin ("pixi-download-{0}.exe" -f ([guid]::NewGuid()))
    try {
        Copy-UrlOrFile -Source $url -Destination $download
        Assert-FileSha256 -Path $download -ExpectedSha256 $expected -Label "Pixi executable"
        [IO.File]::Move($download, (Join-Path $bin 'pixi.exe'))
        $pathAdded = $false
        if (-not $MachineScope) {
            $environment = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
            try {
                $pathAdded = Add-PixiToUserPath -Directory $bin -Key $environment
            } finally {
                $environment.Dispose()
            }
        }
        Add-PathForCurrentProcess $bin
        if ($RecordInstallerLayout) {
            & (Join-Path $PSScriptRoot 'windows_install_layout.ps1') -Action RecordPixi -Path (Join-Path $bin 'pixi.exe') -PathEntryAdded:$pathAdded
        }
        $pixi = if ($MachineScope) {
            Get-Command $own
        } else {
            Get-Command pixi -ErrorAction SilentlyContinue
        }
        if (-not $pixi) {
            throw "Pixi installation completed, but pixi was not found on PATH."
        }
        Assert-PixiVersion -Executable $pixi.Source
        Write-Step "Pixi installed: $($pixi.Source)"
    }
    finally {
        Remove-Item -LiteralPath $download -Force -ErrorAction SilentlyContinue
    }
}

function Assert-PixiVersion {
    param([string]$Executable)
    $manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot "..\pixi.toml") -Raw
    # Pixi enforces the full version range when it loads the manifest.
    $requirement = [regex]::Match($manifest, '(?m)^[ \t]*requires-pixi[ \t]*=[ \t]*"[ \t]*>=[ \t]*([0-9]+\.[0-9]+\.[0-9]+)[ \t]*[,"]')
    if (-not $requirement.Success) { throw "Cannot read the minimum Pixi version from pixi.toml." }
    $minimum = $requirement.Groups[1].Value
    $installed = & $Executable --version
    if ($LASTEXITCODE -ne 0 -or "$installed" -notmatch '^pixi ([0-9]+\.[0-9]+\.[0-9]+)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$' -or
        [version]$Matches[1] -lt [version]$minimum -or
        ([version]$Matches[1] -eq [version]$minimum -and $Matches[2])) {
        throw "Pixi >=$minimum is required; found $installed at $Executable. Update that Pixi installation (for example with 'pixi self-update'), then rerun setup. Your Pixi installation was not changed."
    }
}

# -PlainErrors: show only the error's message, not PowerShell's error record.
trap {
    if ($PlainErrors) {
        [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
        exit 1
    }
    break
}

Ensure-Pixi
