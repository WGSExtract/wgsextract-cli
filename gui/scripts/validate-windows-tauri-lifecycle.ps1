param(
    [string]$InstallerPath = "",
    # Which install Tauri's NSIS installer (installMode "both") makes: AllUsers, an administrator's default,
    # in %ProgramFiles%; CurrentUser in the user's own folder. Each user's data is in their AppData either way.
    [ValidateSet("AllUsers", "CurrentUser")]
    [string]$InstallScope = "AllUsers",
    # AllUsers only: first install the last 0.14 release, the last to install for the current user only, and run
    # its setup, then check that an install for every user replaces that copy and keeps the user's setup and data.
    [switch]$ReplaceCurrentUserInstall,
    [string]$WorkspaceDirectory = "$HOME\wgs-extract",
    [string]$LogDirectory = "tmp\tauri-lifecycle",
    [int]$InstallTimeoutSeconds = 180,
    [int]$StartupTimeoutSeconds = 60,
    [int]$SetupTimeoutSeconds = 1800,
    [int]$ShutdownTimeoutSeconds = 30,
    [switch]$SkipSetup,
    # Leave the runtime that setup installed to the app's uninstaller, rather than removing it with the
    # running app's own uninstall first, so the run checks that the uninstaller removes it.
    [switch]$UninstallerRemovesRuntime,
    [switch]$AutomatedAdmin,
    [switch]$PrepareAdminBroker,
    [switch]$RemoveAdminBroker,
    [switch]$DriveUI,
    [string]$UIPages = "settings,fastq,library,extract",
    [int]$UISetupTimeoutSeconds = 1800,
    [string]$AdminTaskName = "WGSExtractGUIWindowsAdminBroker",
    [string]$AdminQueueDirectory = "tmp\windows-admin-broker",
    [switch]$KeepInstalled
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

Set-Location (Resolve-Path (Join-Path $PSScriptRoot ".."))
. (Join-Path $PSScriptRoot "windows-process-cleanup.ps1")

$script:StartedAt = Get-Date
$script:StageResults = [System.Collections.Generic.List[object]]::new()
$LogDirectory = (New-Item -ItemType Directory -Force -Path $LogDirectory).FullName
$PortFile = Join-Path $LogDirectory "installed-tauri-port.txt"
# Written by the app next to the port file (only because GFC_PORT_FILE is set): the per-launch API token.
$TokenFile = "$PortFile.token"
$SetupLog = Join-Path $LogDirectory "installed-setup.ndjson"
$SetupSummary = Join-Path $LogDirectory "installed-setup-summary.json"
$UninstallLog = Join-Path $LogDirectory "installed-uninstall.ndjson"
$UninstallSummary = Join-Path $LogDirectory "installed-uninstall-summary.json"
$WebViewDataDirectory = "$env:LOCALAPPDATA\dev.wgsextract-gui"
# The app's own data: its settings and the CLI runtime that setup installs (not in the workspace).
# Per user, whichever scope the app is installed in.
$AppDataDirectory = "$env:LOCALAPPDATA\WGSExtract-gui"
$Runtime = Join-Path $AppDataDirectory "runtime\wgsextract-cli"
$script:AdminBroker = $null

# Where the installer puts a new install, from NSIS's MultiUser.nsh: $PROGRAMFILES64 for every user, and
# FOLDERID_UserProgramFiles (%LOCALAPPDATA%\Programs) for the current user.
$ProductName = "WGSExtract"
$AllUsersInstallDirectory = Join-Path $env:ProgramFiles $ProductName
$CurrentUserInstallDirectory = Join-Path $env:LOCALAPPDATA "Programs\$ProductName"
# Releases up to 0.14 installed for the current user only, here. The upgrade run installs the last of them, as
# published in $ReleaseRepository, with a Start-menu shortcut for this user.
$LegacyCurrentUserInstallDirectory = Join-Path $env:LOCALAPPDATA $ProductName
$LegacyReleaseLine = "0.14"
$ReleaseRepository = "WGSExtract/wgsextract-cli"
$CurrentUserStartMenuShortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "$ProductName.lnk"
$InstallDirectory = if ($InstallScope -eq "AllUsers") { $AllUsersInstallDirectory } else { $CurrentUserInstallDirectory }
# An elevated administrator's default is an install for every user (#2154), as in a silent admin install or an
# update, so the AllUsers runs pass no scope flag; over a 0.14 copy too, which recorded no scope.
$InstallWithDefaultScope = $InstallScope -eq "AllUsers"
# Written to the user's app data and the 0.14 copy's runtime before the upgrade, which must keep them.
$UserDataMarkers = @(
    (Join-Path $AppDataDirectory "lifecycle-marker.txt"),
    (Join-Path $Runtime "lifecycle-marker.txt")
)
# #2999: files that an earlier version's package put in the install folder and listed there, and this one's
# doesn't have, as an install over it leaves: seven UI scripts, whose names change with their contents, and a
# removed page.
$EarlierVersionFiles = @(
    @("About-Bd8gXyCJ", "Ancestry-xOCyUgV1", "Avatar-CjA9CIog", "Convert-Did3q766", "index-Aq2mPz0L", "Library-9fKx_21b", "Setup-DmN3-kQe" |
        ForEach-Object { Join-Path $InstallDirectory "app\dist\next\assets\$_.js" })
    (Join-Path $InstallDirectory "examples\EmbeddedBundle\pages\lifecycle-removed-page.json")
)
# The user's own, which a silent uninstall keeps: in the users workspace, and beside the app's settings.
$UserFiles = @(
    (Join-Path $WorkspaceDirectory "lifecycle-user-file.txt"),
    (Join-Path $AppDataDirectory "lifecycle-user-file.txt")
)
$script:LegacyReleaseTag = ""
$UninstallKeyPath = "Software\Microsoft\Windows\CurrentVersion\Uninstall\$ProductName"
# Where the installer records the folder (MANUPRODUCTKEY). Its manufacturer is the second part of the
# identifier, dev.wgsextract-gui. Releases up to 0.17 leave it on a silent uninstall.
$InstallLocationKeyPath = "Software\wgsextract-gui\$ProductName"

function Resolve-InstallerPath {
    if ($InstallerPath) {
        return (Resolve-Path $InstallerPath).Path
    }

    $candidates = @(
        Get-ChildItem -LiteralPath "out\release\tauri" -Filter "*-setup.exe" -File -ErrorAction SilentlyContinue
        Get-ChildItem -LiteralPath "app\web\packagers\tauri\target\release\bundle\nsis" -Filter "*-setup.exe" -File -ErrorAction SilentlyContinue
    )
    $candidates = @($candidates | Sort-Object LastWriteTimeUtc -Descending)
    if ($candidates.Count -eq 0) {
        throw "No Tauri NSIS installer was found under out\release\tauri or the Tauri target bundle directory."
    }
    return $candidates[0].FullName
}

function Write-Stage {
    param([string]$Name, [string]$Status = "start", [string]$Detail = "")

    $elapsed = [math]::Round(((Get-Date) - $script:StartedAt).TotalSeconds, 1)
    $message = "[$elapsed s] [$Status] $Name"
    if ($Detail) {
        $message = "$message - $Detail"
    }
    Write-Host $message
}

function Complete-Stage {
    param([string]$Name, [datetime]$Started, [string]$Detail = "")

    $duration = [math]::Round(((Get-Date) - $Started).TotalSeconds, 1)
    $script:StageResults.Add([ordered]@{ name = $Name; status = "ok"; seconds = $duration; detail = $Detail })
    Write-Stage -Name $Name -Status "ok" -Detail "$duration s $Detail"
}

function Fail-Stage {
    param([string]$Name, [datetime]$Started, [string]$Detail)

    $duration = [math]::Round(((Get-Date) - $Started).TotalSeconds, 1)
    $script:StageResults.Add([ordered]@{ name = $Name; status = "failed"; seconds = $duration; detail = $Detail })
    Write-Stage -Name $Name -Status "failed" -Detail $Detail
    Write-Summary
    throw $Detail
}

function Write-Utf8File {
    param(
        [Parameter(Mandatory = $true)][string]$LiteralPath,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Value
    )

    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($LiteralPath, $Value, $utf8NoBom)
}

function Test-RunningElevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Grant-ScheduledTaskRunAccess {
    param([Parameter(Mandatory = $true)][string]$TaskName)

    $service = New-Object -ComObject "Schedule.Service"
    $service.Connect()
    $task = $service.GetFolder("\").GetTask($TaskName)
    $sddl = $task.GetSecurityDescriptor(0xF)
    $builtinUsersExecuteAce = "(A;;GRGX;;;BU)"
    $sddl = $sddl.Replace($builtinUsersExecuteAce, "")
    $currentUserSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $currentUserExecuteAce = "(A;;GRGX;;;$currentUserSid)"
    if ($sddl -like "*$currentUserExecuteAce*") {
        return
    }

    $saclIndex = $sddl.IndexOf("S:")
    if ($saclIndex -ge 0) {
        $updated = $sddl.Substring(0, $saclIndex) + $currentUserExecuteAce + $sddl.Substring($saclIndex)
    } else {
        $updated = $sddl + $currentUserExecuteAce
    }
    $task.SetSecurityDescriptor($updated, 0)
}

function Ensure-WindowsAdminBroker {
    $queuePath = (New-Item -ItemType Directory -Force -Path $AdminQueueDirectory).FullName
    $brokerScript = (Resolve-Path (Join-Path $PSScriptRoot "windows-admin-task-broker.ps1")).Path
    $taskArguments = "-NoProfile -ExecutionPolicy Bypass -File `"$brokerScript`" -QueueDirectory `"$queuePath`""
    $existing = Get-ScheduledTask -TaskName $AdminTaskName -ErrorAction SilentlyContinue

    if ($existing) {
        $action = @($existing.Actions)[0]
        $matchesExpectedAction = $action.Execute -like "*powershell.exe" -and $action.Arguments -eq $taskArguments
        if (-not $matchesExpectedAction) {
            if (-not (Test-RunningElevated)) {
                throw "Automated admin broker task '$AdminTaskName' exists but does not match this checkout. Re-run -PrepareAdminBroker from an elevated shell."
            }
            Unregister-ScheduledTask -TaskName $AdminTaskName -Confirm:$false
        } else {
            if (Test-RunningElevated) {
                Grant-ScheduledTaskRunAccess -TaskName $AdminTaskName
            }
            return [ordered]@{ taskName = $AdminTaskName; queueDirectory = $queuePath; created = $false }
        }
    }

    if (-not (Test-RunningElevated)) {
        throw "Automated admin broker task '$AdminTaskName' is not installed. Run once from an elevated shell: pwsh -NoProfile -ExecutionPolicy Bypass -File scripts\validate-windows-tauri-lifecycle.ps1 -PrepareAdminBroker -AdminTaskName '$AdminTaskName' -AdminQueueDirectory '$AdminQueueDirectory'"
    }

    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskArguments
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances Parallel -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName $AdminTaskName -Action $action -Principal $principal -Settings $settings -Force | Out-Null
    Grant-ScheduledTaskRunAccess -TaskName $AdminTaskName
    return [ordered]@{ taskName = $AdminTaskName; queueDirectory = $queuePath; created = $true }
}

function Remove-WindowsAdminBroker {
    if (-not (Test-RunningElevated)) {
        throw "Removing admin broker task '$AdminTaskName' requires an elevated shell."
    }
    Unregister-ScheduledTask -TaskName $AdminTaskName -Confirm:$false -ErrorAction SilentlyContinue
}

function Write-Summary {
    $summaryPath = Join-Path $LogDirectory "summary.json"
    $summary = [ordered]@{
        startedAt = $script:StartedAt.ToString("o")
        completedAt = (Get-Date).ToString("o")
        stages = $script:StageResults
        installScope = $InstallScope
        replaceCurrentUserInstall = [bool]$ReplaceCurrentUserInstall
        legacyReleaseTag = $script:LegacyReleaseTag
        installWithDefaultScope = $InstallWithDefaultScope
        installDirectory = $InstallDirectory
        workspaceDirectory = $WorkspaceDirectory
        setupLog = $SetupLog
        setupSummary = $SetupSummary
        uninstallLog = $UninstallLog
        uninstallSummary = $UninstallSummary
    }
    Write-Utf8File -LiteralPath $summaryPath -Value (($summary | ConvertTo-Json -Depth 8) + "`n")
    Write-Host "Summary: $summaryPath"
}

function Invoke-Stage {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$ScriptBlock
    )

    $started = Get-Date
    Write-Stage -Name $Name
    try {
        $detail = & $ScriptBlock
        Complete-Stage -Name $Name -Started $started -Detail ([string]$detail)
    }
    catch {
        Fail-Stage -Name $Name -Started $started -Detail $_.Exception.Message
    }
}

function Invoke-External {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        # Passed as written, for NSIS's _?=, which must come last and unquoted even with spaces.
        [string]$ArgumentString = "",
        [int]$TimeoutSeconds = 120,
        [string]$WorkingDirectory = (Get-Location).Path,
        [hashtable]$Environment = @{},
        [string]$Name = (Split-Path -Leaf $FilePath)
    )

    $stdoutPath = Join-Path $LogDirectory "$($Name -replace '[^A-Za-z0-9_.-]', '_').stdout.log"
    $stderrPath = Join-Path $LogDirectory "$($Name -replace '[^A-Za-z0-9_.-]', '_').stderr.log"
    Remove-Item -LiteralPath $stdoutPath, $stderrPath -ErrorAction SilentlyContinue

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.WorkingDirectory = $WorkingDirectory
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    if ($ArgumentString) {
        $psi.Arguments = $ArgumentString
    }
    foreach ($argument in $Arguments) {
        [void]$psi.ArgumentList.Add($argument)
    }
    foreach ($key in $Environment.Keys) {
        $psi.Environment[$key] = [string]$Environment[$key]
    }

    # Touch both log files so external watchers/tails see them immediately.
    [System.IO.File]::WriteAllText($stdoutPath, "")
    [System.IO.File]::WriteAllText($stderrPath, "")
    $stdoutWriter = [System.IO.StreamWriter]::new($stdoutPath, $true, [System.Text.UTF8Encoding]::new($false))
    $stdoutWriter.AutoFlush = $true
    $stderrWriter = [System.IO.StreamWriter]::new($stderrPath, $true, [System.Text.UTF8Encoding]::new($false))
    $stderrWriter.AutoFlush = $true

    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $psi
    $process.EnableRaisingEvents = $true

    $script:__externalState = @{ writer = $stdoutWriter; err = $stderrWriter; name = $Name }
    $stdoutHandler = {
        param($sender, $eventArgs)
        if ($null -ne $eventArgs.Data) {
            $state = $script:__externalState
            try { $state.writer.WriteLine($eventArgs.Data) } catch { }
            [Console]::Out.WriteLine("[$($state.name)|stdout] $($eventArgs.Data)")
        }
    }
    $stderrHandler = {
        param($sender, $eventArgs)
        if ($null -ne $eventArgs.Data) {
            $state = $script:__externalState
            try { $state.err.WriteLine($eventArgs.Data) } catch { }
            [Console]::Out.WriteLine("[$($state.name)|stderr] $($eventArgs.Data)")
        }
    }
    $stdoutEvent = Register-ObjectEvent -InputObject $process -EventName OutputDataReceived -Action $stdoutHandler
    $stderrEvent = Register-ObjectEvent -InputObject $process -EventName ErrorDataReceived -Action $stderrHandler
    try {
        [void]$process.Start()
        $process.BeginOutputReadLine()
        $process.BeginErrorReadLine()
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            throw "$Name timed out after $TimeoutSeconds seconds."
        }
        # Drain any remaining buffered output before tearing down handlers.
        $process.WaitForExit()
    }
    finally {
        Unregister-Event -SourceIdentifier $stdoutEvent.Name -ErrorAction SilentlyContinue
        Unregister-Event -SourceIdentifier $stderrEvent.Name -ErrorAction SilentlyContinue
        $stdoutWriter.Dispose()
        $stderrWriter.Dispose()
    }
    if ($process.ExitCode -ne 0) {
        throw "$Name exited $($process.ExitCode). stdout=$stdoutPath stderr=$stderrPath"
    }
    return [ordered]@{ stdout = $stdoutPath; stderr = $stderrPath; exitCode = $process.ExitCode }
}

