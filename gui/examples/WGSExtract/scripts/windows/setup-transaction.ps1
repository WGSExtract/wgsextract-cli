$AppSetupScript = Join-Path $PSScriptRoot "setup-wgsextract-pixi.ps1"

# The other Setups of this bundle that are running. One is orphaned when the app that started it is gone:
# an app update replaced the app while its Setup ran, and nothing will read what it does.
function Get-AppSetupProcesses {
    try {
        $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    } catch {
        return
    }
    $byId = @{}
    foreach ($process in $processes) { $byId[[int]$process.ProcessId] = $process }
    foreach ($process in $processes) {
        if ($process.ProcessId -eq $PID -or -not $process.CommandLine) { continue }
        if ($process.CommandLine.IndexOf($AppSetupScript, [StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
        $parent = $byId[[int]$process.ParentProcessId]
        [pscustomobject]@{
            Id = [int]$process.ProcessId
            # A parent that started after its child is a new process that reused the parent's ID.
            Orphaned = (-not $parent) -or ($parent.CreationDate -gt $process.CreationDate)
        }
    }
}

function Test-FileInUse {
    param([System.Management.Automation.ErrorRecord]$Failure)
    # ERROR_SHARING_VIOLATION or ERROR_LOCK_VIOLATION: another process has the file open.
    return @(32, 33) -contains ($Failure.Exception.GetBaseException().HResult -band 0xFFFF)
}

# Only one Setup may change the runtime at a time. Windows releases the lock when its holder exits, so only a
# running process can hold it: an orphaned Setup of this bundle is stopped, and a live one is waited for.
function Open-AppSetupLock {
    param([string]$InstallDir, [int]$TimeoutSeconds = 300)

    if ($env:WGSEXTRACT_SETUP_LOCK_TIMEOUT_SECONDS) { $TimeoutSeconds = [int]$env:WGSEXTRACT_SETUP_LOCK_TIMEOUT_SECONDS }
    $path = Join-Path $InstallDir ".setup.lock"
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    $nextLook = [DateTime]::MinValue
    $holders = @()
    $waiting = $false
    while ($true) {
        try {
            return [IO.File]::Open($path, "OpenOrCreate", "ReadWrite", "None")
        } catch {
            if (-not (Test-FileInUse $_)) {
                throw "Cannot lock WGS Extract CLI setup in ${InstallDir}: $($_.Exception.GetBaseException().Message)"
            }
        }
        if ([DateTime]::UtcNow -ge $nextLook) {
            $holders = @(Get-AppSetupProcesses)
            foreach ($orphan in @($holders | Where-Object { $_.Orphaned })) {
                Write-Host "Stopping the WGS Extract CLI Setup (process $($orphan.Id)) left running by an app that has closed, such as the version before an update."
                & taskkill.exe /PID $orphan.Id /T /F 2>&1 | Out-Null
            }
            $holders = @($holders | Where-Object { -not $_.Orphaned })
            $nextLook = [DateTime]::UtcNow.AddSeconds(5)
        }
        if ([DateTime]::UtcNow -ge $deadline) {
            $running = if ($holders.Count) { " (process $(($holders | ForEach-Object { $_.Id }) -join ', '))" } else { "" }
            throw ("Cannot start WGS Extract CLI Setup: another Setup$running is still using $InstallDir. " +
                "Wait for it to finish, then run Setup again. If no Setup is running in WGS Extract, quit WGS Extract, " +
                "end any 'Windows PowerShell' or 'pixi' processes in Task Manager (or restart Windows), then run Setup again.")
        }
        if (-not $waiting) {
            Write-Host "Waiting for another WGS Extract CLI Setup to finish with $InstallDir..."
            $waiting = $true
        }
        Start-Sleep -Milliseconds 250
    }
}

function Save-AppSetupTransaction {
    param([string]$Journal, [hashtable]$Transaction)

    $next = "$Journal.next"
    [IO.File]::WriteAllText($next, ($Transaction | ConvertTo-Json -Depth 4))
    if ([IO.File]::Exists($Journal)) {
        [IO.File]::Replace($next, $Journal, [NullString]::Value)
    } else {
        [IO.File]::Move($next, $Journal)
    }
}

function Move-AppDirectory {
    param([string]$From, [string]$To)

    # Defender can briefly hold files in a freshly extracted directory.
    for ($i = 1; $i -le 6; $i += 1) {
        try {
            [IO.Directory]::Move($From, $To)
            return
        } catch {
            if ($i -eq 6) { throw }
            Start-Sleep -Milliseconds (500 * $i)
        }
    }
}

function Remove-DirectoryWithRetry {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) { return }
    for ($i = 1; $i -le 8; $i += 1) {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
            return
        } catch {
            if ($i -eq 8) { throw }
            Start-Sleep -Milliseconds (500 * $i)
        }
    }
}

function Remove-AppEnvironmentLink {
    param([string]$AppDir)
    # Windows PowerShell must not recursively delete through Pixi's junction.
    $path = Join-Path $AppDir ".pixi\envs"
    $link = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if ($link -and ($link.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        [IO.Directory]::Delete($path)
    }
}

# Whether Pixi's recorded manifest_path is this pixi.toml. An app that Windows
# runs packaged (MSIX, such as one started from a store app) sees
# %LOCALAPPDATA%\X, but Windows keeps it in
# %LOCALAPPDATA%\Packages\<package>\LocalCache\Local\X, and Pixi records that path.
function Test-PixiManifestPath {
    param([string]$Recorded, [string]$Manifest)

    $ignoreCase = [StringComparison]::OrdinalIgnoreCase
    $Recorded = [IO.Path]::GetFullPath($Recorded)
    $Manifest = [IO.Path]::GetFullPath($Manifest)
    if ([string]::Equals($Recorded, $Manifest, $ignoreCase)) { return $true }
    if (-not $env:LOCALAPPDATA) { return $false }
    $local = [IO.Path]::GetFullPath($env:LOCALAPPDATA).TrimEnd('\') + '\'
    $packages = $local + 'Packages\'
    if (-not $Manifest.StartsWith($local, $ignoreCase) -or -not $Recorded.StartsWith($packages, $ignoreCase)) {
        return $false
    }
    $parts = $Recorded.Substring($packages.Length).Split([char[]]@('\'), 4)
    return $parts.Count -eq 4 -and $parts[1] -eq 'LocalCache' -and $parts[2] -eq 'Local' -and
        [string]::Equals($parts[3], $Manifest.Substring($local.Length), $ignoreCase)
}

function Assert-UnlinkedSetupPath([string]$FullPath) {
    # Check each parent before even probing the next child.
    $current = [IO.Path]::GetPathRoot($FullPath)
    foreach ($part in $FullPath.Substring($current.Length).Split([IO.Path]::DirectorySeparatorChar)) {
        $current = [IO.Path]::Combine($current, $part)
        if ([IO.File]::GetAttributes($current) -band [IO.FileAttributes]::ReparsePoint) {
            throw "Reparse point: $current"
        }
    }
}

function Get-AppPixiProjects {
    param([string]$EnvsDir, [string]$AppDir)

    $manifest = [IO.Path]::GetFullPath((Join-Path $AppDir "pixi.toml"))
    $root = [IO.Path]::GetFullPath($EnvsDir)
    try { Assert-UnlinkedSetupPath $root } catch { return }
    foreach ($project in ([IO.DirectoryInfo]::new($root)).EnumerateDirectories()) {
        if ($project.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        $record = [IO.Path]::Combine($project.FullName, "envs", "default", "conda-meta", "pixi")
        try {
            Assert-UnlinkedSetupPath $record
            $installedFor = ([IO.File]::ReadAllText($record) | ConvertFrom-Json).manifest_path
            if ($installedFor -is [string] -and [IO.Path]::IsPathRooted($installedFor) -and (Test-PixiManifestPath $installedFor $manifest)) {
                $project
            }
        } catch {
            # An unrelated or incomplete environment is not ours to move.
        }
    }
}

function Sync-OwnedPixiManifestHash {
    param(
        [string]$InstallDir,
        [string]$PixiHome,
        [string]$PixiPath,
        [string]$PreviousHash
    )
    if (-not $InstallDir -or -not $PixiHome -or -not $PixiPath -or -not $PreviousHash) { return }
    if (-not (Get-Command Test-SetupDirectoryOwner -ErrorAction SilentlyContinue)) {
        . (Join-Path $PSScriptRoot "install-ownership.ps1")
    }
    $manifestPath = Join-Path $InstallDir "install-manifest.json"
    if (-not [IO.File]::Exists($manifestPath) -or -not [IO.File]::Exists($PixiPath)) { return }
    try {
        Assert-UnlinkedSetupPath ([IO.Path]::GetFullPath($manifestPath))
        Assert-UnlinkedSetupPath ([IO.Path]::GetFullPath($PixiPath))
    } catch { return }
    $installId = Read-SetupInstallId $InstallDir
    if (-not $installId -or -not (Test-SetupDirectoryOwner $PixiHome $installId)) { return }
    $currentHash = Get-SetupFileHash $PixiPath
    if (-not $currentHash -or $currentHash -ceq $PreviousHash) { return }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $manifest -or -not $manifest.items) { return }
    $changed = $false
    $pixiBin = Join-Path $PixiHome "bin"
    foreach ($item in $manifest.items) {
        if ($item.type -in "directory", "userPathEntry" -and
            $item.binaryHash -ceq $PreviousHash -and
            $item.path -in $PixiHome, $pixiBin) {
            $item.binaryHash = $currentHash
            $changed = $true
        }
    }
    if ($changed) {
        $staged = "$manifestPath.pixi-hash.next"
        Set-Content -LiteralPath $staged -Encoding UTF8 -Value ($manifest | ConvertTo-Json -Depth 5)
        [IO.File]::Replace($staged, $manifestPath, [NullString]::Value)
    }
}

function Complete-AppSetupTransaction {
    param([string]$Journal, [string]$AppDir)

    if (-not (Test-Path -LiteralPath $Journal)) { return }
    $transaction = Get-Content -LiteralPath $Journal -Raw -Encoding UTF8 | ConvertFrom-Json
    $previous = Join-Path $transaction.WorkDir "previous-app"
    if (-not $transaction.Committed) {
        if ((Test-Path -LiteralPath $previous) -or -not $transaction.HadApp) {
            Remove-AppEnvironmentLink $AppDir
            Remove-DirectoryWithRetry $AppDir
            if (Test-Path -LiteralPath $previous) { Move-AppDirectory $previous $AppDir }
        }
        $backups = @{}
        foreach ($project in $transaction.Environments) { $backups[$project.Path] = $project.Backup }
        if ($transaction.InstallerStarted) {
            foreach ($project in Get-AppPixiProjects $transaction.EnvsDir $AppDir) {
                if (-not $backups.ContainsKey($project.FullName) -or (Test-Path -LiteralPath $backups[$project.FullName])) {
                    Remove-DirectoryWithRetry $project.FullName
                }
            }
        }
        foreach ($destination in $backups.Keys) {
            if (Test-Path -LiteralPath $backups[$destination]) {
                Remove-DirectoryWithRetry $destination
                Move-AppDirectory $backups[$destination] $destination
            }
        }
        if ($transaction.PublishingManifest) {
            $manifest = Join-Path (Split-Path -Parent $AppDir) "install-manifest.json"
            $previousManifest = Join-Path $transaction.WorkDir "previous-manifest.json"
            if ([IO.File]::Exists($previousManifest)) {
                if ([IO.File]::Exists($manifest)) {
                    [IO.File]::Replace($previousManifest, $manifest, [NullString]::Value)
                } else {
                    [IO.File]::Move($previousManifest, $manifest)
                }
            } elseif (-not $transaction.HadManifest) {
                [IO.File]::Delete($manifest)
            }
        }
        if ($transaction.OwnedPixiHashBefore) {
            Sync-OwnedPixiManifestHash `
                -InstallDir (Split-Path -Parent $AppDir) `
                -PixiHome $transaction.OwnedPixiHome `
                -PixiPath $transaction.OwnedPixiPath `
                -PreviousHash $transaction.OwnedPixiHashBefore
        }
    }
    # Keep the journal and backups if recovery fails so the next run can retry.
    Remove-Item -LiteralPath $Journal -Force
    foreach ($dir in @($transaction.WorkDir, $transaction.Staging, $transaction.EnvironmentBackupDir)) {
        if (-not $dir) { continue }
        try {
            if ($dir -eq $transaction.WorkDir) { Remove-AppEnvironmentLink $previous }
            Remove-DirectoryWithRetry $dir
        } catch {
            Write-Warning "Could not remove temporary Setup directory ${dir}: $_"
        }
    }
}
