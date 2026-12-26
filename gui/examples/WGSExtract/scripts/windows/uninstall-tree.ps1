function Open-CheckoutIdentifier([string]$Path) {
    # Windows PowerShell can request DELETE access up front. Newer .NET lacks
    # that constructor; sharing only deletion still excludes readers and writers.
    if ($PSVersionTable.PSEdition -eq "Desktop") {
        $rights = [Security.AccessControl.FileSystemRights]"ReadData, Delete"
        return [IO.FileStream]::new($Path, [IO.FileMode]::Open, $rights, [IO.FileShare]::Delete, 4096, [IO.FileOptions]::None)
    }
    return [IO.File]::Open($Path, "Open", "Read", "Delete")
}

# Windows PowerShell's recursive removal can enter a junction. Inspect each
# child instead. This path-based check cannot prevent another process from
# replacing a directory between the attribute check and enumeration.
function Remove-InstallTree {
    param([IO.DirectoryInfo]$Directory, [string]$Kind, [string]$InstallRoot,
        [string]$InstallId, $InstalledFiles, $Snapshot, [switch]$KeepManifest, [switch]$KeepDirectory,
        [switch]$PythonPackage)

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
            Write-Incomplete "Skipping reparse point. Kept $($child.FullName)"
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
            if (-not (Remove-InstallTree $child $childKind $InstallRoot $InstallId $InstalledFiles $Snapshot -PythonPackage:$PythonPackage)) { $empty = $false }
        } elseif ($child.Name -eq ".wgsextract-installed-files") {
            $inventoryFile = $child
        } else {
            if ($child.IsReadOnly) { $child.IsReadOnly = $false }
            $child.Delete()
        }
    }
    if ($empty -and $condaMeta) {
        $empty = Remove-InstallTree $condaMeta "condaMeta" $InstallRoot $InstallId $InstalledFiles $Snapshot
    }
    if ($empty -and -not $KeepManifest -and -not $KeepDirectory) {
        $Directory.Attributes = "Normal"
        $handles = @()
        try {
            # Neither checkout identifier alone proves ownership. Reserve both
            # before deleting either and keep the handles until both are gone.
            foreach ($identifier in $identifiers) {
                if ($identifier.IsReadOnly) { $identifier.IsReadOnly = $false }
                if ($Kind -eq "appSource") { $handles += Open-CheckoutIdentifier $identifier.FullName }
            }
            if ($inventoryFile) { $inventoryFile.Delete() }
            foreach ($identifier in $identifiers) { $identifier.Delete() }
        } finally {
            foreach ($handle in $handles) { $handle.Dispose() }
        }
        if ($marker) { $marker.Delete() }
        $Directory.Delete()
    }
    return $empty
}
