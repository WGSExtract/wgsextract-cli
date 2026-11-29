@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Delayed expansion reads "!" in a path as a variable reference, so this would
rem check, use and remove other folders than the ones named.
set "SCRIPT_DIR=%~dp0"
powershell.exe -NoProfile -NonInteractive -Command "foreach ($name in @('SCRIPT_DIR','USERPROFILE','LOCALAPPDATA','PIXI_HOME','PIXI_CACHE_DIR','PIXI_PROJECT_ENVIRONMENT_DIR','WGSEXTRACT_REPO_URL','WGSEXTRACT_REF','WGSEXTRACT_RELEASE_TAG','WGSEXTRACT_ARCHIVE_URL','MSYS2_ROOT')) { if ([Environment]::GetEnvironmentVariable($name) -match '[!]' ) { [Console]::Error.WriteLine('ERROR: Exclamation marks are not supported in ' + $name); exit 1 } }"
if errorlevel 1 exit /b 1
setlocal EnableDelayedExpansion

rem WGS Extract CLI installer for Windows. Like install.sh on macOS and Linux,
rem everything comes from Pixi: Python, the CLI and the native Windows builds of
rem samtools, bcftools, htslib, BWA, bwa-mem2, minimap2, fastp and samblaster.

cd /d "!SCRIPT_DIR!" || exit /b 1

set "SKIP_PIXI_INSTALL=0"
set "SKIP_PIXI_BOOTSTRAP=0"
set "SKIP_CHECKS=0"
set "DRY_RUN=0"
set "ALLOW_NONEMPTY_BOOTSTRAP_DIR=0"
set "WGSE_BOOTSTRAP_SHA256="

