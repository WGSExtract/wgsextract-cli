# Locations and ownership markers authorize inspection, not recursive deletion.
# Only package payloads and identified environments can be removed as trees.
function Get-RecordedFolderKind([string]$Path) {
    $pixiHome = if ($env:PIXI_HOME) { $env:PIXI_HOME } else { Join-Path $HOME ".pixi" }
    $base = if ($env:WGSEXTRACT_PIXI_BASE_DIR) { $env:WGSEXTRACT_PIXI_BASE_DIR }
        elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "WGSExtractPixi" }
    $sep = [IO.Path]::DirectorySeparatorChar
    if ($Path.Equals([IO.Path]::GetFullPath($pixiHome).TrimEnd($sep), [StringComparison]::Ordinal)) { return "pixiHome" }
    if ($base) {
        $base = [IO.Path]::GetFullPath($base).TrimEnd($sep)
        if ($Path.Equals($base, [StringComparison]::Ordinal)) { return "pixiBase" }
        foreach ($name in "cache", "envs") {
            if ($Path.Equals([IO.Path]::Combine($base, $name), [StringComparison]::Ordinal)) { return $name }
        }
    }
    return "emptyOnly"
}

function Test-AppEnvironment([string]$Path, [string]$InstallRoot) {
    $record = Resolve-InstallPath -Path ([IO.Path]::Combine($Path, "conda-meta", "pixi"))
    if (-not $record) { return $false }
    try {
        $installedFor = (Get-Content -LiteralPath $record -Raw -Encoding UTF8 | ConvertFrom-Json).manifest_path
        if ($installedFor -isnot [string] -or -not (Test-LocalSetupPath $installedFor)) { return $false }
        return Test-PixiManifestPath $installedFor ([IO.Path]::Combine($InstallRoot, "app", "pixi.toml"))
    } catch {
        return $false
    }
}