function Get-SelfAncestry {
    $ids = New-Object System.Collections.Generic.HashSet[int]
    [void]$ids.Add($PID)
    $procMap = @{}
    foreach ($p in Get-CimInstance Win32_Process) { $procMap[[int]$p.ProcessId] = [int]$p.ParentProcessId }
    $cursor = $PID
    while ($procMap.ContainsKey($cursor)) {
        $parent = $procMap[$cursor]
        if (-not $parent -or $parent -eq $cursor -or $ids.Contains($parent)) { break }
        [void]$ids.Add($parent)
        $cursor = $parent
    }
    return $ids
}

function Get-TargetProcesses {
    $skip = Get-SelfAncestry
    Get-CimInstance Win32_Process | Where-Object {
        -not $skip.Contains([int]$_.ProcessId) -and
        $_.CommandLine -and (
            $_.CommandLine -like "*WGSExtract*" -or
            $_.CommandLine -like "*wgsextract-gui*" -or
            $_.CommandLine -like "*\wgs-extract\*" -or
            $_.CommandLine -like "*/wgs-extract/*"
        )
    } | Select-Object ProcessId, ParentProcessId, Name, CommandLine
}

function Stop-TargetProcesses {
    $processes = @(Get-TargetProcesses)
    foreach ($process in $processes) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 1
    $remaining = @(Get-TargetProcesses)
    if ($remaining.Count -gt 0) {
        throw "Target processes still running: $($remaining.ProcessId -join ', ')"
    }
    return "stopped $($processes.Count) process(es)"
}