:parse_args
setlocal DisableDelayedExpansion
set "ARG=%~1"
if not defined ARG (
    endlocal
    goto args_done
)
setlocal EnableDelayedExpansion
if /I "!ARG!"=="--help" goto usage
if /I "!ARG!"=="-h" goto usage
if /I "!ARG!"=="/?" goto usage
if /I "!ARG!"=="--archive-sha256" (
    endlocal
    endlocal
    shift
    goto archive_sha256
)
if /I "!ARG!"=="--dry-run" (
    endlocal
    endlocal
    set "DRY_RUN=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--skip-pixi-install" (
    endlocal
    endlocal
    set "SKIP_PIXI_INSTALL=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--skip-pixi-bootstrap" (
    endlocal
    endlocal
    set "SKIP_PIXI_BOOTSTRAP=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--skip-checks" (
    endlocal
    endlocal
    set "SKIP_CHECKS=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--allow-nonempty-bootstrap-dir" (
    endlocal
    endlocal
    set "ALLOW_NONEMPTY_BOOTSTRAP_DIR=1"
    shift
    goto parse_args
)
rem Options of the old MSYS2/pacman installer, which older scripts (and the
rem WGS Extract app) still pass. Its tools now come from Pixi, so these are
rem accepted and ignored.
for %%O in (--skip-msys2-install --skip-pacman-setup --skip-package-install --skip-bwa-build --skip-bwa-download --skip-minimap2-build --skip-minimap2-download --skip-samblaster-build --skip-samblaster-download --skip-fastp-build --skip-fastp-download --force-bwa-build --force-minimap2-build --force-samblaster-build --force-fastp-build) do (
    if /I "!ARG!"=="%%O" (
        echo(Ignoring legacy option: !ARG!
        endlocal
        endlocal
        shift
        goto parse_args
    )
)
for %%O in (--msys2-root --bwa-binary-url --bwa-binary-sha256 --minimap2-binary-url --minimap2-binary-sha256 --samblaster-binary-url --samblaster-binary-sha256 --fastp-binary-url --fastp-binary-sha256) do (
    if /I "!ARG!"=="%%O" (
        echo(Ignoring legacy option: !ARG!
        endlocal
        endlocal
        shift
        goto skip_legacy_value
    )
)
if "!ARG:~0,2!"=="--" goto unknown_arg
rem The old installer took the MSYS2 root as a bare argument.
echo(Ignoring legacy MSYS2 root: !ARG!
endlocal
endlocal
shift
goto parse_args

:skip_legacy_value
setlocal DisableDelayedExpansion
set "VALUE=%~1"
if not defined VALUE goto missing_legacy_value
endlocal
shift
goto parse_args

:archive_sha256
setlocal DisableDelayedExpansion
set "WGSE_BOOTSTRAP_SHA256=%~1"
if not defined WGSE_BOOTSTRAP_SHA256 goto missing_checksum
powershell.exe -NoProfile -NonInteractive -Command "if ($env:WGSE_BOOTSTRAP_SHA256 -notmatch '\A[0-9a-f]{64}\z') { exit 2 }"
if errorlevel 1 goto missing_checksum
setlocal EnableDelayedExpansion
shift
goto parse_args

:args_done
rem Do not install the x64 environment under Prism while ARM64 is unqualified.
set "WGSE_NATIVE_ARCH=%PROCESSOR_ARCHITECTURE%"
if defined PROCESSOR_ARCHITEW6432 set "WGSE_NATIVE_ARCH=%PROCESSOR_ARCHITEW6432%"
if /I "%WGSE_NATIVE_ARCH%"=="ARM64" (
    echo ERROR: Native Windows ARM64 ^(win-arm64^) is not yet qualified.
    echo Do not use Prism, ARM64EC, WSL or x86 containers as a substitute.
    echo Track native toolchain qualification in issue #236.
    exit /b 1
)
if not defined PIXI_CACHE_DIR set "PIXI_CACHE_DIR=%CD%\tmp\pixi-cache\windows"
if not defined PIXI_PROJECT_ENVIRONMENT_DIR set "PIXI_PROJECT_ENVIRONMENT_DIR=%CD%\tmp\pixi-envs\windows"

echo --- WGS Extract CLI: Windows installer ---
echo Repository:        !CD!
echo Pixi cache:        !PIXI_CACHE_DIR!
echo Pixi envs:         !PIXI_PROJECT_ENVIRONMENT_DIR!
echo.

if "%DRY_RUN%"=="1" (
    echo Dry run only; no changes were made.
    exit /b 0
)

if not exist "%SCRIPT_DIR%pixi.toml" (
    echo No WGS Extract CLI workspace found next to install_windows.bat.
    echo Bootstrapping WGS Extract CLI source into this directory...
    call :bootstrap_source
    if errorlevel 1 exit /b 1
)

set "BOOTSTRAP_PREREQ_ARGS="
if "%SKIP_PIXI_BOOTSTRAP%"=="1" set "BOOTSTRAP_PREREQ_ARGS=-SkipPixiInstall"
if exist "!SCRIPT_DIR!scripts\windows_install_layout.ps1" (
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action Record
    if errorlevel 1 exit /b 1
    set "BOOTSTRAP_PREREQ_ARGS=!BOOTSTRAP_PREREQ_ARGS! -RecordInstallerLayout"
)
echo Ensuring Pixi is installed...
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\bootstrap_windows_prereqs.ps1" -PlainErrors !BOOTSTRAP_PREREQ_ARGS!
if errorlevel 1 exit /b 1

rem Where Pixi is: PIXI_HOME (Pixi's own setting), then Pixi's default, ~\.pixi.
set "WGSE_PIXI_PATH=%USERPROFILE%\.pixi\bin"
if defined PIXI_HOME set "WGSE_PIXI_PATH=%PIXI_HOME%\bin;%USERPROFILE%\.pixi\bin"
set "PATH=!WGSE_PIXI_PATH!;!PATH!"
where pixi >nul 2>nul
if errorlevel 1 (
    echo ERROR: Pixi was not found on PATH.
    echo Install Pixi from https://pixi.sh and restart this terminal before rerunning.
    exit /b 1
)

if not exist "%PIXI_CACHE_DIR%" mkdir "%PIXI_CACHE_DIR%"
if errorlevel 1 exit /b 1
if not exist "%PIXI_PROJECT_ENVIRONMENT_DIR%" mkdir "%PIXI_PROJECT_ENVIRONMENT_DIR%"
if errorlevel 1 exit /b 1

echo Configuring local Pixi environment layout...
rem Store the explicit path: "true" would follow PIXI_CACHE_DIR, which is only set
rem for this session, so a later "pixi run" from a new terminal would build a
rem second copy of the environments under the default cache.
pixi config set --local detached-environments "%PIXI_PROJECT_ENVIRONMENT_DIR%"
if errorlevel 1 exit /b 1

if "%SKIP_PIXI_INSTALL%"=="0" (
    echo Installing the WGS Extract CLI and native GATK Pixi environments...
    pixi install --locked
    if errorlevel 1 exit /b 1
    pixi install --locked -e gatk
    if errorlevel 1 exit /b 1
) else (
    echo Skipping Pixi install.
)

if "%SKIP_CHECKS%"=="0" (
    echo Checking the installed tools...
    if not exist "%SCRIPT_DIR%tmp" mkdir "%SCRIPT_DIR%tmp"
    if errorlevel 1 exit /b 1
    type nul > "%SCRIPT_DIR%tmp\.managed-help-cache"
    if errorlevel 1 exit /b 1
    pixi run wgsextract help --all --json >nul
    if errorlevel 1 exit /b 1
    pixi run wgsextract deps check
    if errorlevel 1 exit /b 1
) else (
    echo Skipping final tool checks.
)

echo.
echo Installation complete.
echo Run: pixi run wgsextract --help
exit /b 0

:bootstrap_source
set "WGSE_REPO_URL=!WGSEXTRACT_REPO_URL!"
if not defined WGSE_REPO_URL set "WGSE_REPO_URL=https://github.com/WGSExtract/wgsextract-cli"
set "WGSE_REQUESTED_REF=!WGSEXTRACT_REF!"
if not defined WGSE_REQUESTED_REF set "WGSE_REQUESTED_REF=!WGSEXTRACT_RELEASE_TAG!"
if not defined WGSE_REQUESTED_REF set "WGSE_REQUESTED_REF=latest"
set "WGSE_BOOTSTRAP_ARCHIVE_URL=!WGSEXTRACT_ARCHIVE_URL!"
set "WGSE_BOOTSTRAP_DIR=!SCRIPT_DIR!"
set "WGSE_ALLOW_NONEMPTY_BOOTSTRAP_DIR=%ALLOW_NONEMPTY_BOOTSTRAP_DIR%"
rem Use .NET's two-argument ZIP API, not an Archive module inherited from pwsh 7.
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command ^
 "$ErrorActionPreference = 'Stop';" ^
 "function Request([hashtable]$Options) { for ($attempt = 1; ; $attempt++) { try { return (Invoke-WebRequest @Options -UseBasicParsing -TimeoutSec 60 -UserAgent 'wgsextract-cli-installer') } catch { if ($attempt -ge 3) { throw }; Start-Sleep -Seconds $attempt } } };" ^
 "$repoUrl = $env:WGSE_REPO_URL.TrimEnd('/') -replace '\.git$', ''; $requestedRef = $env:WGSE_REQUESTED_REF; $archiveUrl = $env:WGSE_BOOTSTRAP_ARCHIVE_URL; $installDir = $env:WGSE_BOOTSTRAP_DIR;" ^
 "$existing = @(Get-ChildItem -LiteralPath $installDir -Force | Where-Object { $_.Name -notin @('install_windows.bat', 'tmp') });" ^
 "if ($existing.Count -gt 0 -and $env:WGSE_ALLOW_NONEMPTY_BOOTSTRAP_DIR -ne '1') { throw 'Install directory is not empty. Move install_windows.bat to an empty directory or rerun with --allow-nonempty-bootstrap-dir.' };" ^
 "if (-not $archiveUrl) { if ($requestedRef -eq 'latest') { $response = Request @{ Uri = ($repoUrl + '/releases/latest'); Method = 'Head' }; $final = $response.BaseResponse.ResponseUri.AbsoluteUri; if (-not $final.StartsWith($repoUrl + '/releases/tag/', [StringComparison]::OrdinalIgnoreCase)) { throw 'Could not determine latest release tag.' }; $requestedRef = $final.Substring(($repoUrl + '/releases/tag/').Length) }; $archiveUrl = $repoUrl + '/archive/' + $requestedRef + '.zip' };" ^
 "Write-Host ('Downloading WGS Extract CLI from ' + $archiveUrl);" ^
 "$stage = (New-Item -ItemType Directory -Path (Join-Path $installDir ('.wgse-bootstrap-' + [guid]::NewGuid().ToString('N')))).FullName; $published = @();" ^
 "try { $archive = Join-Path $stage 'wgsextract-cli.zip'; if (Test-Path -LiteralPath $archiveUrl -PathType Leaf) { Copy-Item -LiteralPath $archiveUrl -Destination $archive } else { Request @{ Uri = $archiveUrl; OutFile = $archive } | Out-Null };" ^
 "if ($env:WGSE_BOOTSTRAP_SHA256) { $stream = [IO.File]::OpenRead($archive); $sha = [Security.Cryptography.SHA256]::Create(); try { $digest = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') } finally { $sha.Dispose(); $stream.Dispose() }; if ($digest -ine $env:WGSE_BOOTSTRAP_SHA256) { throw 'WGS Extract CLI source archive SHA-256 verification failed.' } };" ^
 "$extractDir = Join-Path $stage 'source'; Add-Type -AssemblyName System.IO.Compression.FileSystem; [IO.Compression.ZipFile]::ExtractToDirectory($archive, $extractDir);" ^
 "$sources = @(Get-ChildItem -LiteralPath $extractDir -Directory); if ($sources.Count -ne 1) { throw 'Downloaded archive did not contain exactly one source directory.' }; $source = $sources[0].FullName;" ^
 "foreach ($required in @('pixi.toml', 'pixi.lock', 'scripts/bootstrap_windows_prereqs.ps1', 'pyproject.toml', 'src/wgsextract_cli/__init__.py')) { if (-not (Test-Path -LiteralPath (Join-Path $source $required) -PathType Leaf)) { throw ('Bootstrapped source did not include ' + $required + '.') } };" ^
 "$entries = @(Get-ChildItem -LiteralPath $source -Force | Where-Object { $_.Name -ne 'install_windows.bat' } | Sort-Object { $_.Name -eq 'pixi.toml' });" ^
 "foreach ($entry in $entries) { if (Get-Item -LiteralPath (Join-Path $installDir $entry.Name) -Force -ErrorAction SilentlyContinue) { throw ('Refusing to overwrite an existing bootstrap path: ' + $entry.Name) } };" ^
 "foreach ($entry in $entries) { $destination = Join-Path $installDir $entry.Name; if ($entry.PSIsContainer) { [IO.Directory]::Move($entry.FullName, $destination) } else { [IO.File]::Move($entry.FullName, $destination) }; $published += @{ Entry = $entry; Destination = $destination } }" ^
 "} catch { foreach ($item in $published) { if ($item.Entry.PSIsContainer) { [IO.Directory]::Move($item.Destination, $item.Entry.FullName) } else { [IO.File]::Move($item.Destination, $item.Entry.FullName) } }; throw }" ^
 "finally { for ($attempt = 1; $attempt -le 3; $attempt++) { try { Remove-Item -LiteralPath $stage -Recurse -Force; break } catch { if ($attempt -eq 3) { Write-Warning ('Could not remove bootstrap staging directory: ' + $stage) } else { Start-Sleep -Milliseconds 250 } } } }; Write-Host ('Bootstrapped WGS Extract CLI into ' + $installDir);"
if errorlevel 1 exit /b 1
exit /b 0

:usage
echo WGS Extract CLI Windows installer: installs Pixi if needed, then the CLI
echo and its native Windows tools into this folder's Pixi environment.
echo.
echo Usage:
echo   install_windows.bat [options]
echo.
echo Options:
echo   --skip-pixi-install       Do not run pixi install.
echo   --skip-pixi-bootstrap     Do not install Pixi if it is missing.
echo   --skip-checks             Do not run the final wgsextract deps check.
echo   --allow-nonempty-bootstrap-dir
echo                           Allow standalone source bootstrap without overwriting existing files.
echo   --archive-sha256 HASH    Verify the standalone ZIP against a trusted SHA-256 digest.
echo   --dry-run                 Print resolved paths and exit without changing anything.
echo   --help                    Show this help.
echo.
echo The old installer's MSYS2, pacman and tool-download options (--msys2-root,
echo --skip-msys2-install, --bwa-binary-url, ...) are accepted and ignored.
echo.
echo Standalone bootstrap environment variables:
echo   WGSEXTRACT_RELEASE_TAG    Release tag to download when this file is run alone. Defaults to latest.
echo   WGSEXTRACT_REF            Git ref to download when this file is run alone.
echo   WGSEXTRACT_ARCHIVE_URL    ZIP archive URL or local path to download/extract.
echo   WGSEXTRACT_PIXI_INSTALL_URL    Pixi executable URL or local path.
echo   WGSEXTRACT_PIXI_INSTALL_SHA256 Override trusted SHA-256 for a custom Pixi executable.
exit /b 0

:missing_legacy_value
echo ERROR: The legacy installer option requires a value.
exit /b 2

:missing_checksum
echo ERROR: --archive-sha256 requires a trusted 64-digit hexadecimal digest.
exit /b 2

:unknown_arg
echo(ERROR: Unknown option: !ARG!
echo Run install_windows.bat --help for usage.
exit /b 2
