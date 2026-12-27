if ([IO.Path]::DirectorySeparatorChar -eq "\") {
    . (Join-Path $PSScriptRoot "uninstall-handles.ps1")
}

function Remove-InstallFile($Entry, [IO.FileInfo]$File) {
    if ($Entry) {
        $Entry.RemoveFile($File.Name)
    } else {
        Assert-UnlinkedSetupPath $File.FullName
        if ($File.IsReadOnly) { $File.IsReadOnly = $false }
        $File.Delete()
    }
}

function Remove-InstallTree {
    param([IO.DirectoryInfo]$Directory, [string]$Kind, [string]$InstallRoot,
        [string]$InstallId, $InstalledFiles, $Snapshot, [switch]$KeepManifest, [switch]$KeepDirectory,
        [switch]$PythonPackage, $ParentEntry)

    $entry = $null
    try {
        # DirectoryInfo can still contain the attributes cached during the
        # parent's enumeration, even when its name now denotes a junction.
        if ($ParentEntry) {
            $entry = $ParentEntry.OpenChild($Directory.Name, $true, $true)
        } elseif ([IO.Path]::DirectorySeparatorChar -eq "\") {
            $entry = [WgsUninstallEntry]::OpenRoot($Directory.FullName, -not ($KeepManifest -or $KeepDirectory))
        } else {
            Assert-UnlinkedSetupPath $Directory.FullName
        }
    } catch {
        # A replacement is not retryable. Let ordinary Windows I/O failures
        # reach Remove-TreeWithRetry so a worker can release a locked folder.
        if ($_.Exception.GetBaseException() -isnot [IO.InvalidDataException] -and
            $_.Exception.GetType() -ne [Management.Automation.RuntimeException]) { throw }
        Write-Incomplete "Kept $($Directory.FullName): $_"
        return $false
    }
    try {
        return Remove-InstallChildren $Directory $Kind $InstallRoot $InstallId $InstalledFiles $Snapshot `
            -KeepManifest:$KeepManifest -KeepDirectory:$KeepDirectory -PythonPackage:$PythonPackage -Entry $entry
    } finally {
        if ($entry) { $entry.Dispose() }
    }
}

function Remove-InstallChildren {
    param([IO.DirectoryInfo]$Directory, [string]$Kind, [string]$InstallRoot,
        [string]$InstallId, $InstalledFiles, $Snapshot, [switch]$KeepManifest, [switch]$KeepDirectory,
        [switch]$PythonPackage, $Entry)

    $empty = $true
    $marker = $null
    $inventoryFile = $null
    $condaMeta = $null
    $identifiers = @()
    $environment = $Kind -eq "condaEnv"
    $metadata = $Kind -eq "condaMeta"
    if ($Kind -in "condaEnv", "condaPackage", "appSource") { $PythonPackage = $true }
    if ($Kind -in "appPixi", "cliState", "cliTmp") { $PythonPackage = $false }
    if ([IO.File]::Exists([IO.Path]::Combine($Directory.FullName, ".wgsextract-owner")) -and
        -not (Test-SetupDirectoryOwner $Directory.FullName $InstallId)) {
        Write-Incomplete "Kept $($Directory.FullName): the ownership marker does not match."
        return $false
    }
    switch ($Kind) {
        { $_ -in "cache", "envs" } {
            if ($InstallId -and (Test-SetupDirectoryOwner $Directory.FullName $InstallId)) {
                $Snapshot = Get-SetupFileInventory $Directory.FullName $InstallId
            }
        }
        "appSource" { $InstalledFiles = Get-AppSourceFiles $Directory.FullName }
        "condaPackage" { $InstalledFiles = Get-CondaPackageFiles $Directory.FullName; $Kind = "indexed" }
        "condaEnv" { $InstalledFiles = Get-CondaEnvironmentFiles $Directory.FullName; $Kind = "indexed" }
        "condaMeta" { $Kind = "indexed" }
    }
    foreach ($child in $Directory.EnumerateFileSystemInfos()) {
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            $reason = "reparse point"
            if ($Entry) {
                try { $reason = $Entry.DescribeReparse($child.Name) } catch [IO.IOException] { }
            }
            Write-Incomplete "Skipping $reason. Kept $($child.FullName)"
            $empty = $false
            continue
        } elseif ($KeepManifest -and $child.Name -in "install-manifest.json", ".wgsextract-install-id") {
            continue
        } elseif ($environment -and $child -is [IO.DirectoryInfo] -and $child.Name -eq "conda-meta") {
            # Retrying a locked package needs both its file lists and the Pixi
            # record that ties this environment to the app's manifest.
            $condaMeta = $child
            continue
        } elseif ($child -is [IO.FileInfo] -and (
            ($metadata -and $child.Name -eq "pixi") -or
            ($Kind -eq "appSource" -and $child.Name -cin "install_windows.bat", "pixi.toml") -or
            ($Kind -eq "cliTmp" -and $child.Name -ceq ".managed-help-cache" -and $child.Length -eq 0)
        )) {
            # A retry must still be able to identify a partially removed tree.
            $identifiers += $child
            continue
        } elseif ($child -is [IO.FileInfo] -and $child.Name -ieq ".wgsextract-owner") {
            # Keep the proof of ownership if any sibling has to stay.
            $marker = $child
            continue
        }
        $childKind = if ($PythonPackage -and $child -is [IO.DirectoryInfo] -and $child.Name -eq "__pycache__") {
            "bytecode"
        } elseif ($PythonPackage -and $child -is [IO.FileInfo] -and $child.Extension -eq ".pyc") {
            "file"
        } elseif ($Kind -eq "indexed") {
            if ($InstalledFiles.Contains($child.FullName)) { "indexed" }
        } else { Get-SetupChildKind $child $Kind $InstallRoot }
        if (-not $childKind -and $Kind -in "appSource", "appPixi" -and $InstalledFiles.Contains($child.FullName)) {
            $childKind = "indexed"
        }
        # Setup's initial inventory supplements the live package records.
        # It must not replace recognition of new caches or foreign environments.
        if (-not $childKind -and $null -ne $Snapshot -and $Snapshot.Contains($child.FullName) -and
            -not ($Kind -in "envs", "projectEnvs" -and $child -is [IO.DirectoryInfo])) {
            $childKind = "snapshot"
        }
        if (-not $childKind) {
            Write-Incomplete "Kept $($child.FullName): not identified as Setup content."
            $empty = $false
        } elseif ($child -is [IO.DirectoryInfo]) {
            if (-not (Remove-InstallTree $child $childKind $InstallRoot $InstallId $InstalledFiles $Snapshot `
                -PythonPackage:$PythonPackage -ParentEntry $Entry)) { $empty = $false }
        } elseif ($child.Name -eq ".wgsextract-installed-files") {
            $inventoryFile = $child
        } else {
            Remove-InstallFile $Entry $child
        }
    }
    if ($empty -and $condaMeta) {
        $empty = Remove-InstallTree $condaMeta "condaMeta" $InstallRoot $InstallId $InstalledFiles $Snapshot -ParentEntry $Entry
    }
    if ($empty -and -not $KeepManifest -and -not $KeepDirectory) {
        $handles = @()
        try {
            # Neither checkout identifier alone proves ownership. Reserve both
            # before deleting either and keep the handles until both are gone.
            foreach ($identifier in $identifiers) {
                if ($Entry) {
                    $handles += $Entry.OpenChild($identifier.Name, $false, $true)
                } elseif ($Kind -eq "appSource") {
                    Assert-UnlinkedSetupPath $identifier.FullName
                    $handles += [IO.File]::Open($identifier.FullName, "Open", "Read", "Delete")
                }
            }
            if ($inventoryFile) { Remove-InstallFile $Entry $inventoryFile }
            if ($Entry) {
                foreach ($handle in $handles) { $handle.Delete($false) }
            } else {
                foreach ($identifier in $identifiers) { Remove-InstallFile $null $identifier }
            }
        } finally {
            foreach ($handle in $handles) { $handle.Dispose() }
        }
        if ($marker) { Remove-InstallFile $Entry $marker }
        if ($Entry) {
            $Entry.Delete($true)
        } else {
            Assert-UnlinkedSetupPath $Directory.FullName
            $Directory.Attributes = "Normal"
            $Directory.Delete()
        }
    }
    return $empty
}