function Assert-Exists {
    param([string[]]$Paths)

    $missing = @($Paths | Where-Object { -not (Test-Path -LiteralPath $_) })
    if ($missing.Count -gt 0) {
        throw "Missing expected path(s): $($missing -join '; ')"
    }
}

function Assert-NotExists {
    param([string[]]$Paths)

    $present = @($Paths | Where-Object { Test-Path -LiteralPath $_ })
    if ($present.Count -gt 0) {
        throw "Unexpected remaining path(s): $($present -join '; ')"
    }
}

function Remove-Tree {
    param([Parameter(Mandatory = $true)][string]$LiteralPath)

    for ($attempt = 1; $attempt -le 5; $attempt += 1) {
        if (-not (Test-Path -LiteralPath $LiteralPath)) {
            return
        }
        try {
            Remove-Item -LiteralPath $LiteralPath -Recurse -Force -ErrorAction Stop
            return
        }
        catch {
            if (-not (Test-Path -LiteralPath $LiteralPath)) {
                return
            }
            if ($attempt -eq 5) {
                throw
            }
            Start-Sleep -Milliseconds (250 * $attempt)
        }
    }
}

function Get-ScopeKey {
    param([Parameter(Mandatory = $true)][string]$Scope, [Parameter(Mandatory = $true)][string]$KeyPath)

    $hive = if ($Scope -eq "AllUsers") { "HKLM:" } else { "HKCU:" }
    return "$hive\$KeyPath"
}

