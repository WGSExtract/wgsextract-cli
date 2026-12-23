@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Delayed expansion reads "!" in a path as a variable reference, so this would
rem check, use and remove other folders than the ones named.
set "SCRIPT_DIR=%~dp0"
set "WGSE_BOOTSTRAP_SCRIPT=%~f0"
powershell.exe -NoProfile -NonInteractive -Command "foreach ($name in @('SCRIPT_DIR','USERPROFILE','LOCALAPPDATA','PIXI_HOME','PIXI_CACHE_DIR','PIXI_PROJECT_ENVIRONMENT_DIR','WGSEXTRACT_REPO_URL','WGSEXTRACT_REF','WGSEXTRACT_RELEASE_TAG','WGSEXTRACT_ARCHIVE_URL','MSYS2_ROOT')) { if ([Environment]::GetEnvironmentVariable($name) -match '[!]' ) { [Console]::Error.WriteLine('ERROR: Exclamation marks are not supported in ' + $name); exit 1 } }"
if errorlevel 1 exit /b 1

rem WGS Extract CLI installer for Windows. Like install.sh on macOS and Linux,
rem everything comes from Pixi: Python, the CLI and the native Windows builds of
rem samtools, bcftools, htslib, BWA, bwa-mem2, minimap2, fastp and samblaster.

cd /d "%SCRIPT_DIR%" || exit /b 1

set "SKIP_PIXI_INSTALL=0"
set "SKIP_PIXI_BOOTSTRAP=0"
set "SKIP_CHECKS=0"
set "DRY_RUN=0"
set "ALLOW_NONEMPTY_BOOTSTRAP_DIR=0"
set "WGSE_BOOTSTRAP_SHA256="
set "WGSE_SCOPE=user"
set "ENABLE_LONG_PATHS=0"

