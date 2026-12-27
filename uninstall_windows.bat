@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Delayed expansion reads "!" in a path as a variable reference, so this would
rem check and remove other folders than the ones named.
set "SCRIPT_DIR=%~dp0"
powershell.exe -NoProfile -NonInteractive -Command "foreach ($name in @('SCRIPT_DIR','USERPROFILE','LOCALAPPDATA','APPDATA','PIXI_HOME','PIXI_CACHE_DIR','PIXI_PROJECT_ENVIRONMENT_DIR','MSYS2_ROOT')) { if ([Environment]::GetEnvironmentVariable($name) -match '[!]') { [Console]::Error.WriteLine('ERROR: Exclamation marks are not supported in ' + $name); exit 1 } }"
if errorlevel 1 exit /b 1

cd /d "%SCRIPT_DIR%" || exit /b 1

set "ASSUME_YES=0"
set "DRY_RUN=0"
set "KEEP_CONFIG=0"
set "REMOVE_CONFIG=0"
set "KEEP_PIXI_ENVS=0"
set "REMOVE_PIXI_CACHE=1"
set "REMOVE_PIXI=0"
set "REMOVE_MSYS2=0"
set "REQUESTED_PREREQ_REMOVAL=0"
set "WGSE_MSYS2_ROOT="
set "WGSE_SCOPE="
set "REMOVE_SHARED_DATA=0"