function Get-UninstallKey {
    param([Parameter(Mandatory = $true)][string]$Scope)

    return Get-ScopeKey -Scope $Scope -KeyPath $UninstallKeyPath
}

# Apps & features lists an install by its uninstall key, in HKLM for every user and HKCU for one.
function Assert-UninstallEntry {
    param([Parameter(Mandatory = $true)][string]$Scope, [Parameter(Mandatory = $true)][string]$Directory)

    $key = Get-UninstallKey -Scope $Scope
    $entry = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
    if (-not $entry) {
        throw "Missing uninstall entry $key"
    }
    $expected = Join-Path $Directory "uninstall.exe"
    $actual = ([string]$entry.UninstallString).Trim('"')
    if ($actual -ne $expected) {
        throw "Uninstall entry $key runs '$actual', not '$expected'."
    }
}

# Checking the key after an install keeps $InstallLocationKeyPath right for the uninstall stages, which check
# that it is gone.
function Assert-InstallLocation {
    param([Parameter(Mandatory = $true)][string]$Scope, [Parameter(Mandatory = $true)][string]$Directory)

    $key = Get-ScopeKey -Scope $Scope -KeyPath $InstallLocationKeyPath
    $recorded = Get-ItemPropertyValue -LiteralPath $key -Name "(default)" -ErrorAction SilentlyContinue
    if ($recorded -ne $Directory) {
        throw "Install location $key is '$recorded', not '$Directory'."
    }
}

function Install-App {
    param(
        [Parameter(Mandatory = $true)][string]$Scope,
        [Parameter(Mandatory = $true)][string]$Directory,
        # Run the installer without a scope flag; the checks below prove it chose $Scope.
        [switch]$DefaultScope,
        [string]$Name = "install"
    )

    $resolvedInstaller = Resolve-InstallerPath
    $arguments = if ($DefaultScope) { "/S" } else { "/S /$Scope" }
    Invoke-External -FilePath $resolvedInstaller -ArgumentString $arguments -TimeoutSeconds $InstallTimeoutSeconds -Name $Name | Out-Null
    Assert-Exists -Paths @(
        $Directory,
        (Join-Path $Directory "wgsextract-gui.exe"),
        (Join-Path $Directory "uninstall.exe"),
        (Join-Path $Directory "wgsextractd.exe"),
        (Join-Path $Directory "examples\EmbeddedBundle")
    )
    Assert-UninstallEntry -Scope $Scope -Directory $Directory
    Assert-InstallLocation -Scope $Scope -Directory $Directory
    return "$Scope $Directory"
}

function Get-ExecutableVersion {
    param([Parameter(Mandatory = $true)][string]$Executable)

    $versionInfo = (Get-Item -LiteralPath $Executable).VersionInfo
    foreach ($candidate in @($versionInfo.ProductVersion, $versionInfo.FileVersion)) {
        if ($candidate -and $candidate -match '\d+\.\d+\.\d+') {
            return $Matches[0]
        }
    }
    throw "Could not read the version of $Executable."
}

# Downloads the installer of the last published $LegacyReleaseLine release, as validate-windows-tauri-update.ps1
# downloads releases.
function Get-LegacyReleaseInstaller {
    param([Parameter(Mandatory = $true)][string]$Directory)

    $listed = & gh release list --repo $ReleaseRepository --exclude-drafts --exclude-pre-releases --limit 200 --json tagName --jq ".[].tagName"
    if ($LASTEXITCODE -ne 0) {
        throw "gh release list exited $LASTEXITCODE."
    }
    $pattern = "^v$([regex]::Escape($LegacyReleaseLine))\.\d+$"
    $tags = @(
        $listed | Where-Object { $_ -match $pattern } | Sort-Object { [version]$_.Substring(1) } -Descending
    )
    if ($tags.Count -eq 0) {
        throw "No published v$LegacyReleaseLine.x release in $ReleaseRepository."
    }
    & gh release download $tags[0] --repo $ReleaseRepository -p "*_x64-setup.exe" -D $Directory --clobber | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "gh release download $($tags[0]) exited $LASTEXITCODE."
    }
    $installers = @(Get-ChildItem -LiteralPath $Directory -Filter "*_x64-setup.exe" -File)
    if ($installers.Count -ne 1) {
        throw "Expected one Windows installer in release $($tags[0]); found $($installers.Count)."
    }
    return [ordered]@{ tag = $tags[0]; version = $tags[0].Substring(1); installer = $installers[0].FullName }
}