:parse_args
set "ARG=%~1"
if not defined ARG goto args_done
rem Expand the captured argument only inside this one local scope.
setlocal EnableDelayedExpansion
if /I "!ARG!"=="--help" goto usage
if /I "!ARG!"=="-h" goto usage
if /I "!ARG!"=="/?" goto usage
if /I "!ARG!"=="--archive-sha256" (
    endlocal
    shift
    goto archive_sha256
)
if /I "!ARG!"=="--scope" (
    endlocal
    shift
    goto scope_value
)
if /I "!ARG!"=="--enable-long-paths" (
    endlocal
    set "ENABLE_LONG_PATHS=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--dry-run" (
    endlocal
    set "DRY_RUN=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--skip-pixi-install" (
    endlocal
    set "SKIP_PIXI_INSTALL=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--skip-pixi-bootstrap" (
    endlocal
    set "SKIP_PIXI_BOOTSTRAP=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--skip-checks" (
    endlocal
    set "SKIP_CHECKS=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--allow-nonempty-bootstrap-dir" (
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
        shift
        goto parse_args
    )
)
for %%O in (--msys2-root --bwa-binary-url --bwa-binary-sha256 --minimap2-binary-url --minimap2-binary-sha256 --samblaster-binary-url --samblaster-binary-sha256 --fastp-binary-url --fastp-binary-sha256) do (
    if /I "!ARG!"=="%%O" (
        echo(Ignoring legacy option: !ARG!
        endlocal
        shift
        goto skip_legacy_value
    )
)
if "!ARG:~0,2!"=="--" goto unknown_arg
rem The old installer took the MSYS2 root as a bare argument.
echo(Ignoring legacy MSYS2 root: !ARG!
endlocal
shift
goto parse_args

:skip_legacy_value
set "VALUE=%~1"
if not defined VALUE goto missing_legacy_value
shift
goto parse_args

:archive_sha256
set "WGSE_BOOTSTRAP_SHA256=%~1"
if not defined WGSE_BOOTSTRAP_SHA256 goto missing_checksum
powershell.exe -NoProfile -NonInteractive -Command "if ($env:WGSE_BOOTSTRAP_SHA256 -cnotmatch '\A[0-9A-Fa-f]{64}\z') { exit 2 }"
if errorlevel 1 goto missing_checksum
shift
goto parse_args

:scope_value
set "WGSE_SCOPE=%~1"
if /I "%WGSE_SCOPE%"=="user" goto scope_ok
if /I "%WGSE_SCOPE%"=="machine" goto scope_ok
echo ERROR: --scope takes user or machine.
exit /b 2
:scope_ok
shift
goto parse_args

:args_done
setlocal EnableDelayedExpansion
rem Do not install the x64 environment under Prism while ARM64 is unqualified.
set "WGSE_NATIVE_ARCH=%PROCESSOR_ARCHITECTURE%"
if defined PROCESSOR_ARCHITEW6432 set "WGSE_NATIVE_ARCH=%PROCESSOR_ARCHITEW6432%"
if /I "%WGSE_NATIVE_ARCH%"=="ARM64" (
    echo ERROR: Native Windows ARM64 ^(win-arm64^) is not yet qualified.
    echo Do not use Prism, ARM64EC, WSL or x86 containers as a substitute.
    echo Track native CLI toolchain qualification in issue #2950 and desktop distribution in issue #2951.
    goto fail
)
if /I "%WGSE_SCOPE%"=="machine" call :machine_paths
if errorlevel 1 exit /b 1
if not defined PIXI_CACHE_DIR set "PIXI_CACHE_DIR=%CD%\tmp\pixi-cache\windows"
if not defined PIXI_PROJECT_ENVIRONMENT_DIR set "PIXI_PROJECT_ENVIRONMENT_DIR=%CD%\tmp\pixi-envs\windows"

echo --- WGS Extract CLI: Windows installer ---
echo Repository:        !CD!
echo Pixi cache:        !PIXI_CACHE_DIR!
echo Pixi envs:         !PIXI_PROJECT_ENVIRONMENT_DIR!
if /I "%WGSE_SCOPE%"=="machine" (
    echo Install for:       every user of this computer
    echo Program folder:    !WGSE_MACHINE_CLI!
    echo Shared data:       !WGSE_MACHINE_DATA!
    echo Pixi:              !PIXI_HOME!\bin\pixi.exe
)
echo.

if "%DRY_RUN%"=="1" (
    echo Dry run only; no changes were made.
    exit /b 0
)

if /I "%WGSE_SCOPE%"=="machine" (
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_machine_install.ps1" -Action Prepare -Source "!SCRIPT_DIR:~0,-1!" -InstallDir "!WGSE_MACHINE_CLI!" -DataRoot "!WGSE_MACHINE_DATA!"
    if errorlevel 1 goto fail
    rem Carry on in the program folder: everything below installs there.
    set "SCRIPT_DIR=!WGSE_MACHINE_CLI!\"
    cd /d "!WGSE_MACHINE_CLI!" || goto fail
)
if exist "%SCRIPT_DIR%.wgse-bootstrap" goto bootstrap_required
if exist "%SCRIPT_DIR%pixi.toml" goto bootstrap_done
:bootstrap_required
if not exist "%SCRIPT_DIR%pixi.toml" (
    echo No WGS Extract CLI workspace found next to install_windows.bat.
    echo Bootstrapping WGS Extract CLI source into this directory...
)
call :bootstrap_source
if errorlevel 1 exit /b 1

:bootstrap_done
set "BOOTSTRAP_PREREQ_ARGS="
if "%SKIP_PIXI_BOOTSTRAP%"=="1" set "BOOTSTRAP_PREREQ_ARGS=-SkipPixiInstall"
if /I "%WGSE_SCOPE%"=="machine" set "BOOTSTRAP_PREREQ_ARGS=!BOOTSTRAP_PREREQ_ARGS! -MachineScope"
if exist "!SCRIPT_DIR!scripts\windows_install_layout.ps1" (
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action Record
    if errorlevel 1 goto fail
    echo Ensuring Pixi is installed...
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\bootstrap_windows_prereqs.ps1" -PlainErrors -RecordInstallerLayout !BOOTSTRAP_PREREQ_ARGS!
) else (
    echo Ensuring Pixi is installed...
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\bootstrap_windows_prereqs.ps1" -PlainErrors !BOOTSTRAP_PREREQ_ARGS!
)
if errorlevel 1 exit /b 1

rem Where Pixi is: PIXI_HOME (Pixi's own setting), then Pixi's default, ~\.pixi.
set "WGSE_PIXI_PATH=%USERPROFILE%\.pixi\bin"
if defined PIXI_HOME set "WGSE_PIXI_PATH=%PIXI_HOME%\bin;%USERPROFILE%\.pixi\bin"
if /I "%WGSE_SCOPE%"=="machine" set "WGSE_PIXI_PATH=%PIXI_HOME%\bin"
set "PATH=!WGSE_PIXI_PATH!;!PATH!"
where pixi >nul 2>nul
if errorlevel 1 (
    echo ERROR: Pixi was not found on PATH.
    echo Install Pixi from https://pixi.sh and restart this terminal before rerunning.
    goto fail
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
    if exist "!SCRIPT_DIR!scripts\windows_pixi_install.ps1" (
        powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_pixi_install.ps1"
        if errorlevel 1 goto fail
    ) else (
        rem A standalone launcher can bootstrap an older release without the retry helper.
        pixi install --locked
        if errorlevel 1 goto fail
        pixi install --locked -e gatk
        if errorlevel 1 goto fail
    )
) else (
    echo Skipping Pixi install.
)

if /I "%WGSE_SCOPE%"=="machine" (
    rem Before the checks: with the install record, their state goes to this
    rem user's own data folder, not the program folder.
    set "WGSE_LONG_PATHS_ARG="
    if "%ENABLE_LONG_PATHS%"=="1" set "WGSE_LONG_PATHS_ARG=-EnableLongPaths"
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_machine_install.ps1" -Action Finalize -InstallDir "!WGSE_MACHINE_CLI!" -DataRoot "!WGSE_MACHINE_DATA!" -PixiExe "!PIXI_HOME!\bin\pixi.exe" !WGSE_LONG_PATHS_ARG!
    if errorlevel 1 goto fail
    rem Users can't write the program folder: compile Python's cache now.
    if "%SKIP_PIXI_INSTALL%"=="0" (
        pixi run --no-install --frozen --environment default --manifest-path "!SCRIPT_DIR!pixi.toml" python -m compileall -q "!WGSE_MACHINE_CLI!\src"
        if errorlevel 1 goto fail
    )
) else (
    rem Write a user-scope wgsextract.cmd launcher beside install_windows.bat so
    rem CLI-only Windows installs can run wgsextract from any directory or PATH.
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$q = [char]34; $dir = $env:SCRIPT_DIR; $launcher = @('@echo off', 'setlocal DisableDelayedExpansion', ('set ' + $q + 'WGSE_DIR=%%~dp0' + $q), ('if not defined PIXI_CACHE_DIR set ' + $q + 'PIXI_CACHE_DIR=%%WGSE_DIR%%tmp\pixi-cache\windows' + $q), ('set ' + $q + 'WGSE_PIXI_PATH=%%USERPROFILE%%\.pixi\bin' + $q), ('if defined PIXI_HOME set ' + $q + 'WGSE_PIXI_PATH=%%PIXI_HOME%%\bin;%%USERPROFILE%%\.pixi\bin' + $q), ('set ' + $q + 'PATH=%%WGSE_PIXI_PATH%%;%%PATH%%' + $q), ('pixi run --no-install --frozen --environment default --manifest-path ' + $q + '%%WGSE_DIR%%pixi.toml' + $q + ' wgsextract %%*'), '') -join ([char]13 + [char]10); [IO.File]::WriteAllText((Join-Path $dir 'wgsextract.cmd'), $launcher, (New-Object Text.UTF8Encoding($false)))"
    if errorlevel 1 goto fail
)

if "%SKIP_CHECKS%"=="0" (
    echo Checking the installed tools...
    if not exist "%SCRIPT_DIR%tmp" mkdir "%SCRIPT_DIR%tmp"
    if errorlevel 1 goto fail
    type nul > "%SCRIPT_DIR%tmp\.managed-help-cache"
    if errorlevel 1 goto fail
    pixi run --environment default --manifest-path "%SCRIPT_DIR%pixi.toml" wgsextract help --all --json >nul
    if errorlevel 1 goto fail
    pixi run --environment default --manifest-path "%SCRIPT_DIR%pixi.toml" deps-check
    if errorlevel 1 goto fail
) else (
    echo Skipping final tool checks.
)

echo.
echo Installation complete.
if /I "%WGSE_SCOPE%"=="machine" (
    echo Open a new terminal, then run: wgsextract --help
) else (
    echo Run: .\wgsextract.cmd --help
    echo Or add !SCRIPT_DIR! to PATH and run: wgsextract --help
)
exit /b 0

:machine_paths
rem The machine-wide layout. The current user's own Pixi settings never apply:
rem every user runs what is installed here.
set "WGSE_PROGRAM_FILES=%ProgramW6432%"
if not defined WGSE_PROGRAM_FILES set "WGSE_PROGRAM_FILES=%ProgramFiles%"
if not defined ProgramData (
    echo ERROR: ProgramData is not set.
    goto fail
)
set "WGSE_MACHINE_CLI=%WGSE_PROGRAM_FILES%\WGSExtract\CLI"
set "WGSE_MACHINE_DATA=%ProgramData%\WGSExtract"
set "PIXI_HOME=%WGSE_PROGRAM_FILES%\WGSExtract\pixi"
set "PIXI_CACHE_DIR=%WGSE_MACHINE_DATA%\pixi\cache"
set "PIXI_PROJECT_ENVIRONMENT_DIR=%WGSE_MACHINE_DATA%\pixi\envs"
exit /b 0

:fail
rem Started as "cmd /c install_windows.bat" (as PowerShell and CI start it), an
rem "exit /b 1" inside a ( ) block ends with exit code 0 when more commands
rem follow it in that block. Failures inside blocks come here instead.
exit /b 1

:bootstrap_source
set "WGSE_REPO_URL=!WGSEXTRACT_REPO_URL!"
if not defined WGSE_REPO_URL set "WGSE_REPO_URL=https://github.com/WGSExtract/wgsextract-cli"
set "WGSE_REQUESTED_REF=!WGSEXTRACT_REF!"
if not defined WGSE_REQUESTED_REF set "WGSE_REQUESTED_REF=!WGSEXTRACT_RELEASE_TAG!"
if not defined WGSE_REQUESTED_REF set "WGSE_REQUESTED_REF=latest"
set "WGSE_BOOTSTRAP_ARCHIVE_URL=!WGSEXTRACT_ARCHIVE_URL!"
set "WGSE_BOOTSTRAP_DIR=!SCRIPT_DIR!"
set "WGSE_ALLOW_NONEMPTY_BOOTSTRAP_DIR=%ALLOW_NONEMPTY_BOOTSTRAP_DIR%"
rem The PowerShell payload is part of this standalone file, not the downloaded ZIP.
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$text = [IO.File]::ReadAllText($env:WGSE_BOOTSTRAP_SCRIPT); $payload = $text -split '(?m)^:bootstrap_powershell\r?$', 2; if ($payload.Count -ne 2) { throw 'Missing standalone installer payload.' }; & ([ScriptBlock]::Create($payload[1]))"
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
echo   --skip-checks             Do not run the final wgsextract tools check.
echo   --allow-nonempty-bootstrap-dir
echo                           Allow standalone source bootstrap without overwriting existing files.
echo   --archive-sha256 HASH    Verify the standalone ZIP against a trusted SHA-256 digest.
echo   --scope user^|machine      user (default): install in this folder for you alone.
echo                           machine: install for every user of this computer, from
echo                           an administrator's PowerShell: the CLI in
echo                           %%ProgramFiles%%\WGSExtract\CLI (wgsextract on everyone's PATH),
echo                           its tools and shared reference library in
echo                           %%ProgramData%%\WGSExtract.
echo   --enable-long-paths       With --scope machine: also turn on Windows long paths.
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

:bootstrap_powershell
$ErrorActionPreference = 'Stop'
Write-Host "Bootstrap PowerShell process $PID"

# Published tags before source assets were attached to releases (codeload ZIPs).
$LegacyDigests = @{
    'v0.3.5' = 'f31c55a98978eb49ae0fa325e05549bf3dde5ec050312916ba845baf9f77ffbb'
    'v0.3.7' = 'aaf638f003d7b3dc2e40e183d6ccd99ab6727c6d22ad3c5468bc05fe5350b00d'
    'v0.3.8' = '1fe4e6cb68aeb695198b60053a9b3454076353f50e1f67504c8a76fe99e7e252'
    'v0.3.9' = 'a8998c8fd2b14e5dd0782a3003a1f1f81b4fb065cc6dabcdfa7911529b8d2746'
    'v0.3.10' = '7910de4c0e2805c55a1bd14acc2a8704c36c7e4c285e90ba63fd483e6093c9f2'
    'v0.3.11' = 'd36a4312965e926766cdbdcb4daee2ca544aacdfcfe3650635f2f80a2ce2fba0'
    'v0.3.12' = 'afb1400518cf5eccd3c1873181aeaddf3e0255b5610a69067d7a63608352c47d'
    'v0.3.13' = '81d96b5530563ece13893bd55cf9709c0f535b79e267508bb5c02c320a14a462'
    'v0.4.0' = 'fadea7e229e39a716aebacabde61202f28941011af2cc489fc6d89898f73107f'
    'v0.4.1' = '47022b449b773ad6b30fd6ff1732b4c28a8ad79976778b4aef26c2ae571c010f'
    'v0.4.2' = 'd0ef555a571716a6888db16eb1037e594875fb2e3bff73ffad1af799b2a94e14'
    'v0.4.3' = '173a7edaba837f780a374cb59f0752ebd0235350a4f4e85a17ae8a8d1f595dc0'
    'v0.5.0' = '8c4a600008dcb474ce83b3423d491cccfdda236a63ba5e33f073efd8859322bd'
    'v0.6.0' = '82ebfd757d8e2fffc8b9fd34510a48ab6923a154f6f86e55277dffbb868c38e1'
    'v0.6.1' = '90fe1f8fb5bda34948889d8622344ec6ef4ca656994ae7329bf84cfae77a0d54'
    'v0.6.2' = 'cebf268e5cdc1275296575ce27450834c7c25c65964bc1a9cfd4ec6d589c3f50'
    'v0.6.3' = 'f9ea46b22f52d973e0d41b44fb4a9e53eb4a5c9fa054380af3394092e85d637d'
    'v0.6.4' = '8556816a5a1fcc5514478d931a048b6278de3b35cfafa96f843f177b616d7949'
    'v0.6.5' = 'a17595d208bf4a5dadf543e7fbef9618a7d6083caa17258ce7493383956af66c'
    'v0.6.6' = '303d025a41e7094d678299d1eea7d828cc712a28d67a97b16dc1121f32481bb3'
    'v0.8.5' = '2d1a68dfcafc1bebffae7100a5190abd506a1c602333efc1a1e327555ca96713'
    'v0.8.6' = 'c7d876ef3d6bfa6e1e78be14926eb7a7417c7af6ea5806f72886879f1e828c8b'
    'v0.8.7' = '8a519fa5d16edd1e7541076704be1fcb7a39f47db17497ffb5efa60637a37409'
    'v0.8.8' = '679a7172f7a77ea684ea1538dd5a6a78bb4e3df392c63cb384e618d2c1e44470'
    'v0.8.9' = 'ad839e473bc5261c1534d83ad14aae75531d57a18756c1ba8d22a3eda829d12b'
    'v0.8.10' = '0752ef446bb9c87a887dbc375c252097b5cda95a57830068e91c50b23c9bd018'
    'v0.9.0' = '6efa6b5fc7e6955898db6eac249cb9bbd53c7ac4bf5161c25f66acfe689c5363'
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
        $webRequest.Timeout = 60000
        $webRequest.ReadWriteTimeout = 60000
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
                try { $response.GetResponseStream().CopyTo($file) } finally { $file.Dispose() }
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

function Get-Archive([string]$Destination) {
    $repo = $env:WGSE_REPO_URL.TrimEnd('/') -replace '\.git$', ''
    $ref = $env:WGSE_REQUESTED_REF
    $url = $env:WGSE_BOOTSTRAP_ARCHIVE_URL
    $expected = $env:WGSE_BOOTSTRAP_SHA256
    $releasePattern = '\Av[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?\z'
    if (-not $url) {
        if ($ref -eq 'latest') {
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
        }
        if ($repo -ieq 'https://github.com/WGSExtract/wgsextract-cli' -and $LegacyDigests.ContainsKey($ref)) {
            $url = "https://codeload.github.com/WGSExtract/wgsextract-cli/zip/refs/tags/$ref"
            if (-not $expected) { $expected = $LegacyDigests[$ref] }
        } elseif ($ref -cmatch $releasePattern) {
            $url = "$repo/releases/download/$ref/wgsextract-cli-source.zip"
            if (-not $expected) {
                Write-Host "Downloading trusted source archive SHA-256 from $url.sha256"
                try { $content = Request @{ Uri = "$url.sha256" } }
                catch { throw "Could not download the release source SHA-256: $($_.Exception.Message)" }
                $expected = ([string]$content).TrimEnd("`r", "`n")
                if ($expected -cnotmatch '\A[0-9a-fA-F]{64}\z') { throw 'Invalid release source SHA-256.' }
            }
        } else {
            $url = "$repo/archive/$ref.zip"
        }
    }
    Write-Host "Downloading WGS Extract CLI from $url"
    if (Test-Path -LiteralPath $url -PathType Leaf) {
        Copy-Item -LiteralPath $url -Destination $Destination
    } else {
        Request @{ Uri = $url; OutFile = $Destination } | Out-Null
    }
    # PowerShell 5.1 can inherit a PSModulePath without Get-FileHash from PS7.
    $stream = [IO.File]::OpenRead($Destination)
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $actual = [BitConverter]::ToString($sha256.ComputeHash($stream)).Replace('-', '')
    } finally {
        $sha256.Dispose()
        $stream.Dispose()
    }
    if ($expected -and $actual -ine $expected) {
        throw 'WGS Extract CLI source archive SHA-256 verification failed.'
    }
    return $actual.ToLowerInvariant()
}

function Enable-DurablePublication {
    if ('Wgse.SourcePublication' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Wgse {
    public static class SourcePublication {
        [StructLayout(LayoutKind.Sequential)]
        private struct FileInfo {
            public uint Attributes;
            public System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
            public uint Volume, SizeHigh, SizeLow, NumLinks, IndexHigh, IndexLow;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct FileIdInfo {
            public ulong Volume, Low, High;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern SafeFileHandle CreateFile(string path, uint access, uint share,
            IntPtr security, uint mode, uint flags, IntPtr template);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetFileInformationByHandle(SafeFileHandle file, out FileInfo info);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int infoClass,
            out FileIdInfo info, int size);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool MoveFileEx(string from, string to, uint flags);

        public static string Identity(string path) {
            // Open without following reparse points, and allow opening directories.
            using (var file = CreateFile(path, 0, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero)) {
                FileInfo info;
                if (file.IsInvalid || !GetFileInformationByHandle(file, out info))
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                if ((info.Attributes & 0x400) != 0)
                    throw new InvalidOperationException(
                        "Refusing to publish a reparse point. Use a folder outside synced or redirected paths: " + path);
                FileIdInfo id;
                if (!GetFileInformationByHandleEx(file, 18, out id, Marshal.SizeOf(typeof(FileIdInfo))))
                    throw new Win32Exception(Marshal.GetLastWin32Error(),
                        "Could not read stable file ID. Use a local NTFS or ReFS folder: " + path);
                return String.Format("{0:x16}{1:x16}{2:x16}", id.Volume, id.Low, id.High);
            }
        }

        public static string TreeDigest(string path, bool flush) {
            using (var hash = SHA256.Create())
            using (var sink = new CryptoStream(Stream.Null, hash, CryptoStreamMode.Write))
            using (var writer = new BinaryWriter(sink, Encoding.UTF8, true)) {
                HashNode(path, writer, flush);
                writer.Flush();
                sink.FlushFinalBlock();
                return BitConverter.ToString(hash.Hash).Replace("-", "").ToLowerInvariant();
            }
        }

        private static void HashNode(string path, BinaryWriter writer, bool flush) {
            var attributes = File.GetAttributes(path);
            if ((attributes & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException(
                    "Refusing to publish a reparse point. Use a folder outside synced or redirected paths: " + path);
            bool directory = (attributes & FileAttributes.Directory) != 0;
            writer.Write(directory);
            if (directory) {
                var children = Directory.GetFileSystemEntries(path);
                Array.Sort(children, StringComparer.Ordinal);
                writer.Write(children.Length);
                foreach (var child in children) {
                    writer.Write(Path.GetFileName(child));
                    HashNode(child, writer, flush);
                }
            } else {
                using (var file = new FileStream(path, FileMode.Open,
                        flush ? FileAccess.ReadWrite : FileAccess.Read, FileShare.Read))
                using (var hash = SHA256.Create()) {
                    // Closing an extracted file does not make its bytes durable.
                    if (flush) file.Flush(true);
                    writer.Write(hash.ComputeHash(file));
                }
            }
        }

        public static void Move(string from, string to) {
            // Same-volume rename, with no overwrite or copy fallback.
            if (!MoveFileEx(from, to, 8))
                throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not publish " + to);
        }
    }
}
'@
}

function Clear-Stage {
    $paths = @('archive.zip', 'source', 'payload', 'publication.tmp', 'publication.json', 'published', 'preparing')
    for ($attempt = 1; ; $attempt++) {
        try {
            foreach ($name in $paths) {
                $path = Join-Path $stage $name
                $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
                if ($item) {
                    if ($item.PSIsContainer) { [IO.Directory]::Delete($path, $true) }
                    else { [IO.File]::Delete($path) }
                }
            }
            [IO.Directory]::Delete($stage)
            return
        } catch {
            if ($attempt -ge 3) {
                Write-Warning "Could not remove bootstrap staging directory: $stage"
                return
            }
            Start-Sleep -Milliseconds 250
        }
    }
}

function Assert-PlainStage {
    $item = Get-Item -LiteralPath $stage -Force -ErrorAction SilentlyContinue
    if (-not $item) { return }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to use a reparse point for bootstrap staging. Use a folder outside synced or redirected paths: $stage"
    }
    if (-not $item.PSIsContainer) {
        throw "Refusing to use existing bootstrap path: $stage"
    }
    $children = @(Get-ChildItem -LiteralPath $stage -Force)
    if (-not $children.Count) { return }
    $hasPreparing = Test-Path -LiteralPath $preparing -PathType Leaf
    $hasPublished = Test-Path -LiteralPath $published -PathType Leaf
    if ($hasPreparing -eq $hasPublished) {
        throw "Refusing to use an unrecognized bootstrap stage: $stage"
    }
    foreach ($child in $children) {
        if ($child.Name -notin @('archive.zip', 'source', 'payload', 'publication.tmp', 'publication.json', 'published', 'preparing') -or
            ($child.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing to use unexpected bootstrap path: $($child.FullName)"
        }
    }
}

function New-Publication {
    $archive = Join-Path $stage 'archive.zip'
    $digest = Get-Archive $archive
    $extract = Join-Path $stage 'source'
    # Use .NET's two-argument ZIP API, not an Archive module inherited from pwsh 7.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $extract)
    $sources = @(Get-ChildItem -LiteralPath $extract -Directory)
    if ($sources.Count -ne 1) { throw 'Downloaded archive did not contain exactly one source directory.' }
    $source = $sources[0].FullName
    foreach ($required in @('pixi.toml', 'pixi.lock', 'scripts/bootstrap_windows_prereqs.ps1', 'pyproject.toml', 'src/wgsextract_cli/__init__.py')) {
        if (-not (Test-Path -LiteralPath (Join-Path $source $required) -PathType Leaf)) {
            throw "Bootstrapped source did not include $required."
        }
    }
    $files = @(Get-ChildItem -LiteralPath $source -Force | Where-Object Name -ne 'install_windows.bat' |
        Sort-Object { $_.Name -eq 'pixi.toml' }, Name)
    foreach ($entry in $files) {
        if (Get-Item -LiteralPath (Join-Path $installDir $entry.Name) -Force -ErrorAction SilentlyContinue) {
            throw "Refusing to overwrite an existing bootstrap path: $($entry.Name)"
        }
    }
    $plan = @{
        format = 1
        archiveSha256 = $digest
        request = $request
        entries = @($files | ForEach-Object {
            @{
                name = $_.Name
                id = [Wgse.SourcePublication]::Identity($_.FullName)
                sha256 = [Wgse.SourcePublication]::TreeDigest($_.FullName, $true)
            }
        })
    }
    $pending = Join-Path $stage 'publication.tmp'
    $data = [Text.Encoding]::UTF8.GetBytes(($plan | ConvertTo-Json -Depth 4 -Compress))
    $file = [IO.File]::Open($pending, [IO.FileMode]::CreateNew)
    try { $file.Write($data, 0, $data.Length); $file.Flush($true) } finally { $file.Dispose() }
    [Wgse.SourcePublication]::Move($source, $payload)
    [Wgse.SourcePublication]::Move($pending, $journal)
}

function Complete-Publication {
    Enable-DurablePublication
    $plan = [IO.File]::ReadAllText($journal) | ConvertFrom-Json
    if ($plan.format -ne 1 -or -not $plan.entries -or $plan.entries[-1].name -ne 'pixi.toml' -or
        $plan.archiveSha256 -cnotmatch '\A[0-9a-f]{64}\z') {
        throw "Unrecognized bootstrap publication journal: $journal"
    }
    if ($env:WGSE_BOOTSTRAP_SHA256 -and $plan.archiveSha256 -ine $env:WGSE_BOOTSTRAP_SHA256) {
        throw 'The interrupted source archive does not match the requested SHA-256.'
    }
    foreach ($key in $request.Keys) {
        if ([string]$plan.request.$key -cne [string]$request[$key]) {
            throw 'The interrupted source install used different inputs. Rerun with the original archive or release selection.'
        }
    }
    # Validate identities and tree contents before moving anything else.
    $names = @{}
    $moves = @(foreach ($entry in $plan.entries) {
        $name = $entry.name
        if ($name -isnot [string] -or $name -match '[\\/:*?"<>|\x00-\x1f]|[. ]$' -or
            -not $name -or $name -in @('install_windows.bat', '.wgse-bootstrap') -or
            $entry.id -cnotmatch '\A[0-9a-f]{48}\z' -or $entry.sha256 -cnotmatch '\A[0-9a-f]{64}\z' -or
            $names.ContainsKey($name)) {
            throw "Invalid entry in bootstrap publication journal: $journal"
        }
        $names[$name] = $true
        $from = Join-Path $payload $name
        $to = Join-Path $installDir $name
        $staged = Get-Item -LiteralPath $from -Force -ErrorAction SilentlyContinue
        if ($staged) {
            if ((Get-Item -LiteralPath $to -Force -ErrorAction SilentlyContinue) -or
                [Wgse.SourcePublication]::Identity($from) -ne $entry.id) {
                throw "Refusing to overwrite an existing or changed bootstrap path: $to"
            }
            $path = $from
        } elseif (-not (Get-Item -LiteralPath $to -Force -ErrorAction SilentlyContinue) -or
            [Wgse.SourcePublication]::Identity($to) -ne $entry.id) {
            throw "A previously published bootstrap path is missing or was replaced: $to"
        } else {
            $path = $to
        }
        if ([Wgse.SourcePublication]::TreeDigest($path, $false) -ne $entry.sha256) {
            throw "A staged or published bootstrap path was changed: $path"
        }
        if ($staged) { @{ from = $from; to = $to } }
    })
    foreach ($move in $moves) {
        [Wgse.SourcePublication]::Move($move.from, $move.to)
        Write-Host "Published source: $([IO.Path]::GetFileName($move.to))"
    }
    # Pixi and the CLI may now change the workspace even if a lock delays cleanup.
    [Wgse.SourcePublication]::Move($preparing, $published)
    Clear-Stage
    Write-Host "Bootstrapped WGS Extract CLI into $installDir"
}

$installDir = [IO.Path]::GetFullPath($env:WGSE_BOOTSTRAP_DIR)
if ($installDir -eq [IO.Path]::GetPathRoot($installDir)) { throw 'Refusing to install at a drive root.' }
$installDir = $installDir.TrimEnd([IO.Path]::DirectorySeparatorChar)
$stage = Join-Path $installDir '.wgse-bootstrap'
$preparing = Join-Path $stage 'preparing'
$published = Join-Path $stage 'published'
$payload = Join-Path $stage 'payload'
$journal = Join-Path $stage 'publication.json'
$workspace = Join-Path $installDir 'pixi.toml'
$request = @{
    repository = [string]$env:WGSE_REPO_URL
    ref = [string]$env:WGSE_REQUESTED_REF
    archive = [string]$env:WGSE_BOOTSTRAP_ARCHIVE_URL
}
if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
    Enable-DurablePublication
    $lockKey = [Wgse.SourcePublication]::Identity($installDir)
} else {
    # The PowerShell payload is exercised on other platforms before the
    # Windows-only publication boundary.
    $lockHash = [Security.Cryptography.SHA256]::Create()
    try {
        $lockKey = [BitConverter]::ToString($lockHash.ComputeHash([Text.Encoding]::UTF8.GetBytes($installDir))).Replace('-', '')
    } finally {
        $lockHash.Dispose()
    }
}
$lock = [Threading.Mutex]::new($false, "Global\WGSExtractBootstrap-$lockKey")
try {
    try { $locked = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw "Another standalone installer is already running in $installDir." }
    Assert-PlainStage
    if (Test-Path -LiteralPath $published -PathType Leaf) {
        if (-not (Test-Path -LiteralPath $workspace -PathType Leaf)) {
            throw "The published workspace manifest was removed: $workspace"
        }
        Clear-Stage
        return
    }
    if (Test-Path -LiteralPath $journal -PathType Leaf) {
        Write-Host "Resuming interrupted source publication in $installDir"
        Complete-Publication
        return
    }
    if (Test-Path -LiteralPath $stage) { Clear-Stage }
    if (Test-Path -LiteralPath $workspace -PathType Leaf) { return }
    $existing = @(Get-ChildItem -LiteralPath $installDir -Force | Where-Object Name -notin @('install_windows.bat', 'tmp'))
    if ($existing.Count -gt 0 -and $env:WGSE_ALLOW_NONEMPTY_BOOTSTRAP_DIR -ne '1') {
        throw 'Install directory is not empty. Move install_windows.bat to an empty directory or rerun with --allow-nonempty-bootstrap-dir.'
    }
    [IO.Directory]::CreateDirectory($stage) | Out-Null
    $marker = [IO.File]::Open($preparing, [IO.FileMode]::CreateNew)
    try { $marker.Flush($true) } finally { $marker.Dispose() }
    try {
        New-Publication
    } catch {
        if (-not (Test-Path -LiteralPath $journal)) { Clear-Stage }
        throw
    }
    Complete-Publication
} finally {
    if ($locked) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
