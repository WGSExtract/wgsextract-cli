$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$repoUrl = if ($env:WGSEXTRACT_REPO_URL) { $env:WGSEXTRACT_REPO_URL } else { "https://github.com/WGSExtract/wgsextract-cli" }
$scriptDir = Split-Path -Parent $PSCommandPath
$scriptsRoot = Split-Path -Parent $scriptDir
$defaultReleaseTagFile = if ($env:WGSEXTRACT_RELEASE_TAG_FILE) { $env:WGSEXTRACT_RELEASE_TAG_FILE } else { Join-Path $scriptsRoot "wgsextract-release-tag.txt" }
$defaultReleaseTag = if ($env:WGSEXTRACT_DEFAULT_RELEASE_TAG) {
    $env:WGSEXTRACT_DEFAULT_RELEASE_TAG
} elseif (Test-Path -LiteralPath $defaultReleaseTagFile -PathType Leaf) {
    $tag = Get-Content -LiteralPath $defaultReleaseTagFile -TotalCount 1
    if ($tag) { $tag.Trim() } else { "" }
} else {
    ""
}
if (-not $defaultReleaseTag) { $defaultReleaseTag = "latest" }
$requestedRef = if ($env:WGSEXTRACT_REF) { $env:WGSEXTRACT_REF } elseif ($env:WGSEXTRACT_RELEASE_TAG) { $env:WGSEXTRACT_RELEASE_TAG } else { $defaultReleaseTag }
$bundleRoot = if ($env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE) { $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE } else { Split-Path -Parent $scriptsRoot }
# The runtime goes in the app's data folder, apart from the user's files in the workspace. Apps up to
# 0.8.6 installed it in the workspace ($legacyRuntime).
$legacyRuntime = Join-Path $bundleRoot "runtime\wgsextract-cli"
$installDir = if ($env:WGSEXTRACT_INSTALL_DIR) {
    $env:WGSEXTRACT_INSTALL_DIR
} elseif ($env:WGSEXTRACT_GUI_APP_DATA) {
    Join-Path $env:WGSEXTRACT_GUI_APP_DATA "runtime\wgsextract-cli"
} else {
    $legacyRuntime
}
$movesLegacyRuntime = [System.IO.Path]::GetFullPath($legacyRuntime).TrimEnd("\") -ne [System.IO.Path]::GetFullPath($installDir).TrimEnd("\")
$appDir = Join-Path $installDir "app"
$binDir = Join-Path $installDir "bin"

. (Join-Path $scriptDir "wgsextract-msys2.ps1")
. (Join-Path $scriptDir "install-ownership.ps1")
. (Join-Path $scriptDir "setup-transaction.ps1")
$msys2Root = Get-WGSExtractMsys2Root

function Remove-SupersededPixiProjects([string]$EnvsDir, [string]$Runtime) {
    if (-not (Test-LocalSetupPath $EnvsDir)) { return }
    . (Join-Path $scriptDir "uninstall-content.ps1")
    . (Join-Path $scriptDir "uninstall-inventory.ps1")
    . (Join-Path $scriptDir "uninstall-tree.ps1")
    # Upgrade cleanup is best effort. Use the same package records and
    # no-follow walk as uninstall, without adopting the shared parent.
    function Write-Incomplete([string]$Message) { Write-Warning $Message }
    function Resolve-InstallPath([string]$Path) {
        try { Assert-UnlinkedSetupPath $Path; return $Path } catch { return $null }
    }
    try {
        foreach ($project in Get-AppPixiProjects $EnvsDir (Join-Path $Runtime "app")) {
            try {
                Assert-UnlinkedSetupPath $project.FullName
                $null = Remove-InstallTree $project "project" $Runtime
            } catch {
                Write-Warning "Could not remove the Pixi project in $($project.FullName): $_"
            }
        }
    } catch {
        Write-Warning "Could not check the Pixi projects in ${EnvsDir}: $_"
    }
}

function Test-MsysInstall {
    param([Parameter(Mandatory = $true)][string]$Root)
    return (Test-Path -LiteralPath (Join-Path $Root "usr\bin\pacman.exe") -PathType Leaf) -and
           (Test-Path -LiteralPath (Join-Path $Root "usr\bin\bash.exe") -PathType Leaf)
}

function Find-Pixi {
    if ($env:PIXI -and (Test-Path -LiteralPath $env:PIXI -PathType Leaf)) { return $env:PIXI }
    $command = Get-Command pixi -ErrorAction SilentlyContinue
    if ($command -and $command.Path) { return $command.Path }
    if ($command -and $command.Source) { return $command.Source }
    # Pixi's home: PIXI_HOME (Pixi's own setting), then ~\.pixi.
    foreach ($pixiHome in @($env:PIXI_HOME, (Join-Path $HOME ".pixi"))) {
        if (-not $pixiHome) { continue }
        $homePixi = Join-Path $pixiHome "bin\pixi.exe"
        if (Test-Path -LiteralPath $homePixi -PathType Leaf) { return $homePixi }
    }
    return $null
}

function Write-Utf8File {
    param(
        [Parameter(Mandatory = $true)][string]$LiteralPath,
        [Parameter(Mandatory = $true)][string]$Value
    )

    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($LiteralPath, $Value, $utf8NoBom)
}

function Get-SourceReleaseTag {
    param([string]$AppDir)

    $tagFile = Join-Path $AppDir ".wgsextract-release-tag"
    if (Test-Path -LiteralPath $tagFile -PathType Leaf) {
        return ([string](Get-Content -LiteralPath $tagFile -Raw)).Trim()
    }

    # Released versions through 0.8.10 did not record the tag in the source tree.
    $manifest = Join-Path $AppDir "pixi.toml"
    if (-not (Test-Path -LiteralPath $manifest -PathType Leaf)) { return }
    $workspace = $false
    foreach ($line in Get-Content -LiteralPath $manifest) {
        if ($line -match '^\s*\[') {
            $workspace = $line -match '^\s*\[(workspace|project)\]\s*(?:#.*)?$'
        } elseif ($workspace -and $line -match '^\s*version\s*=\s*["'']([^"'']+)["'']\s*(?:#.*)?$') {
            return "v$($Matches[1])"
        }
    }
}

function Restore-AppSource {
    param(
        [Parameter(Mandatory = $true)][string]$Archive,
        [Parameter(Mandatory = $true)][string]$AppDir,
        [Parameter(Mandatory = $true)][string]$InstallId,
        [Parameter(Mandatory = $true)][string]$ReleaseTag,
        [Parameter(Mandatory = $true)][string]$Journal,
        [Parameter(Mandatory = $true)][hashtable]$Transaction
    )

    if ($ReleaseTag -cne "custom" -and
        (Test-Path -LiteralPath (Join-Path $AppDir "install_windows.bat") -PathType Leaf) -and
        (Test-Path -LiteralPath (Join-Path $AppDir "pixi.toml") -PathType Leaf) -and
        (Get-SourceReleaseTag -AppDir $AppDir) -ceq $ReleaseTag) {
        return $false
    }

    # The .zip, as the CLI's own Windows installer uses: the release has
    # symlinks, which tar.exe can't create without Developer Mode ("Invalid
    # argument") and ZIP extraction writes as small files. Stage beside app so
    # publishing is a rename. Use the .NET Framework's two-argument API: an inherited PSModulePath
    # can load PowerShell 7's Archive module into Windows PowerShell 5.1, where
    # its three-argument ExtractToDirectory overload doesn't exist.
    $staging = $Transaction.Staging
    $previousAppDir = Join-Path $Transaction.WorkDir "previous-app"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    try {
        [System.IO.Compression.ZipFile]::ExtractToDirectory($Archive, $staging)
        $top = @(Get-ChildItem -LiteralPath $staging -Directory)
        if ($top.Count -ne 1) {
            throw "Downloaded archive did not contain a single source directory."
        }
        foreach ($required in @("install_windows.bat", "pixi.toml")) {
            if (-not (Test-Path -LiteralPath (Join-Path $top[0].FullName $required) -PathType Leaf)) {
                throw "Downloaded archive did not contain $required."
            }
        }
        Write-SetupFileInventory $top[0].FullName $InstallId
        Save-AppSetupTransaction $Journal $Transaction
        if ($Transaction.HadApp) { Move-AppDirectory $AppDir $previousAppDir }
        Move-AppDirectory $top[0].FullName $AppDir
        return $true
    }
    finally {
        try { Remove-DirectoryWithRetry -Path $staging }
        catch { Write-Warning "Could not remove source staging directory ${staging}: $_" }
    }
}

function Request([hashtable]$Options) {
    for ($attempt = 1; ; $attempt++) {
        try {
            return Request-Once $Options
        } catch {
            if ($attempt -ge 3) { throw }
            Start-Sleep -Seconds $attempt
        }
    }
}

function Request-Once([hashtable]$Options) {
    $current = [uri]$Options.Uri
    for ($redirect = 0; $redirect -le 10; $redirect++) {
        if ($current.Scheme -notin @('https', 'http')) { throw 'Source downloads require HTTP or HTTPS.' }
        $webRequest = [Net.WebRequest]::CreateHttp($current)
        $webRequest.AllowAutoRedirect = $false
        $timeoutMs = if ($Options.TimeoutSec) { [int]$Options.TimeoutSec * 1000 } else { 60000 }
        $webRequest.Timeout = $timeoutMs
        $webRequest.ReadWriteTimeout = $timeoutMs
        $webRequest.UserAgent = 'wgsextract-cli-installer'
        if ($Options.Method) { $webRequest.Method = $Options.Method }
        $response = $null
        try {
            $response = $webRequest.GetResponse()
            $status = [int]$response.StatusCode
            if ($status -in @(301, 302, 303, 307, 308)) {
                if ($Options.Json) { throw 'Release metadata redirects are not allowed.' }
                $location = $response.Headers['Location']
                if (-not $location) { throw 'Source redirect has no destination.' }
                $next = [uri]::new($current, $location)
                if ($current.Scheme -eq 'https' -and $next.Scheme -ne 'https') {
                    throw 'Refusing a source download redirected away from HTTPS.'
                }
                $current = $next
            } elseif ($status -ne 200) {
                throw "Unexpected source download response: HTTP $status"
            } elseif ($Options.Method -eq 'HEAD') {
                return $response.ResponseUri
            } elseif ($Options.OutFile) {
                $file = [IO.File]::Create($Options.OutFile)
                try {
                    $response.GetResponseStream().CopyTo($file)
                    if ($response.ContentLength -ge 0 -and $file.Length -ne $response.ContentLength) {
                        throw "Incomplete source download: expected $($response.ContentLength) bytes, received $($file.Length)."
                    }
                } finally { $file.Dispose() }
                return
            } elseif ($Options.Json) {
                $reader = [IO.StreamReader]::new($response.GetResponseStream())
                try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
            } else {
                $buffer = [char[]]::new(129)
                $reader = [IO.StreamReader]::new($response.GetResponseStream())
                try { $count = $reader.ReadBlock($buffer, 0, $buffer.Length) } finally { $reader.Dispose() }
                if ($count -eq $buffer.Length) { throw 'Release source SHA-256 response is too large.' }
                return [string]::new($buffer, 0, $count)
            }
        } finally {
            if ($response) { $response.Dispose() }
        }
    }
    throw 'Too many source download redirects.'
}

function Resolve-LatestReleaseTag([string]$repo) {
    $final = (Request @{ Uri = "$repo/releases/latest"; Method = 'HEAD' }).AbsoluteUri
    $tagPrefix = "$repo/releases/tag/"
    $ref = ''
    if ($final.StartsWith($tagPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        $ref = $final.Substring($tagPrefix.Length)
    }
    if ($ref -cnotmatch '\Av[0-9]+\.[0-9]+\.[0-9]+\z') {
        $ref = ''
        if ($repo -match '\Ahttps://github\.com/([^/]+/[^/]+)\z') {
            $releasesUrl = "https://api.github.com/repos/$($Matches[1])/releases?per_page=100"
            try {
                $releases = (Request @{ Uri = $releasesUrl; Json = $true }) | ConvertFrom-Json
                $release = $releases | Where-Object {
                    $published = [datetime]::MinValue
                    $_.tag_name -is [string] -and $_.tag_name -cmatch '\Av[0-9]+\.[0-9]+\.[0-9]+\z' -and
                    $_.draft -is [bool] -and $_.draft -eq $false -and
                    $_.prerelease -is [bool] -and $_.prerelease -eq $false -and
                    ($_.published_at -is [datetime] -or $_.published_at -is [datetimeoffset] -or
                        ($_.published_at -is [string] -and [datetime]::TryParseExact(
                            $_.published_at, 'yyyy-MM-ddTHH:mm:ssZ', [Globalization.CultureInfo]::InvariantCulture,
                            [Globalization.DateTimeStyles]::AdjustToUniversal, [ref]$published)))
                } | Sort-Object -Property published_at -Descending | Select-Object -First 1
                if ($release) { $ref = $release.tag_name }
            } catch {
                # Keep the same actionable error for failed or invalid API responses.
                $ref = ''
            }
        }
        if (-not $ref) {
            throw 'Could not determine latest release tag. To bypass latest-release resolution, set WGSEXTRACT_RELEASE_TAG=<tag>, WGSEXTRACT_REF=main, or WGSEXTRACT_ARCHIVE_URL=<url>.'
        }
    }
    return $ref
}

# Pre-state snapshot so the manifest records who owns each prerequisite.
$msys2PreInstalled = Test-MsysInstall -Root $msys2Root
$pixiPreInstalled = ($null -ne (Find-Pixi))
# Where install_windows.bat installs Pixi. Even an empty existing folder is shared.
$pixiHomeBefore = if ($env:PIXI_HOME) { $env:PIXI_HOME } else { Join-Path $HOME ".pixi" }

$ref = $requestedRef
if ($env:WGSEXTRACT_ARCHIVE_URL) {
    if (-not ($env:WGSEXTRACT_REF -or $env:WGSEXTRACT_RELEASE_TAG)) { $ref = "custom" }
    $archiveUrls = @($env:WGSEXTRACT_ARCHIVE_URL)
} else {
    if ($requestedRef -eq "latest" -or -not $requestedRef) {
        $ref = Resolve-LatestReleaseTag $repoUrl
    } else {
        $ref = $requestedRef
    }
    # Build a fallback list. github.com/.../archive/$ref.zip is the
    # canonical URL but it intermittently returns 504 from the github.com
    # edge while the underlying codeload CDN remains healthy. Always include
    # codeload as a fallback so flaky edge outages don't break setup.
    $archiveUrls = @("$repoUrl/archive/$ref.zip")
    if ($repoUrl -match '^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$') {
        $owner = $Matches[1]
        $repo = $Matches[2]
        if ($ref -like 'v*' -or $ref -match '^\d') {
            $archiveUrls += "https://codeload.github.com/$owner/$repo/zip/refs/tags/$ref"
        }
        $archiveUrls += "https://codeload.github.com/$owner/$repo/zip/refs/heads/$ref"
        $archiveUrls += "https://codeload.github.com/$owner/$repo/zip/$ref"
    }
}

New-Item -ItemType Directory -Force -Path $installDir, (Join-Path $installDir "tmp"), $binDir | Out-Null
$journal = Join-Path $installDir ".setup-transaction.json"
$lock = Open-AppSetupLock $installDir
$workDir = Join-Path (Join-Path $installDir "tmp") ("install." + [guid]::NewGuid().ToString("N"))
$archive = Join-Path $workDir "wgsextract-cli.zip"
$previousAppDir = Join-Path $workDir "previous-app"
$canClean = $false

try {
    Complete-AppSetupTransaction $journal $appDir
    $installId = Get-SetupInstallId $installDir
    $canClean = $true
    New-Item -ItemType Directory -Force -Path $workDir | Out-Null
    $transaction = @{
        WorkDir = $workDir
        Staging = "$appDir." + [guid]::NewGuid().ToString("N").Substring(0, 8)
        HadApp = Test-Path -LiteralPath $appDir
        Environments = @()
    }
    $downloadAttempts = 5
    $downloaded = $false
    foreach ($currentUrl in $archiveUrls) {
        Write-Host "Downloading WGS Extract CLI from $currentUrl"
        for ($attempt = 1; $attempt -le $downloadAttempts; $attempt += 1) {
            try {
                if ([IO.File]::Exists($currentUrl)) {
                    Copy-Item -LiteralPath $currentUrl -Destination $archive
                } else {
                    Request-Once @{ Uri = $currentUrl; OutFile = $archive; TimeoutSec = 120 }
                }
                $downloaded = $true
                break
            }
            catch {
                $message = $_.Exception.Message
                if ($attempt -eq $downloadAttempts) {
                    Write-Host "All $downloadAttempts attempts failed for $currentUrl ($message). Trying next fallback URL if any..."
                    break
                }
                $delay = [int][math]::Min(60, [math]::Pow(2, $attempt))
                Write-Host "Download attempt $attempt/$downloadAttempts failed ($message). Retrying in $delay s..."
                Start-Sleep -Seconds $delay
            }
        }
        if ($downloaded) { break }
    }
    if (-not $downloaded) {
        throw "Failed to download WGS Extract CLI from any of: $($archiveUrls -join ', ')"
    }
    $sourceReplaced = Restore-AppSource -Archive $archive -AppDir $appDir -InstallId $installId -ReleaseTag $ref -Journal $journal -Transaction $transaction
    $installedRef = if ($ref -ceq "custom") {
        $sourceTag = Get-SourceReleaseTag -AppDir $appDir
        if ($sourceTag) { $sourceTag } else { $ref }
    } else { $ref }

    $installBat = Join-Path $appDir "install_windows.bat"
    if (-not (Test-Path -LiteralPath $installBat -PathType Leaf)) {
        Write-Error "Upstream install_windows.bat not found at $installBat. Tarball layout changed?"
        exit 1
    }

    # A CLI release that can't install on Windows ARM64 says so here, before Setup makes any folder outside
    # the runtime: without an install manifest, uninstall can't remove those.
    $nativeArchitecture = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    if ($nativeArchitecture -eq "ARM64") {
        & $env:ComSpec /d /c "call `"$installBat`" --dry-run"
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    # Redirect Pixi cache+envs to a short machine-local path to avoid Windows MAX_PATH
    # (260) issues when nested under the workspace. Tracked in install-manifest so the
    # uninstaller removes them.
    $pixiBaseDir = if ($env:WGSEXTRACT_PIXI_BASE_DIR) { $env:WGSEXTRACT_PIXI_BASE_DIR } else { Join-Path $env:LOCALAPPDATA "WGSExtractPixi" }
    $pixiCacheDirNew = Join-Path $pixiBaseDir "cache"
    $originalEnvsDir = Join-Path $pixiBaseDir "envs"
    $pixiEnvsDirNew = $originalEnvsDir
    $createdPixiDirs = [Collections.Generic.List[string]]::new()
    $ownedPixiDirs = @(Initialize-SetupPixiDirectories $pixiBaseDir $installId $createdPixiDirs)
    # A pre-marker installation (including 0.14) can share its envs folder.
    # Put the new environments in a separate, marked folder, never inventory
    # the old one. Pixi records this location in the project's config.toml.
    if (-not (Test-SetupDirectoryOwner $pixiEnvsDirNew $installId)) {
        $privateEnvs = Join-Path $pixiBaseDir "cli-envs"
        if (-not (New-SetupDirectory $privateEnvs $installId $createdPixiDirs)) {
            throw "Setup needs a private Pixi folder. Neither envs nor cli-envs in $pixiBaseDir belongs to this installation. Choose a different Pixi base folder and run Setup again."
        }
        $pixiEnvsDirNew = $privateEnvs
        $ownedPixiDirs += $privateEnvs
    }
    $ownPixiHome = -not $pixiPreInstalled -and (New-SetupDirectory $pixiHomeBefore $installId)
    $pixiConfig = Join-Path $pixiHomeBefore "config.toml"
    $hadPixiConfig = Test-Path -LiteralPath $pixiConfig
    $env:PIXI_CACHE_DIR = $pixiCacheDirNew
    $env:PIXI_PROJECT_ENVIRONMENT_DIR = $pixiEnvsDirNew
    if ($sourceReplaced -and (Test-Path -LiteralPath $previousAppDir)) {
        $previousProjects = @(Get-AppPixiProjects $pixiEnvsDirNew $appDir)
        if ($previousProjects.Count) {
            # Install at the final path: Pixi environments contain absolute prefixes.
            $transaction.EnvironmentBackupDir = Join-Path $pixiEnvsDirNew ("old-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
            $transaction.Environments = @(foreach ($project in $previousProjects) {
                @{ Path = $project.FullName; Backup = (Join-Path $transaction.EnvironmentBackupDir $project.Name) }
            })
            Save-AppSetupTransaction $journal $transaction
            New-Item -ItemType Directory -Path $transaction.EnvironmentBackupDir | Out-Null
            foreach ($project in $transaction.Environments) {
                Move-AppDirectory $project.Path $project.Backup
            }
        }
    }

    # CLI releases before native Windows tools (0.6.x and older) install MSYS2
    # and its pacman tools; newer ones take every tool from Pixi and need none.
    $usesMsys2 = Test-Path -LiteralPath (Join-Path $appDir "scripts\setup_pacman_runtime.ps1") -PathType Leaf
    if ($usesMsys2) {
        # The app's own folder for MSYS2 when %LOCALAPPDATA% can't hold it.
        $userFolder = Get-WGSExtractUserFolder
        $msys2InUserFolder = $msys2Root.StartsWith("$userFolder\", [StringComparison]::OrdinalIgnoreCase)
        if ($msys2InUserFolder) {
            $ownParent = New-SetupDirectory (Split-Path -Parent $userFolder) $installId
            New-WGSExtractUserFolder -InstallId $installId | Out-Null
        }
        # The legacy extractor moves msys64 into a custom-named destination.
        # That destination must not exist yet and is not ours to mark later.
        if (-not $msys2PreInstalled -and (Split-Path -Leaf $msys2Root) -ieq "msys64") {
            New-SetupDirectory $msys2Root $installId | Out-Null
        }
        if (-not $msys2PreInstalled) {
            New-SetupDirectory (Get-WGSExtractMsys2StartMenu) $installId | Out-Null
        }
        $env:MSYS2_ROOT = $msys2Root
    } else {
        $msys2InUserFolder = $false
    }
    # Legacy installers save runtime defaults through platformdirs (4.9.6 in
    # v0.2.0, the first Windows installer). Its override keeps those writes in
    # this transaction, never in the user's config, even if Setup is killed.
    # The app does not need these defaults: it finds MSYS2 through MSYS2_ROOT.
    # Leave LOCALAPPDATA alone: prerequisites must still install at their real paths.
    # platformdirs ignores an override that is not an absolute path.
    $installerConfigRoot = [IO.Path]::GetFullPath((Join-Path $workDir "installer-config"))
    New-Item -ItemType Directory -Path $installerConfigRoot | Out-Null
    $previousConfigRoot = $env:WIN_PD_OVERRIDE_LOCAL_APPDATA
    $previousInstallDirEnv = $env:WGSEXTRACT_INSTALL_DIR
    $pixiBefore = Find-Pixi
    $pixiHashBefore = $null
    if ($pixiBefore -and (Test-Path -LiteralPath $pixiBefore -PathType Leaf) -and
        (Test-SetupDirectoryOwner $pixiHomeBefore $installId)) {
        $expectedOwnedExe = Join-Path $pixiHomeBefore "bin\pixi.exe"
        if ([IO.Path]::GetFullPath($pixiBefore).Equals([IO.Path]::GetFullPath($expectedOwnedExe), [StringComparison]::OrdinalIgnoreCase)) {
            $pixiHashBefore = Get-SetupFileHash $pixiBefore
        }
    }

    Write-Host "Delegating to upstream install_windows.bat (installs Pixi as needed and the CLI's tools)..."
    Push-Location $appDir
    try {
        if ($pixiHashBefore) {
            $transaction.OwnedPixiHome = $pixiHomeBefore
            $transaction.OwnedPixiPath = $pixiBefore
            $transaction.OwnedPixiHashBefore = $pixiHashBefore
        }
        if ($sourceReplaced -or $pixiHashBefore) {
            if ($sourceReplaced) {
                $transaction.InstallerStarted = $true
                $transaction.EnvsDir = $pixiEnvsDirNew
            }
            Save-AppSetupTransaction $journal $transaction
        }
        $env:WIN_PD_OVERRIDE_LOCAL_APPDATA = $installerConfigRoot
        $env:WGSEXTRACT_INSTALL_DIR = $installDir
        & $env:ComSpec /d /c "call `"$installBat`""
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        $env:WIN_PD_OVERRIDE_LOCAL_APPDATA = $previousConfigRoot
        $env:WGSEXTRACT_INSTALL_DIR = $previousInstallDirEnv
        Pop-Location
    }

    if ($usesMsys2 -and -not (Test-MsysInstall -Root $msys2Root)) {
        Write-Error "MSYS2 was not present at $msys2Root after install_windows.bat completed."
        exit 1
    }
    $pixi = Find-Pixi
    if (-not $pixi) {
        Write-Error "Pixi was not found on PATH or in ~\.pixi after install_windows.bat completed."
        exit 1
    }

    $shimPath = Join-Path $binDir "wgsextract.cmd"
    $runScript = Join-Path $scriptDir "run-wgsextract.ps1"
    Write-Utf8File -LiteralPath $shimPath -Value "@echo off`r`npowershell.exe -NoProfile -ExecutionPolicy Bypass -File ""$runScript"" %*`r`n"

    Push-Location $appDir
    $previousConsoleEncoding = [Console]::OutputEncoding
    $previousOutputEncoding = $OutputEncoding
    try {
        # Capture before activation. In an already activated shell, Pixi's
        # hook omits values it didn't need to change.
        $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        [Console]::OutputEncoding = $OutputEncoding
        $activationPath = Join-Path $appDir ".pixi\wgsextract-activation.json"
        $activation = & $pixi shell-hook --json --frozen --environment default | Out-String
        if ($LASTEXITCODE -ne 0) { throw "Pixi activation failed" }
        $prefix = ($activation | ConvertFrom-Json).environment_variables.CONDA_PREFIX
        if (-not $prefix) { throw "Pixi did not activate a Python environment" }
        $python = Join-Path $prefix "python.exe"
        $activation | & $python -X utf8 (Join-Path $scriptDir "..\installed_cli.py") capture $activationPath
        if ($LASTEXITCODE -ne 0) {
            throw "Could not save activation"
        }
    } catch {
        if (Test-Path -LiteralPath $activationPath) {
            Write-Warning "Could not replace the saved environment. Run Setup again to repair it. $_"
        } else {
            Write-Warning "Could not cache CLI activation; commands will continue to run through Pixi. $_"
        }
    } finally {
        [Console]::OutputEncoding = $previousConsoleEncoding
        $OutputEncoding = $previousOutputEncoding
        Pop-Location
    }

    foreach ($dir in $createdPixiDirs) {
        if (Test-SetupDirectoryOwner $dir $installId) { Write-SetupFileInventory $dir $installId }
    }
    $manifestItems = New-Object System.Collections.Generic.List[object]
    if ($ownPixiHome) {
        $pixiBinDir = Split-Path -Parent $pixi
        $pixiInstallRoot = Split-Path -Parent $pixiBinDir
        if ($pixiInstallRoot -and (Test-SetupDirectoryOwner $pixiInstallRoot $installId)) {
            $binaryHash = Get-SetupFileHash $pixi
            $configHash = if (-not $hadPixiConfig -and (Test-Path -LiteralPath $pixiConfig -PathType Leaf)) {
                Get-SetupFileHash $pixiConfig
            }
            $manifestItems.Add(@{ type = "directory"; path = $pixiInstallRoot; ownedBy = "install_windows.bat"; binaryHash = $binaryHash; configHash = $configHash })
            $manifestItems.Add(@{ type = "userPathEntry"; path = $pixiBinDir; ownedBy = "install_windows.bat"; binaryHash = $binaryHash; configHash = $configHash })
        }
    }
    if ($usesMsys2 -and -not $msys2PreInstalled) {
        $manifestItems.Add(@{ type = "msys2Install"; root = $msys2Root; ownedBy = "install_windows.bat" })
    }
    if ($msys2InUserFolder -and (Test-SetupDirectoryOwner $userFolder $installId)) {
        $manifestItems.Add(@{ type = "directory"; path = $userFolder; ownedBy = "setup-wgsextract-pixi.ps1" })
        if ($ownParent) {
            $manifestItems.Add(@{ type = "directoryIfEmpty"; path = (Split-Path -Parent $userFolder); ownedBy = "setup-wgsextract-pixi.ps1" })
        }
    }
    foreach ($dir in $ownedPixiDirs) {
        $manifestItems.Add(@{ type = "directory"; path = $dir; ownedBy = "setup-wgsextract-pixi.ps1" })
    }
    # A rerun of setup finds what the first run installed already there; it is
    # still the app's to remove. So is what an earlier version's setup recorded
    # in the workspace's runtime.
    $pixiHashAfter = if ($pixiHashBefore -and (Test-Path -LiteralPath $pixi -PathType Leaf)) {
        Get-SetupFileHash $pixi
    } else { $null }
    $manifestPath = Join-Path $installDir "install-manifest.json"
    $previousManifests = @($manifestPath)
    if ($movesLegacyRuntime) { $previousManifests += Join-Path $legacyRuntime "install-manifest.json" }
    foreach ($previousManifest in $previousManifests | Where-Object { Test-Path -LiteralPath $_ }) {
        $previous = Get-Content -LiteralPath $previousManifest -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($item in $previous.items) {
            # Legacy Setup also recorded existing Pixi folders. They are shared
            # prerequisites, not items this new install can promise to remove.
            if (-not $previous.installId -and (
                ($item.type -eq "userPathEntry" -and $item.path -eq (Join-Path $pixiHomeBefore "bin")) -or
                ($item.type -eq "directory" -and $item.path -in $pixiHomeBefore, $pixiBaseDir, $pixiCacheDirNew, (Join-Path $pixiBaseDir "envs"))
            )) { continue }
            $key = "$($item.type)|$($item.path)|$($item.root)"
            if (-not ($manifestItems | Where-Object { "$($_.type)|$($_.path)|$($_.root)" -eq $key })) {
                $copy = @{}
                foreach ($property in $item.PSObject.Properties) { $copy[$property.Name] = $property.Value }
                if ($pixiHashBefore -and $pixiHashAfter -and ($pixiHashAfter -cne $pixiHashBefore) -and
                    $copy["type"] -in "directory", "userPathEntry" -and
                    $copy["binaryHash"] -ceq $pixiHashBefore -and
                    (Test-SetupDirectoryOwner $pixiHomeBefore $installId) -and
                    $copy["path"] -in $pixiHomeBefore, (Join-Path $pixiHomeBefore "bin")) {
                    $copy["binaryHash"] = $pixiHashAfter
                }
                $manifestItems.Add($copy)
            }
        }
    }

    # Uninstall goes in this order: MSYS2 (with its own uninstaller) before the
    # folders that hold it.
    $order = @("msys2Package", "msys2Install", "userPathEntry", "directory", "directoryIfEmpty")
    $manifest = @{
        format = 1
        installId = $installId
        createdAt = (Get-Date).ToUniversalTime().ToString("o")
        wgsextractRef = $installedRef
        items = @(foreach ($type in $order) { $manifestItems | Where-Object { $_.type -eq $type } })
    }
    $stagedManifest = Join-Path $workDir "install-manifest.json"
    Set-Content -LiteralPath $stagedManifest -Encoding UTF8 -Value ($manifest | ConvertTo-Json -Depth 5)
    $hadManifest = [IO.File]::Exists($manifestPath)
    if ($sourceReplaced -or $pixiHashBefore) {
        $transaction.PublishingManifest = $true
        $transaction.HadManifest = $hadManifest
        Save-AppSetupTransaction $journal $transaction
    }
    if ($hadManifest) {
        [IO.File]::Replace($stagedManifest, $manifestPath, (Join-Path $workDir "previous-manifest.json"))
    } else {
        [IO.File]::Move($stagedManifest, $manifestPath)
    }
    Write-Utf8File -LiteralPath (Join-Path $appDir ".wgsextract-release-tag") -Value "$installedRef`n"
    if ($sourceReplaced -or $pixiHashBefore) {
        $transaction.Committed = $true
        Save-AppSetupTransaction $journal $transaction
    }

    # Do not touch the previous environment until the new one has committed.
    if ($pixiEnvsDirNew -ne $originalEnvsDir) {
        Remove-SupersededPixiProjects $originalEnvsDir $installDir
    }
    # The runtime an earlier version installed in the workspace is unused now; what it recorded is in the
    # new manifest. Its Pixi environments were never in it (they are in $pixiBaseDir).
    if ($movesLegacyRuntime -and (Test-Path -LiteralPath $legacyRuntime)) {
        Write-Host "Removing the runtime an earlier version installed in the workspace: $legacyRuntime"
        Remove-SupersededPixiProjects $originalEnvsDir $legacyRuntime
        if ($pixiEnvsDirNew -ne $originalEnvsDir) { Remove-SupersededPixiProjects $pixiEnvsDirNew $legacyRuntime }
        try {
            Remove-Item -LiteralPath $legacyRuntime -Recurse -Force -ErrorAction Stop
            $legacyParent = Split-Path -Parent $legacyRuntime
            if (-not (Get-ChildItem -LiteralPath $legacyParent -Force | Select-Object -First 1)) {
                Remove-Item -LiteralPath $legacyParent -Force -ErrorAction SilentlyContinue
            }
        } catch {
            Write-Warning "Could not remove all of ${legacyRuntime}: $($_.Exception.Message). It is no longer used and can be deleted."
        }
    }

    Write-Host "WGS Extract CLI is installed in $installDir"
    exit 0
} finally {
    try {
        if ($canClean) {
            Complete-AppSetupTransaction $journal $appDir
            Remove-DirectoryWithRetry $workDir
        }
    } catch {
        Write-Warning "Could not finish Setup cleanup; recovery state is at ${journal}: $_"
    } finally {
        $lock.Dispose()
    }
}