# The copy an administrator upgrades from: the last 0.14 release, installed as it was, with no scope flag.
function Install-LegacyRelease {
    $downloadDirectory = New-Item -ItemType Directory -Force -Path (Join-Path ([System.IO.Path]::GetTempPath()) "wgsextract-legacy-release-$PID")
    try {
        $release = Get-LegacyReleaseInstaller -Directory $downloadDirectory.FullName
        $script:LegacyReleaseTag = $release.tag
        Invoke-External -FilePath $release.installer -ArgumentString "/S" -TimeoutSeconds $InstallTimeoutSeconds -Name "install-legacy-release" | Out-Null
    }
    finally {
        Remove-Tree -LiteralPath $downloadDirectory.FullName
        # The app and its setup run without the workflow's token, as on a user's machine.
        Remove-Item -LiteralPath Env:GH_TOKEN -ErrorAction SilentlyContinue
    }
    $executable = Join-Path $LegacyCurrentUserInstallDirectory "wgsextract-gui.exe"
    Assert-Exists -Paths @($executable, (Join-Path $LegacyCurrentUserInstallDirectory "uninstall.exe"), $CurrentUserStartMenuShortcut)
    Assert-UninstallEntry -Scope "CurrentUser" -Directory $LegacyCurrentUserInstallDirectory
    Assert-InstallLocation -Scope "CurrentUser" -Directory $LegacyCurrentUserInstallDirectory
    $version = Get-ExecutableVersion -Executable $executable
    if ($version -ne $release.version) {
        throw "$executable is version $version, not $($release.version)."
    }
    return "$($release.tag) in $LegacyCurrentUserInstallDirectory"
}

function Write-UserDataMarkers {
    foreach ($marker in $UserDataMarkers) {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $marker) | Out-Null
        Write-Utf8File -LiteralPath $marker -Value "written before the install for every user`n"
    }
    return ($UserDataMarkers -join '; ')
}

# #2154: installing for every user over a copy installed for the current user removes that copy as an
# update would, with its uninstall entry, install location and Start-menu shortcut. The user's app data and
# the runtime the copy's setup installed stay: the copy's uninstall runs with /UPDATE, or it would remove the
# runtime with the setup's uninstall steps.
function Assert-CurrentUserCopyReplaced {
    Assert-NotExists -Paths @(
        $LegacyCurrentUserInstallDirectory,
        (Get-UninstallKey -Scope "CurrentUser"),
        (Get-ScopeKey -Scope "CurrentUser" -KeyPath $InstallLocationKeyPath),
        $CurrentUserStartMenuShortcut
    )
    Assert-Exists -Paths $UserDataMarkers
    if (-not $SkipSetup) {
        Assert-RuntimeInstalled
    }
    Remove-Item -LiteralPath $UserDataMarkers
    return "replaced; app data and runtime kept"
}

function Invoke-Uninstaller {
    param([Parameter(Mandatory = $true)][string]$Scope, [Parameter(Mandatory = $true)][string]$Directory)

    $uninstaller = Join-Path $Directory "uninstall.exe"
    if (Test-Path -LiteralPath $uninstaller) {
        # An NSIS uninstaller copies itself out of the folder, starts the copy and exits at once. Make that
        # copy here and run it with _?=, so this waits for the uninstall and it can still remove the folder.
        $copyDirectory = New-Item -ItemType Directory -Force -Path (Join-Path ([System.IO.Path]::GetTempPath()) "wgsextract-uninstall-$PID")
        $copy = Join-Path $copyDirectory.FullName "uninstall.exe"
        Copy-Item -LiteralPath $uninstaller -Destination $copy -Force
        try {
            Invoke-External -FilePath $copy -ArgumentString "/S /$Scope _?=$Directory" -TimeoutSeconds $InstallTimeoutSeconds -Name "uninstall" | Out-Null
        }
        finally {
            Remove-Tree -LiteralPath $copyDirectory.FullName
        }
    }
}

function Add-FilesToKeepOrRemove {
    foreach ($file in $EarlierVersionFiles + $UserFiles) {
        if (Test-Path -LiteralPath $file) {
            throw "$file exists already; the check needs a name this package doesn't have."
        }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $file) | Out-Null
        Write-Utf8File -LiteralPath $file -Value "lifecycle`n"
    }
    # The earlier package's list of them, named and written as scripts/package-files.mjs does.
    $lines = foreach ($file in $EarlierVersionFiles) {
        $digest = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()
        "$digest  $($file.Substring($InstallDirectory.Length + 1).Replace('\', '/'))`n"
    }
    $list = Join-Path $InstallDirectory "package-files\lifecycle.txt"
    Write-Utf8File -LiteralPath $list -Value ($lines -join "")
    $digest = (Get-FileHash -LiteralPath $list -Algorithm SHA256).Hash.ToLowerInvariant()
    Rename-Item -LiteralPath $list -NewName "lifecycle-$($digest.Substring(0, 16)).txt"
    return "$($EarlierVersionFiles.Count) of an earlier version, $($UserFiles.Count) of the user's"
}

# #2999: the uninstaller itself leaves nothing of the app: no file in its folder, whichever version put it
# there, no runtime and no registry key of its own. The user's workspace and settings stay.
function Uninstall-App {
    Invoke-Uninstaller -Scope $InstallScope -Directory $InstallDirectory
    if (Test-Path -LiteralPath $InstallDirectory) {
        $left = @(Get-ChildItem -LiteralPath $InstallDirectory -Recurse -Force | ForEach-Object { $_.FullName })
        throw "The uninstaller left $InstallDirectory with $($left.Count) item(s): $($left -join '; ')"
    }
    Assert-NotExists -Paths @(
        $Runtime,
        (Get-UninstallKey -Scope $InstallScope),
        (Get-ScopeKey -Scope $InstallScope -KeyPath $InstallLocationKeyPath)
    )
    Assert-Exists -Paths $UserFiles
    return "$InstallScope $InstallDirectory"
}

# Copies an earlier run (or release) left: for the current user, in either folder, and for every user when
# this shell can remove one. The per-user ones would be replaced by an install for every user, and either
# would make the installer pick its folder.
function Get-ExistingInstalls {
    $installs = @(
        [ordered]@{ scope = "CurrentUser"; directory = $CurrentUserInstallDirectory },
        [ordered]@{ scope = "CurrentUser"; directory = $LegacyCurrentUserInstallDirectory }
    )
    if (Test-RunningElevated) {
        $installs = @([ordered]@{ scope = "AllUsers"; directory = $AllUsersInstallDirectory }) + $installs
    }
    return $installs
}