function Test-AppProject([string]$Path, [string]$InstallRoot) {
    $envs = Resolve-InstallPath -Path (Join-Path $Path "envs")
    if (-not $envs -or -not [IO.Directory]::Exists($envs)) { return $false }
    foreach ($envDir in ([IO.DirectoryInfo]::new($envs)).EnumerateDirectories()) {
        if ($envDir.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        if (Test-AppEnvironment $envDir.FullName $InstallRoot) { return $true }
    }
    return $false
}

function Test-PrivatePixiHome([string]$Path, [string]$InstallId, $Item) {
    if (-not (Test-SetupDirectoryOwner $Path $InstallId)) { return $false }
    foreach ($child in ([IO.DirectoryInfo]::new($Path)).EnumerateFileSystemInfos()) {
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $false }
        if ($child -is [IO.DirectoryInfo]) {
            if ($child.Name -notin "bin", "envs") { return $false }
            foreach ($file in $child.EnumerateFileSystemInfos()) {
                if ($child.Name -ne "bin" -or $file.Name -ne "pixi.exe" -or $file -is [IO.DirectoryInfo] -or
                    ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
                if (-not $Item.binaryHash -or (Get-FileHash -LiteralPath $file.FullName).Hash -cne $Item.binaryHash) { return $false }
            }
        } elseif ($child.Name -eq "config.toml") {
            # A config the user created or edited after Setup is not disposable.
            if (-not $Item.configHash -or (Get-FileHash -LiteralPath $child.FullName).Hash -cne $Item.configHash) { return $false }
        } elseif ($child.Name -ne ".wgsextract-owner") { return $false }
    }
    return $true
}

function Get-MsysInstallFiles([string]$Root) {
    # Match names against the local package database. Never execute a maintenance
    # program found in a recorded directory or use database paths for deletion.
    $files = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    foreach ($name in "usr", "usr/bin", "usr/bin/bash.exe", "usr/bin/pacman.exe", "usr/bin/msys-2.0.dll",
        "msys2.exe", "msys2_shell.cmd", "mingw32.exe", "mingw64.exe", "ucrt64.exe", "clang64.exe", "clangarm64.exe") {
        $null = $files.Add([IO.Path]::Combine($Root, $name.Replace('/', [IO.Path]::DirectorySeparatorChar)))
    }
    $database = Resolve-InstallPath -Path (Join-Path $Root "var\lib\pacman\local")
    if (-not $database) { return ,$files }
    foreach ($pkg in ([IO.DirectoryInfo]::new($database)).EnumerateDirectories()) {
        if ($pkg.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        $record = Resolve-InstallPath -Path (Join-Path $pkg.FullName "files")
        if (-not $record) { continue }
        $inFiles = $false
        foreach ($line in [IO.File]::ReadLines($record)) {
            if ($line.StartsWith("%")) { $inFiles = $line -ceq "%FILES%"; continue }
            if (-not $inFiles -or $line -cnotmatch '^(usr|mingw32|mingw64|ucrt64|clang32|clang64|clangarm64)/' -or
                $line -match '[:\\]|(^|/)\.{1,2}(/|$)') { continue }
            $relative = $line.TrimEnd('/').Replace('/', [IO.Path]::DirectorySeparatorChar)
            $null = $files.Add([IO.Path]::Combine($Root, $relative))
        }
        foreach ($name in "desc", "files", "mtree", "install") {
            $null = $files.Add([IO.Path]::Combine($pkg.FullName, $name))
        }
        $null = $files.Add($pkg.FullName)
    }
    foreach ($name in "var", "var\lib", "var\lib\pacman", "var\lib\pacman\local") {
        $null = $files.Add((Join-Path $Root $name))
    }
    return ,$files
}

function Get-SetupChildKind($Child, [string]$Kind, [string]$InstallRoot, $MsysFiles) {
    $name = $Child.Name
    $dir = $Child -is [IO.DirectoryInfo]
    switch ($Kind) {
        "runtime" {
            if ($dir -and $name -eq "app" -and
                (Resolve-InstallPath -Path (Join-Path $Child.FullName "install_windows.bat")) -and
                (Resolve-InstallPath -Path (Join-Path $Child.FullName "pixi.toml"))) { return "payload" }
            if ($dir -and $name -eq "bin") { return "launcher" }
            if ($dir -and $name -eq "tmp") { return "staging" }
            if (-not $dir -and $name -in "install-manifest.json", ".wgsextract-install-id", ".setup.lock", ".setup-transaction.json") { return "file" }
        }
        "launcher" { if (-not $dir -and $name -eq "wgsextract.cmd") { return "file" } }
        "staging" { if ($dir -and $name -match '^install\.[0-9a-f]{32}$') { return "payload" } }
        "pixiBase" { if ($dir -and $name -in "cache", "envs") { return $name } }
        "cache" {
            if ($dir -and $name -in "cached-envs-v0", "conda-pypi-mapping", "pkgs", "rattler", "repodata", "uv-cache") { return "payload" }
        }
        "envs" {
            if ($dir -and (Test-AppEnvironment $Child.FullName $InstallRoot)) { return "payload" }
            if ($dir -and (Test-AppProject $Child.FullName $InstallRoot)) { return "project" }
        }
        "project" { if ($dir -and $name -eq "envs") { return "projectEnvs" } }
        "projectEnvs" {
            if ($dir -and (Test-AppEnvironment $Child.FullName $InstallRoot)) { return "payload" }
        }
        "pixiHome" {
            if ($dir -and $name -eq "bin") { return "pixiBin" }
            if ($dir -and $name -eq "envs") { return "envs" }
            if (-not $dir -and $name -eq "config.toml") { return "file" }
        }
        "pixiBin" { if (-not $dir -and $name -eq "pixi.exe") { return "file" } }
        "msys" { if ($MsysFiles.Contains($Child.FullName)) { return "msys" } }
        "startMenu" {
            if (-not $dir -and $name -match '^MSYS2 (MSYS|MINGW32|MINGW64|UCRT64|CLANG64|CLANGARM64)\.lnk$') { return "file" }
        }
    }
    return $null
}