:parse_args
set "ARG=%~1"
if not defined ARG goto args_done
rem Expand the captured argument only inside this one local scope.
setlocal EnableDelayedExpansion
if /I "!ARG!"=="--help" goto usage
if /I "!ARG!"=="-h" goto usage
if /I "!ARG!"=="/?" goto usage
if /I "!ARG!"=="--yes" (
    endlocal
    set "ASSUME_YES=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="-y" (
    endlocal
    set "ASSUME_YES=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--dry-run" (
    endlocal
    set "DRY_RUN=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--scope" (
    endlocal
    shift
    goto scope_value
)
if /I "!ARG!"=="--remove-shared-data" (
    endlocal
    set "REMOVE_SHARED_DATA=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--keep-config" (
    endlocal
    set "KEEP_CONFIG=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--remove-config" (
    endlocal
    set "REMOVE_CONFIG=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--keep-pixi-envs" (
    endlocal
    set "KEEP_PIXI_ENVS=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--keep-pixi-cache" (
    endlocal
    set "REMOVE_PIXI_CACHE=0"
    shift
    goto parse_args
)
if /I "!ARG!"=="--remove-prerequisites" (
    endlocal
    set "REMOVE_PIXI=1"
    set "REQUESTED_PREREQ_REMOVAL=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--remove-pixi" (
    endlocal
    set "REMOVE_PIXI=1"
    set "REQUESTED_PREREQ_REMOVAL=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--remove-msys2" (
    endlocal
    set "REMOVE_MSYS2=1"
    set "REQUESTED_PREREQ_REMOVAL=1"
    shift
    goto parse_args
)
if /I "!ARG!"=="--msys2-root" (
    endlocal
    shift
    goto parse_msys2_root
)
goto unknown_arg

:parse_msys2_root
set "WGSE_MSYS2_ROOT=%~1"
if not defined WGSE_MSYS2_ROOT goto missing_msys2_root
setlocal EnableDelayedExpansion
for %%O in (--help -h /? --yes -y --dry-run --keep-config --remove-config --keep-pixi-envs --keep-pixi-cache --remove-prerequisites --remove-pixi --remove-msys2 --msys2-root) do (
    if /I "!WGSE_MSYS2_ROOT!"=="%%O" goto missing_msys2_root
)
endlocal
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
rem Run from a machine-wide install's own folder, it removes that install.
if not defined WGSE_SCOPE if exist "!SCRIPT_DIR!install.toml" (
    findstr /l /c:"scope = \"machine\"" "!SCRIPT_DIR!install.toml" >nul && set "WGSE_SCOPE=machine"
)
if /I "!WGSE_SCOPE!"=="machine" goto machine_uninstall
if not defined WGSE_MSYS2_ROOT set "WGSE_MSYS2_ROOT=!MSYS2_ROOT!"
if not defined WGSE_MSYS2_ROOT set "WGSE_MSYS2_ROOT=C:\msys64"
rem Pixi's own PIXI_HOME setting, where install_windows.bat installs it, else ~\.pixi.
if not defined PIXI_HOME if defined USERPROFILE set "PIXI_HOME=!USERPROFILE!\.pixi"
set "PIXI_DEFAULT_CACHE="
if defined LOCALAPPDATA set "PIXI_DEFAULT_CACHE=!LOCALAPPDATA!\rattler\cache"
set "LEGACY_CONFIG_FILE="
if defined APPDATA set "LEGACY_CONFIG_FILE=!APPDATA!\wgsextract\wgsextract\config.toml"
set "CONFIG_FILE=!LEGACY_CONFIG_FILE!"
if defined LOCALAPPDATA set "CONFIG_FILE=!LOCALAPPDATA!\theontho\wgsextract\config.toml"
set "USERS_WORKSPACE="
if defined USERPROFILE set "USERS_WORKSPACE=!USERPROFILE!\wgs-extract"

echo --- WGS Extract CLI: Windows uninstaller ---
echo Repository:        !CD!
echo Pixi envs and cache: from the saved install layout
echo Config file:       !CONFIG_FILE!
echo Legacy config:     !LEGACY_CONFIG_FILE!
echo Users workspace config: !USERS_WORKSPACE!\config.toml
echo Pixi install:      !PIXI_HOME!
echo Pixi default cache: !PIXI_DEFAULT_CACHE!
echo Cached data:       this install's, in %%USERPROFILE%%\.cache\wgsextract or %%XDG_CACHE_HOME%%
if "%REMOVE_MSYS2%"=="1" echo MSYS2 root:        !WGSE_MSYS2_ROOT!
echo.
echo This removes local project Pixi environments and cached models and annotation
echo data that no other install uses, and clears old runtime settings.
echo Pixi is removed only if explicitly requested or confirmed below.
echo.

if "%DRY_RUN%"=="1" (
    echo Dry run only; no changes were made.
    exit /b 0
)

if "%ASSUME_YES%"=="0" (
    set /p "CONFIRM=Continue? [y/N] "
    if /I not "!CONFIRM!"=="y" (
        echo Uninstall cancelled.
        exit /b 0
    )
    if "%REQUESTED_PREREQ_REMOVAL%"=="0" (
        set /p "CONFIRM_PREREQS=Also remove Pixi from this machine? [y/N] "
        if /I "!CONFIRM_PREREQS!"=="y" set "REMOVE_PIXI=1"
    )
)

if "%REMOVE_CONFIG%"=="1" (
    if defined USERS_WORKSPACE powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\remove_users_workspace_config.ps1" -Workspace "!USERS_WORKSPACE!" -RemoveConfig
    if errorlevel 1 goto fail
    set "TARGET_CONFIG=!CONFIG_FILE!"
    call :remove_config_file
    if errorlevel 1 goto fail
    set "TARGET_CONFIG=!LEGACY_CONFIG_FILE!"
    call :remove_config_file
    if errorlevel 1 goto fail
) else if "%KEEP_CONFIG%"=="0" (
    set "TARGET_CONFIG=!CONFIG_FILE!"
    call :clear_legacy_runtime_config
    if errorlevel 1 goto fail
    if /I not "!LEGACY_CONFIG_FILE!"=="!CONFIG_FILE!" (
        set "TARGET_CONFIG=!LEGACY_CONFIG_FILE!"
        call :clear_legacy_runtime_config
        if errorlevel 1 goto fail
    )
) else (
    echo Keeping WGS Extract config unchanged.
)

rem A failure here keeps the cached data's record, and the rest can still go.
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action RemoveCaches
if errorlevel 1 echo WARNING: Some cached data was kept; see the message above.

set "LAYOUT_FLAGS="
if "!KEEP_PIXI_ENVS!"=="1" set "LAYOUT_FLAGS=-KeepEnvironments"
if "!REMOVE_PIXI_CACHE!"=="0" set "LAYOUT_FLAGS=!LAYOUT_FLAGS! -KeepCache"
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action RemoveProject !LAYOUT_FLAGS!
if errorlevel 1 exit /b 1

if exist "!SCRIPT_DIR!wgsextract.cmd" (
    set "TARGET_PATH=!SCRIPT_DIR!wgsextract.cmd"
    call :validate_path
    if errorlevel 1 goto fail
    del /q "!TARGET_PATH!"
    if exist "!TARGET_PATH!" goto fail
)

if exist "!SCRIPT_DIR!tmp\.managed-help-cache" (
    set "TARGET_DIR=!SCRIPT_DIR!tmp\cache\cli"
    call :remove_dir
    if errorlevel 1 goto fail
    set "TARGET_PATH=!SCRIPT_DIR!tmp\.managed-help-cache"
    call :validate_path
    if errorlevel 1 goto fail
    del /q "!TARGET_PATH!"
    if exist "!TARGET_PATH!" goto fail
)

if "%REMOVE_PIXI%"=="1" (
    powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action RemovePixi !LAYOUT_FLAGS!
    if errorlevel 1 goto fail
) else (
    echo Keeping Pixi install.
)

rem Legacy: earlier WGS Extract installers installed MSYS2 (by default at
rem C:\msys64) for their tools. Only an explicit --remove-msys2 removes it, since
rem the MSYS2 there may be the user's own.
if "%REMOVE_MSYS2%"=="1" (
    set "TARGET_PATH=!WGSE_MSYS2_ROOT!"
    call :validate_path
    if errorlevel 1 goto fail
    call :validate_msys2_root
    if errorlevel 1 goto fail
    call :stop_msys2_processes
    set "TARGET_DIR=!WGSE_MSYS2_ROOT!"
    call :remove_dir
    if errorlevel 1 goto fail
)

echo.
echo Uninstall complete.
exit /b 0

:machine_uninstall
set "WGSE_PROGRAM_FILES=%ProgramW6432%"
if not defined WGSE_PROGRAM_FILES set "WGSE_PROGRAM_FILES=%ProgramFiles%"
if not defined ProgramData (
    echo ERROR: ProgramData is not set.
    goto fail
)
set "WGSE_MACHINE_CLI=!WGSE_PROGRAM_FILES!\WGSExtract\CLI"
set "WGSE_MACHINE_DATA=!ProgramData!\WGSExtract"
set "WGSE_MACHINE_SCRIPT=!WGSE_MACHINE_CLI!\scripts\windows_machine_install.ps1"
if not exist "!WGSE_MACHINE_SCRIPT!" set "WGSE_MACHINE_SCRIPT=!SCRIPT_DIR!scripts\windows_machine_install.ps1"
set "WGSE_MACHINE_ARGS="
if "%REMOVE_CONFIG%"=="1" set "WGSE_MACHINE_ARGS=-RemoveConfig"
if "%REMOVE_SHARED_DATA%"=="1" set "WGSE_MACHINE_ARGS=!WGSE_MACHINE_ARGS! -RemoveSharedData"

echo --- WGS Extract CLI: Windows uninstaller ---
echo Install for:       every user of this computer
echo Program folder:    !WGSE_MACHINE_CLI!
echo Pixi:              !WGSE_PROGRAM_FILES!\WGSExtract\pixi
echo Pixi envs, cache:  !WGSE_MACHINE_DATA!\pixi
echo Jar tools:         !WGSE_MACHINE_DATA!\jartools
if "%REMOVE_CONFIG%"=="1" (
    echo Machine config:    !WGSE_MACHINE_DATA!\config.toml ^(removed^)
) else (
    echo Machine config:    !WGSE_MACHINE_DATA!\config.toml ^(kept^)
)
if "%REMOVE_SHARED_DATA%"=="1" (
    echo Shared references: !WGSE_MACHINE_DATA!\reference, \genomes ^(removed^)
) else (
    echo Shared references: !WGSE_MACHINE_DATA!\reference, \genomes ^(kept^)
)
echo.
echo Each user's own settings, My Genomes, run records and cached data
echo ^(.cache\wgsextract in the user's folder^) are left in place.
echo.
if "%DRY_RUN%"=="1" (
    echo Dry run only; no changes were made.
    exit /b 0
)
if "%ASSUME_YES%"=="0" (
    set /p "CONFIRM=Continue? [y/N] "
    if /I not "!CONFIRM!"=="y" (
        echo Uninstall cancelled.
        exit /b 0
    )
)
rem Run from the program folder, this file is gone once the uninstall has removed
rem that folder, and cmd reads a script again after each line or block it runs.
rem "(goto)" ends this script first, so cmd never comes back to it; the rest of
rem the line, expanded as it is read, still runs. The folder can't be removed
rem while it is this window's current folder either.
(goto) 2>nul & cd /d "%SystemRoot%" & (powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%WGSE_MACHINE_SCRIPT%" -Action Uninstall -InstallDir "%WGSE_MACHINE_CLI%" -DataRoot "%WGSE_MACHINE_DATA%" %WGSE_MACHINE_ARGS%) && (echo.& echo Uninstall complete. Open a new terminal: wgsextract is no longer on PATH.& cmd /d /c exit 0) || cmd /d /c exit 1

:fail
rem Started as "cmd /c uninstall_windows.bat" (as PowerShell and CI start it), an
rem "exit /b 1" inside a ( ) block ends with exit code 0 when more commands
rem follow it in that block. Failures inside blocks come here instead.
exit /b 1

:clear_legacy_runtime_config
rem Settings of the old WSL/MSYS2 tool runtimes, which earlier installers wrote.
if not defined TARGET_CONFIG exit /b 0
set "TARGET_PATH=!TARGET_CONFIG!"
call :validate_path
if errorlevel 1 exit /b 1
if not exist "!TARGET_CONFIG!" (
    echo Config file not found; nothing to clear: !TARGET_CONFIG!
    exit /b 0
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; $configPath = $env:TARGET_CONFIG; $pattern = '^\s*(tool_runtime|runtime|runtime_directory|runtime_dir|pacman_ucrt64_bin|pacman_bin)\s*='; $original = @(Get-Content -LiteralPath $configPath); $lines = @($original | Where-Object { $_ -notmatch $pattern }); if ($lines.Count -eq $original.Count) { exit 0 }; if (-not ($lines -match '\S')) { Remove-Item -LiteralPath $configPath; exit 0 }; $tempPath = $configPath + '.wgse-' + [guid]::NewGuid().ToString('N'); try { [IO.File]::WriteAllLines($tempPath, [string[]]$lines, (New-Object System.Text.UTF8Encoding($false))); [IO.File]::Replace($tempPath, $configPath, $null) } finally { Remove-Item -LiteralPath $tempPath -ErrorAction SilentlyContinue }"
if errorlevel 1 exit /b 1
exit /b 0

:remove_config_file
if not defined TARGET_CONFIG exit /b 0
set "TARGET_PATH=!TARGET_CONFIG!"
call :validate_path
if errorlevel 1 exit /b 1
if not exist "!TARGET_CONFIG!" exit /b 0
if exist "!TARGET_CONFIG!\NUL" (
    echo ERROR: Refusing to remove a directory named config.toml: !TARGET_CONFIG!
    goto fail
)
echo Removing config: !TARGET_CONFIG!
del /f /q "!TARGET_CONFIG!"
if exist "!TARGET_CONFIG!" (
    echo ERROR: Could not remove !TARGET_CONFIG!
    goto fail
)
rem Its folders, if nothing else is in them: ...\wgsextract and the vendor folder.
for %%P in ("!TARGET_CONFIG!\..") do rmdir "%%~fP" 2>nul
for %%P in ("!TARGET_CONFIG!\..\..") do rmdir "%%~fP" 2>nul
exit /b 0

:remove_dir
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action RemoveTree
exit /b !errorlevel!

:validate_path
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "!SCRIPT_DIR!scripts\windows_install_layout.ps1" -Action ValidatePath
exit /b !errorlevel!

:validate_msys2_root
if not defined WGSE_MSYS2_ROOT (
    echo ERROR: MSYS2 root is empty; refusing to remove it.
    goto fail
)
set "WGSE_TARGET_MSYS2_ROOT=!WGSE_MSYS2_ROOT!"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$root = [System.IO.Path]::GetFullPath($env:WGSE_TARGET_MSYS2_ROOT).TrimEnd('\'); $driveRoot = [System.IO.Path]::GetPathRoot($root).TrimEnd('\'); $programFilesX86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)'); $blocked = @($driveRoot, $env:SystemRoot, $env:USERPROFILE, $env:ProgramFiles, $programFilesX86); foreach ($item in $blocked) { if ($item -and $root -ieq ([System.IO.Path]::GetFullPath($item).TrimEnd('\'))) { throw ('Refusing to remove protected directory: ' + $root) } }; $pacman = Join-Path $root 'usr\bin\pacman.exe'; $bash = Join-Path $root 'usr\bin\bash.exe'; if (-not ((Test-Path -LiteralPath $pacman) -and (Test-Path -LiteralPath $bash))) { throw ('Refusing to remove MSYS2 root without expected usr\bin\pacman.exe and usr\bin\bash.exe markers: ' + $root) }"
if errorlevel 1 exit /b 1
exit /b 0

:stop_msys2_processes
rem Background MSYS2 programs (e.g. pacman's gpg-agent) lock its DLLs.
set "WGSE_STOP_ROOT=!WGSE_MSYS2_ROOT!"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$root = [System.IO.Path]::GetFullPath($env:WGSE_STOP_ROOT).TrimEnd('\') + '\'; Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { Write-Host ('Stopping ' + $_.Path); Stop-Process -Id $_.Id -Force; $_.WaitForExit(10000) | Out-Null }"
exit /b 0

:usage
echo WGS Extract CLI Windows uninstaller, for install_windows.bat installs.
echo.
echo Usage:
echo   uninstall_windows.bat [options]
echo.
echo Options:
echo   --yes, -y             Do not prompt for confirmation.
echo   --keep-config         Leave WGS Extract config.toml unchanged.
echo   --remove-config       Delete WGS Extract config.toml, including your other settings.
echo   --keep-pixi-envs      Leave local Pixi environments in place.
echo   --keep-pixi-cache     Leave the local Windows Pixi cache in place.
echo   --remove-prerequisites Remove the Pixi install used by the Windows installer.
echo   --remove-pixi         Remove Pixi installed by this script; keep shared directories and PATH entries.
echo   --remove-msys2        Legacy: remove the MSYS2 that earlier installers set up.
echo   --scope user^|machine  machine: remove the install for every user (install_windows.bat
echo                         --scope machine), from an administrator's PowerShell. Chosen
echo                         automatically when run from that install's folder.
echo   --remove-shared-data  With --scope machine: also delete the shared reference library.
echo   --msys2-root PATH     MSYS2 root for --remove-msys2. Defaults to %%MSYS2_ROOT%% or C:\msys64.
echo   --dry-run             Print resolved paths and exit without changing anything.
echo   --help                Show this help.
exit /b 0

:missing_msys2_root
echo ERROR: --msys2-root requires a path.
exit /b 2

:unknown_arg
echo(ERROR: Unknown option: !ARG!
echo Run uninstall_windows.bat --help for usage.
exit /b 2
