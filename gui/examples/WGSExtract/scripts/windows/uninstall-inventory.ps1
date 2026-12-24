# Inventory entries are only compared with children of the no-follow walk.
# Never open or delete a file by a path supplied by package metadata.
function Add-InstalledFile($Files, [string]$Root, [string]$Relative) {
    if (-not $Relative -or $Relative -match '[:\x00]|^[\\/]|(^|[\\/])\.{1,2}([\\/]|$)') { return }
    $relativePath = $Relative.Replace('/', [IO.Path]::DirectorySeparatorChar)
    while ($relativePath) {
        if (-not $Files.Add([IO.Path]::Combine($Root, $relativePath))) { break }
        $relativePath = [IO.Path]::GetDirectoryName($relativePath)
    }
}

function Get-SetupFileInventory([string]$Root, [string]$InstallId) {
    if (-not $InstallId) { return $null }
    $index = Resolve-InstallPath -Path (Join-Path $Root ".wgsextract-installed-files")
    if (-not $index) { return $null }
    $reader = [IO.File]::OpenText($index)
    try {
        if ($reader.ReadLine() -cne $InstallId) { return $null }
        $files = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        while ($null -ne ($line = $reader.ReadLine())) {
            # The inventory already contains directory entries as well as files.
            if ($line -and $line -notmatch '[:\x00]|^[\\/]|(^|[\\/])\.{1,2}([\\/]|$)') {
                $null = $files.Add([IO.Path]::Combine($Root, $line))
            }
        }
        return ,$files
    } finally { $reader.Dispose() }
}

function Get-AppSourceFiles([string]$Root) {
    $id = Read-SetupInstallId ([IO.Path]::GetDirectoryName($Root))
    $files = Get-SetupFileInventory $Root $id
    if ($null -eq $files) {
        $files = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    }
    foreach ($name in "install_windows.bat", "uninstall_windows.bat", "pixi.toml", "pixi.lock", "wgsextract.cmd",
        ".wgsextract-release-tag", ".pixi/config.toml", ".pixi/wgsextract-activation.json") {
        Add-InstalledFile $files $Root $name
    }
    return ,$files
}

function Get-CondaEnvironmentFiles([string]$Root) {
    $files = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    foreach ($name in "pixi", "history", ".pixi-environment-fingerprint") {
        Add-InstalledFile $files $Root "conda-meta/$name"
    }
    $meta = Resolve-InstallPath -Path (Join-Path $Root "conda-meta")
    if (-not $meta) { return ,$files }
    foreach ($record in ([IO.DirectoryInfo]::new($meta)).EnumerateFiles("*.json")) {
        if ($record.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        try {
            $package = [IO.File]::ReadAllText($record.FullName) | ConvertFrom-Json
            if (-not $package.name -or -not $package.version -or -not $package.build -or
                $record.Name -cne "$($package.name)-$($package.version)-$($package.build).json") { continue }
            $null = $files.Add($record.FullName)
            foreach ($path in $package.files) { Add-InstalledFile $files $Root $path }
            foreach ($entry in $package.paths_data.paths) { Add-InstalledFile $files $Root $entry._path }
        } catch {
            Write-Incomplete "Kept $($record.FullName): unreadable package record."
        }
    }
    return ,$files
}

function Get-CondaPackageFiles([string]$Root) {
    $files = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $index = Resolve-InstallPath -Path (Join-Path $Root "info\index.json")
    if (-not $index) { return ,$files }
    try {
        $package = [IO.File]::ReadAllText($index) | ConvertFrom-Json
        if (-not $package.name -or -not $package.version -or -not $package.build -or
            [IO.Path]::GetFileName($Root) -cne "$($package.name)-$($package.version)-$($package.build)") {
            return ,$files
        }
        foreach ($name in "index.json", "paths.json", "files", "about.json", "hash_input.json",
            "repodata_record.json", "run_exports.json", "link.json", "has_prefix", "no_link") {
            Add-InstalledFile $files $Root "info/$name"
        }
        $paths = Resolve-InstallPath -Path (Join-Path $Root "info\paths.json")
        if ($paths) {
            $data = [IO.File]::ReadAllText($paths) | ConvertFrom-Json
            foreach ($entry in $data.paths) { Add-InstalledFile $files $Root $entry._path }
        } else {
            $list = Resolve-InstallPath -Path (Join-Path $Root "info\files")
            if ($list) {
                foreach ($line in [IO.File]::ReadLines($list)) { Add-InstalledFile $files $Root $line }
            }
        }
    } catch {
        Write-Incomplete "Kept ${Root}: unreadable package index."
        $files.Clear()
    }
    return ,$files
}