function Uninstall-ExistingApps {
    $installs = @(Get-ExistingInstalls)
    foreach ($install in $installs) {
        Invoke-Uninstaller -Scope $install.scope -Directory $install.directory
        # An earlier release's uninstaller can leave files.
        Remove-Tree -LiteralPath $install.directory
        # Left by an uninstall, or by deleting a folder without one; either would send the next install elsewhere.
        foreach ($keyPath in @($UninstallKeyPath, $InstallLocationKeyPath)) {
            Remove-Item -LiteralPath (Get-ScopeKey -Scope $install.scope -KeyPath $keyPath) -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    $directories = @($installs | ForEach-Object { $_.directory })
    Assert-NotExists -Paths $directories
    return ($directories -join '; ')
}

# Setup installs the CLI runtime in the app's data folder, and nothing of it in the workspace.
function Assert-RuntimeInstalled {
    Assert-Exists -Paths @(
        $WorkspaceDirectory,
        $Runtime,
        (Join-Path $Runtime "app"),
        (Join-Path $Runtime "bin"),
        (Join-Path $Runtime "bin\wgsextract.cmd")
    )
    Assert-NotExists -Paths @((Join-Path $WorkspaceDirectory "runtime"))
}

function Clear-InstallData {
    foreach ($path in @($InstallDirectory, $AppDataDirectory, $WebViewDataDirectory, $WorkspaceDirectory)) {
        Remove-Tree -LiteralPath $path
    }
    Assert-NotExists -Paths @($InstallDirectory, $AppDataDirectory, $WebViewDataDirectory, $WorkspaceDirectory)
    return "cleared"
}

function Start-InstalledApp {
    param(
        [string]$Directory = $InstallDirectory,
        # The 0.14 copy, set up without the UI and with the CLI it pins, as for its users, not this commit's.
        [switch]$Legacy
    )

    Remove-Item -LiteralPath $PortFile -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $TokenFile -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $SetupLog -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $SetupSummary -ErrorAction SilentlyContinue
    if ($Legacy -or (-not $DriveUI -and -not $SkipSetup)) {
        # The headless lab explicitly opts in; the UI walkthrough makes the choice in the dialog.
        New-Item -ItemType Directory -Force -Path $AppDataDirectory | Out-Null
        Set-Content -LiteralPath (Join-Path $AppDataDirectory "settings.json") -Encoding Ascii -Value '{"networkConsent":"accepted","networkMode":"full","checkForUpdatesAtLaunch":false}'
    }
    $appPath = Join-Path $Directory "wgsextract-gui.exe"
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $appPath
    $psi.WorkingDirectory = $Directory
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    if ($null -ne $psi.Environment) {
        $psi.Environment["GFC_PORT_FILE"] = $PortFile
        $psi.Environment["WGSEXTRACT_GUI_AUTO_RUN_SETUP"] = "1"
        $psi.Environment["WGSEXTRACT_GUI_SETUP_EVENTS_LOG"] = $SetupLog
        if ($AutomatedAdmin) {
            $psi.Environment["WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE"] = "scheduled-task"
            $psi.Environment["WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK"] = [string]$script:AdminBroker.taskName
            $psi.Environment["WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE"] = [string]$script:AdminBroker.queueDirectory
        }
        if ($Legacy) {
            [void]$psi.Environment.Remove("WGSEXTRACT_REF")
        }
    } else {
        $psi.EnvironmentVariables["GFC_PORT_FILE"] = $PortFile
        $psi.EnvironmentVariables["WGSEXTRACT_GUI_AUTO_RUN_SETUP"] = "1"
        $psi.EnvironmentVariables["WGSEXTRACT_GUI_SETUP_EVENTS_LOG"] = $SetupLog
        if ($AutomatedAdmin) {
            $psi.EnvironmentVariables["WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE"] = "scheduled-task"
            $psi.EnvironmentVariables["WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK"] = [string]$script:AdminBroker.taskName
            $psi.EnvironmentVariables["WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE"] = [string]$script:AdminBroker.queueDirectory
        }
        if ($Legacy) {
            $psi.EnvironmentVariables.Remove("WGSEXTRACT_REF")
        }
    }
    $process = [System.Diagnostics.Process]::Start($psi)

    $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($process.HasExited) {
            throw "Installed app exited during startup with code $($process.ExitCode)."
        }
        if (Test-Path -LiteralPath $PortFile) {
            $raw = Get-Content -LiteralPath $PortFile -Raw -ErrorAction SilentlyContinue
            if ($raw) {
                $port = $raw.Trim()
                if ($port) {
                    # The app writes the token file before the port file.
                    $token = (Get-Content -LiteralPath $TokenFile -Raw -ErrorAction Stop).Trim()
                    if (-not $token) {
                        throw "Installed app wrote an empty API token file: $TokenFile"
                    }
                    return [ordered]@{ process = $process; port = [int]$port; token = $token }
                }
            }
        }
        Start-Sleep -Milliseconds 250
    }

    Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    throw "Installed app did not write port file within $StartupTimeoutSeconds seconds."
}

function Invoke-UISetupValidation {
    param([int]$Port, [string]$Token)

    if ($SkipSetup) {
        return "skipped (ui)"
    }

    $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
    if (-not $nodeCommand) {
        throw "Node.js was not found on PATH; -DriveUI requires repo-level node + playwright (`cd app && npm install`)."
    }
    $driverScript = (Resolve-Path (Join-Path $PSScriptRoot "ui-driver-lifecycle.mjs")).Path
    $playwrightDir = Join-Path (Resolve-Path (Join-Path $PSScriptRoot "..")).Path "app\node_modules\playwright"
    if (-not (Test-Path -LiteralPath $playwrightDir)) {
        throw "Playwright is not installed under app/node_modules. Run: cd app && npm install"
    }

    $uiLog = Join-Path $LogDirectory "ui-driver.log"
    Remove-Item -LiteralPath $uiLog -ErrorAction SilentlyContinue
    Write-Host "  UI driver: launching Chromium at http://127.0.0.1:$Port (log: $uiLog)"

    $env:TEST_PORT = [string]$Port
    $env:TEST_TOKEN = $Token
    $env:UI_LOG = $uiLog
    $env:UI_PAGES = $UIPages
    $env:UI_SETUP_TIMEOUT_SECONDS = [string]$UISetupTimeoutSeconds
    try {
        & $nodeCommand.Source $driverScript 2>&1 | ForEach-Object { Write-Host "  $_" }
        if ($LASTEXITCODE -ne 0) {
            throw "UI driver exited with code $LASTEXITCODE (log: $uiLog)"
        }
    }
    finally {
        Remove-Item Env:TEST_PORT -ErrorAction SilentlyContinue
        Remove-Item Env:TEST_TOKEN -ErrorAction SilentlyContinue
        Remove-Item Env:UI_LOG -ErrorAction SilentlyContinue
        Remove-Item Env:UI_PAGES -ErrorAction SilentlyContinue
        Remove-Item Env:UI_SETUP_TIMEOUT_SECONDS -ErrorAction SilentlyContinue
    }

    Assert-RuntimeInstalled
    return "ui setup ok"
}

function Invoke-SetupValidation {
    param([int]$Port)

    if ($SkipSetup) {
        return "skipped"
    }

    # The installed app's client auto-runs setup on launch (WGSEXTRACT_GUI_AUTO_RUN_SETUP=1).
    # The server writes every event to $SetupLog via WGSEXTRACT_GUI_SETUP_EVENTS_LOG.
    # We act as a pure observer: tail the file, echo each event live, and wait for
    # the terminal "complete" event before returning.
    Write-Host "  setup observer: tailing $SetupLog (server-driven by app auto-run)"

    $deadline = (Get-Date).AddSeconds($SetupTimeoutSeconds)
    while (-not (Test-Path -LiteralPath $SetupLog) -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 250
    }
    if (-not (Test-Path -LiteralPath $SetupLog)) {
        throw "Setup event log was never written: $SetupLog"
    }

    $stream = [System.IO.File]::Open($SetupLog, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    $reader = New-Object System.IO.StreamReader($stream, [System.Text.UTF8Encoding]::new($false))
    $complete = $null
    $pending = ""
    try {
        while ($null -eq $complete -and (Get-Date) -lt $deadline) {
            $chunk = $reader.ReadToEnd()
            if ($chunk.Length -gt 0) {
                $pending += $chunk
                $parts = $pending -split "`r?`n"
                $pending = $parts[-1]
                for ($i = 0; $i -lt $parts.Length - 1; $i++) {
                    $line = $parts[$i]
                    if ([string]::IsNullOrWhiteSpace($line)) { continue }
                    try { $event = $line | ConvertFrom-Json } catch { continue }
                    switch ($event.type) {
                        "step-start" { Write-Host "  [setup] ==> $($event.step.label)" }
                        "output" {
                            $text = [string]$event.text
                            foreach ($outLine in ($text -split "`r?`n")) {
                                if ($outLine.Length -gt 0) {
                                    Write-Host "  [$($event.id)|$($event.stream)] $outLine"
                                }
                            }
                        }
                        "step-complete" { Write-Host "  [setup] <== $($event.result.id) $($event.result.status) (exit=$($event.result.exitCode))" }
                        "complete" { $complete = $event.result; Write-Host "  [setup] === ALL DONE: status=$($complete.status)" }
                    }
                }
            } else {
                Start-Sleep -Milliseconds 250
            }
        }
    }
    finally {
        $reader.Dispose()
        $stream.Dispose()
    }

    if ($null -eq $complete) {
        throw "Setup did not complete within $SetupTimeoutSeconds seconds (no 'complete' event in $SetupLog)"
    }

    Write-Utf8File -LiteralPath $SetupSummary -Value (($complete | ConvertTo-Json -Depth 10) + "`n")
    $failed = @($complete.results | Where-Object { $_.status -ne 'ok' })
    if ($complete.status -ne 'ok' -or $failed.Count -gt 0) {
        $details = ($failed | ForEach-Object { "$($_.id):$($_.status):$($_.exitCode)" }) -join ', '
        throw "setup status=$($complete.status); failed=$details (log: $SetupLog)"
    }

    Assert-RuntimeInstalled
    return "setup ok"
}

function Invoke-UninstallValidation {
    param([int]$Port, [string]$Token)

    Add-Type -AssemblyName System.Net.Http

    $client = $null
    $request = $null
    $response = $null
    $stream = $null
    $reader = $null
    $cts = $null
    $logBuilder = New-Object System.Text.StringBuilder
    $complete = $null

    try {
        $cts = [System.Threading.CancellationTokenSource]::new([TimeSpan]::FromSeconds($SetupTimeoutSeconds))
        $client = [System.Net.Http.HttpClient]::new()
        $client.Timeout = [System.Threading.Timeout]::InfiniteTimeSpan

        $request = [System.Net.Http.HttpRequestMessage]::new(
            [System.Net.Http.HttpMethod]::Post,
            "http://127.0.0.1:$Port/api/uninstall/stream"
        )
        [void]$request.Headers.TryAddWithoutValidation("x-gfc-token", $Token)
        $request.Content = [System.Net.Http.StringContent]::new(
            '{"locale":""}',
            [System.Text.Encoding]::UTF8,
            "application/json"
        )

        $response = $client.SendAsync(
            $request,
            [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead,
            $cts.Token
        ).GetAwaiter().GetResult()

        if (-not $response.IsSuccessStatusCode) {
            $errText = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
            throw "uninstall HTTP $([int]$response.StatusCode): $errText"
        }

        $stream = $response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
        $reader = [System.IO.StreamReader]::new($stream, [System.Text.UTF8Encoding]::new($false))

        while ($true) {
            $lineTask = $reader.ReadLineAsync()
            while (-not $lineTask.Wait(250)) {
                if ($cts.IsCancellationRequested) {
                    throw "uninstall timeout after $SetupTimeoutSeconds seconds"
                }
            }
            $line = $lineTask.GetAwaiter().GetResult()
            if ($null -eq $line) {
                break
            }
            if ([string]::IsNullOrWhiteSpace($line)) {
                continue
            }
            [void]$logBuilder.AppendLine($line)
            $event = $line | ConvertFrom-Json
            if ($event.type -eq "complete") {
                $complete = $event.result
            }
        }
    }
    finally {
        if ($null -ne $reader) { $reader.Dispose() }
        if ($null -ne $stream) { $stream.Dispose() }
        if ($null -ne $response) { $response.Dispose() }
        if ($null -ne $request) { $request.Dispose() }
        if ($null -ne $client) { $client.Dispose() }
        if ($null -ne $cts) { $cts.Dispose() }
        Write-Utf8File -LiteralPath $UninstallLog -Value $logBuilder.ToString()
    }

    if ($null -eq $complete) {
        throw "uninstall stream ended without a complete event (log: $UninstallLog)"
    }

    Write-Utf8File -LiteralPath $UninstallSummary -Value (($complete | ConvertTo-Json -Depth 10) + "`n")
    $failed = @($complete.results | Where-Object { $_.status -ne "ok" })
    if ($complete.status -ne "ok" -or $failed.Count -gt 0) {
        $details = ($failed | ForEach-Object { "$($_.id):$($_.status):$($_.exitCode)" }) -join ", "
        throw "uninstall status=$($complete.status); failed=$details (log: $UninstallLog)"
    }

    Assert-NotExists -Paths @(
        $Runtime,
        (Join-Path $WorkspaceDirectory "runtime\wgsextract-cli")
    )
    return "bundle uninstall ok"
}

function Stop-InstalledApp {
    param([System.Diagnostics.Process]$Process)

    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    if (-not $Process.HasExited) {
        [void]$Process.CloseMainWindow()
        if (-not $Process.WaitForExit($ShutdownTimeoutSeconds * 1000)) {
            Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
            throw "Installed app did not exit within $ShutdownTimeoutSeconds seconds after window close."
        }
    }
    # Windows descendants can finish asynchronously after their parent exits.
    # Share the close deadline rather than checking just once after a fixed sleep.
    Wait-WindowsProcessCleanup -GetProcesses { Get-TargetProcesses } `
        -TimeoutSeconds ([math]::Max(0, $ShutdownTimeoutSeconds - $timer.Elapsed.TotalSeconds))
    return "app exited and processes cleaned up"
}

if ($RemoveAdminBroker) {
    Remove-WindowsAdminBroker
    Write-Host "Admin broker task '$AdminTaskName' removed."
    return
}

if ($PrepareAdminBroker) {
    $script:AdminBroker = Ensure-WindowsAdminBroker
    Write-Host "Admin broker task '$($script:AdminBroker.taskName)' is ready with queue '$($script:AdminBroker.queueDirectory)'."
    return
}

if ($InstallScope -eq "AllUsers" -and -not (Test-RunningElevated)) {
    throw "-InstallScope AllUsers needs an elevated shell: the installer would ask for permission. Run elevated, or pass -InstallScope CurrentUser."
}
if ($ReplaceCurrentUserInstall -and $InstallScope -ne "AllUsers") {
    throw "-ReplaceCurrentUserInstall needs -InstallScope AllUsers."
}

$appState = $null
try {
    if ($AutomatedAdmin) {
        Invoke-Stage -Name "prepare-admin-broker" -ScriptBlock {
            $script:AdminBroker = Ensure-WindowsAdminBroker
            "task=$($script:AdminBroker.taskName) queue=$($script:AdminBroker.queueDirectory)"
        }
    }
    Invoke-Stage -Name "stop-existing-processes" -ScriptBlock { Stop-TargetProcesses }
    Invoke-Stage -Name "uninstall-existing" -ScriptBlock { Uninstall-ExistingApps }
    Invoke-Stage -Name "clear-install-data" -ScriptBlock { Clear-InstallData }
    if ($ReplaceCurrentUserInstall) {
        Invoke-Stage -Name "install-legacy-release" -ScriptBlock { Install-LegacyRelease }
        if (-not $SkipSetup) {
            Invoke-Stage -Name "legacy-launch" -ScriptBlock {
                $script:appState = Start-InstalledApp -Directory $LegacyCurrentUserInstallDirectory -Legacy
                "pid=$($script:appState.process.Id) port=$($script:appState.port)"
            }
            Invoke-Stage -Name "legacy-setup" -ScriptBlock { Invoke-SetupValidation -Port $script:appState.port }
            Invoke-Stage -Name "legacy-close-window" -ScriptBlock { Stop-InstalledApp -Process $script:appState.process }
        }
        Invoke-Stage -Name "write-user-data-markers" -ScriptBlock { Write-UserDataMarkers }
    }
    Invoke-Stage -Name "install" -ScriptBlock {
        Install-App -Scope $InstallScope -Directory $InstallDirectory -DefaultScope:$InstallWithDefaultScope
    }
    if ($ReplaceCurrentUserInstall) {
        Invoke-Stage -Name "current-user-copy-replaced" -ScriptBlock { Assert-CurrentUserCopyReplaced }
    }
    Invoke-Stage -Name "launch" -ScriptBlock {
        $script:appState = Start-InstalledApp
        "pid=$($script:appState.process.Id) port=$($script:appState.port)"
    }
    if ($DriveUI) {
        Invoke-Stage -Name "ui-walkthrough" -ScriptBlock { Invoke-UISetupValidation -Port $script:appState.port -Token $script:appState.token }
    }
    else {
        Invoke-Stage -Name "setup" -ScriptBlock { Invoke-SetupValidation -Port $script:appState.port }
    }
    if (-not $UninstallerRemovesRuntime) {
        Invoke-Stage -Name "bundle-uninstall" -ScriptBlock { Invoke-UninstallValidation -Port $script:appState.port -Token $script:appState.token }
    }
    Invoke-Stage -Name "close-window" -ScriptBlock { Stop-InstalledApp -Process $script:appState.process }
    if (-not $KeepInstalled) {
        Invoke-Stage -Name "add-files-to-keep-or-remove" -ScriptBlock { Add-FilesToKeepOrRemove }
        Invoke-Stage -Name "uninstall" -ScriptBlock { Uninstall-App }
        Invoke-Stage -Name "post-uninstall-process-check" -ScriptBlock { Stop-TargetProcesses }
        Invoke-Stage -Name "clear-bundle-workspace" -ScriptBlock {
            Remove-Tree -LiteralPath $WorkspaceDirectory
            Assert-NotExists -Paths @($WorkspaceDirectory)
            "workspace removed"
        }
    }
    Write-Summary
}
catch {
    if ($appState -and $appState.process -and -not $appState.process.HasExited) {
        Stop-Process -Id $appState.process.Id -Force -ErrorAction SilentlyContinue
    }
    Stop-TargetProcesses | Out-Null
    throw
}
