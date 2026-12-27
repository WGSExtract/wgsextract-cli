# Locations and ownership markers authorize inspection, not recursive deletion.
# Each directory kind names a narrower set of allowed children.
function Get-RecordedFolderKind([string]$Path) {
    $pixiHome = if ($env:PIXI_HOME) { $env:PIXI_HOME } else { Join-Path $HOME ".pixi" }
    $base = if ($env:WGSEXTRACT_PIXI_BASE_DIR) { $env:WGSEXTRACT_PIXI_BASE_DIR }
        elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "WGSExtractPixi" }
    $sep = [IO.Path]::DirectorySeparatorChar
    if ($Path.Equals([IO.Path]::GetFullPath($pixiHome).TrimEnd($sep), [StringComparison]::Ordinal)) { return "pixiHome" }
    if ($base) {
        $base = [IO.Path]::GetFullPath($base).TrimEnd($sep)
        if ($Path.Equals($base, [StringComparison]::Ordinal)) { return "pixiBase" }
        if ($Path.Equals([IO.Path]::Combine($base, "cli-envs"), [StringComparison]::Ordinal)) { return "envs" }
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
    # Finish the search before returning the first match. Windows PowerShell
    # can otherwise keep the search handle open while we remove this project.
    foreach ($envDir in ([IO.DirectoryInfo]::new($envs)).GetDirectories()) {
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
                if (-not $Item.binaryHash -or (Get-SetupFileHash $file.FullName) -cne $Item.binaryHash) { return $false }
            }
        } elseif ($child.Name -eq "config.toml") {
            # A config the user created or edited after Setup is not disposable.
            if (-not $Item.configHash -or (Get-SetupFileHash $child.FullName) -cne $Item.configHash) { return $false }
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

function Test-CliRecord([IO.FileInfo]$File, [string]$Schema, [string]$CacheKey) {
    try {
        $record = [IO.File]::ReadAllText($File.FullName) | ConvertFrom-Json
        if ($CacheKey) {
            if ($record.key -cne $CacheKey) { return $false }
            $record = $record.index
        }
        return $record.schema -is [string] -and $record.schema -ceq $Schema
    } catch { return $false }
}

function Get-SetupChildKind($Child, [string]$Kind, [string]$InstallRoot) {
    $name = $Child.Name
    $dir = $Child -is [IO.DirectoryInfo]
    switch ($Kind) {
        "runtime" {
            if ($dir -and $name -eq "app" -and
                (Resolve-InstallPath -Path (Join-Path $Child.FullName "install_windows.bat")) -and
                (Resolve-InstallPath -Path (Join-Path $Child.FullName "pixi.toml"))) { return "appSource" }
            if ($dir -and $name -eq "bin") { return "launcher" }
            if ($dir -and $name -eq "tmp") { return "staging" }
            if (-not $dir -and $name -in "install-manifest.json", ".wgsextract-install-id", ".setup.lock", ".setup-transaction.json") { return "file" }
        }
        # install_windows.bat runs help and tools check after the source inventory.
        "appSource" {
            if ($dir -and $name -eq ".pixi") { return "appPixi" }
            if ($dir -and $name -eq "state") { return "cliState" }
            if ($dir -and $name -eq "tmp") {
                $marker = Resolve-InstallPath -Path (Join-Path $Child.FullName ".managed-help-cache")
                if ($marker -and [IO.File]::Exists($marker) -and ([IO.FileInfo]::new($marker)).Length -eq 0) { return "cliTmp" }
            }
        }
        "appPixi" { if ($dir -and $name -eq "envs") { return "appEnvs" } }
        "appEnvs" {
            if ($dir -and (Test-AppEnvironment $Child.FullName $InstallRoot)) { return "condaEnv" }
            # On Windows Pixi 0.84.1 writes a notice instead of a symlink.
            if (-not $dir -and $name -eq "README.txt" -and $Child.Length -lt 65536) {
                $lines = [IO.File]::ReadAllLines($Child.FullName)
                if ($lines.Length -eq 2 -and
                    $lines[0] -cmatch '^Environments are stored in a custom detached-environments directory: .+\\envs\.$' -and
                    $lines[1] -ceq "Symlinks are not supported on this platform so they will not be reachable from the default ('.pixi/envs') directory.") {
                    return "file"
                }
            }
        }
        "cliState" {
            if (-not $dir -and $name -in "last-run.json", "last-failed-run.json" -and
                (Test-CliRecord $Child "wgsextract.last-run/1")) { return "file" }
            if (-not $dir -and $name -eq "command-migration.json" -and
                (Test-CliRecord $Child "wgsextract.command-migration/1")) { return "file" }
            if (-not $dir -and $name -eq "command-migration.json.guard" -and $Child.Length -eq 0) { return "file" }
            if (-not $dir -and $name -eq "tool-versions.json" -and
                (Test-CliRecord $Child "wgsextract.tool-versions/1")) { return "file" }
            if ($dir -and $name -eq "card-locks") { return "cardLocks" }
            if ($dir -and $name -in "minimap2", "normalized-queries") { return "cliStamps" }
        }
        # Checks the CLI has already made: minimap2_index.py and annotate/matching.py.
        "cliStamps" {
            if (-not $dir -and (($name -cmatch '^[0-9a-f]{64}\.verified$' -and $Child.Length -eq 32) -or
                ($name -cmatch '^[0-9a-f]{64}\.ok$' -and $Child.Length -eq 0))) { return "file" }
        }
        # result_card.py locks each result card by a hash of its path.
        "cardLocks" {
            if (-not $dir -and $name -cmatch '^[0-9a-f]{32}\.guard$' -and $Child.Length -eq 0) { return "file" }
        }
        "cliTmp" {
            if (-not $dir -and $name -eq ".wgse-windows-install.json") {
                # windows_install_layout.ps1 records the checkout root. Never
                # use its cache or environment paths as deletion instructions.
                try {
                    $layout = [IO.File]::ReadAllText($Child.FullName) | ConvertFrom-Json
                    if ($layout.root -is [string] -and $layout.root.TrimEnd('\', '/') -ieq $Child.Directory.Parent.FullName -and
                        $layout.cache -is [string] -and $layout.envs -is [string] -and $layout.ownedCache -is [bool]) { return "file" }
                } catch { return $null }
            }
            if ($dir -and $name -eq "cache") { return "cliCache" }
        }
        "cliCache" { if ($dir -and $name -eq "cli") { return "helpCache" } }
        "helpCache" { if ($dir -and $name -cmatch '^\d+\.\d+\.\d+-[0-9a-f]{64}$') { return "helpIndex" } }
        "helpIndex" {
            if (-not $dir -and $name -eq "help-index.json" -and
                (Test-CliRecord $Child "wgsextract.help-index/1" $Child.Directory.Name)) { return "file" }
        }
        "bytecode" {
            # Stopping a worker can interrupt importlib._write_atomic between
            # creating <pyc>.<id> and renaming it. Match Python 3.13's magic.
            if (-not $dir -and $name -cmatch '^\w+\.cpython-313(?:\.opt-[12])?\.pyc\.[0-9]{1,20}$') {
                if ($Child.Length -eq 0) { return "file" }
                if ($Child.Length -ge 4) {
                    $reader = [IO.BinaryReader]::new([IO.File]::OpenRead($Child.FullName))
                    try { if ($reader.ReadUInt32() -eq 0x0a0d0df3) { return "file" } }
                    finally { $reader.Dispose() }
                }
            }
        }
        "launcher" { if (-not $dir -and $name -eq "wgsextract.cmd") { return "file" } }
        "staging" { if ($dir -and $name -match '^install\.[0-9a-f]{32}$') { return "setupWork" } }
        "setupWork" { if (-not $dir -and $name -in "wgsextract-cli.zip", "install-manifest.json", "previous-manifest.json") { return "file" } }
        "pixiBase" { if ($dir -and $name -in "cache", "envs") { return $name } }
        "cache" {
            # Pixi 0.84.1: pixi_consts/src/consts.rs and pixi_cli/src/clean.rs.
            if ($dir -and $name -in "pkgs", "repodata", "notices", "envs", "uv-cache") { return $name }
            if ($dir -and $name -in "cached-envs-v0", "cached-build-envs-v0", "cached-build-tool-envs-v0") { return "cachedEnvs" }
            if ($dir -and $name -in "virtual-package-detectors-v0", "conda-pypi-mapping", "git-v0", "url-v0",
                "backends-v0", "artifacts-v0", "meta", "meta-v0", "rattler", "bld") { return "cacheMetadata" }
        }
        "pkgs" {
            if ($dir -and $name -match '^[\w.-]+-[\w.]+-[\w.]+$' -and
                (Resolve-InstallPath -Path (Join-Path $Child.FullName "info\index.json"))) { return "condaPackage" }
            if (-not $dir -and ($name -eq ".cache.lock" -or $name -match '^[\w.-]+-[\w.]+-[\w.]+\.(lock|conda|tar\.bz2)$')) { return "file" }
        }
        "repodata" {
            if ($dir -and $name -eq "pkgs") { return "pkgs" }
            if ($dir -and $name -eq "shards-v1") { return "cacheMetadata" }
            if (-not $dir -and ($name -eq "index.json" -or $name -match '^[0-9a-f]{8,64}\.(shards-cache-v1|json|solv|state\.json|jlap|lock)$')) { return "file" }
        }
        "notices" {
            if (-not $dir -and $name -match '^viewed-notices-v[12](\.[\w-]+\.tmp)?$') { return "file" }
        }
        "cachedEnvs" {
            if ($dir -and $name -match '-[0-9a-f]{16}$' -and
                (Resolve-InstallPath -Path (Join-Path $Child.FullName "conda-meta"))) { return "condaEnv" }
        }
        "uv-cache" {
            if ($dir -and $name -match '^(archive|builds|interpreter|sdists|simple|wheels|flat-index|git)-v\d+$') { return "cacheMetadata" }
            if (-not $dir -and $name -in ".gitignore", "CACHEDIR.TAG", ".lock") { return "file" }
        }
        "cacheMetadata" {
            if ($dir -and $name -match '^(pypi|[0-9a-f]{16,64})$') { return "cacheMetadata" }
            if (-not $dir -and $name -match '^([0-9a-f]{8,64}\.(json|msgpack|lock)|[\w.-]+\.rkyv)$') { return "file" }
        }
        "envs" {
            if ($dir -and (Test-AppEnvironment $Child.FullName $InstallRoot)) { return "condaEnv" }
            if ($dir -and (Test-AppProject $Child.FullName $InstallRoot)) { return "project" }
        }
        "project" { if ($dir -and $name -eq "envs") { return "projectEnvs" } }
        "projectEnvs" {
            if ($dir -and (Test-AppEnvironment $Child.FullName $InstallRoot)) { return "condaEnv" }
        }
        "pixiHome" {
            if ($dir -and $name -eq "bin") { return "pixiBin" }
            if ($dir -and $name -eq "envs") { return "envs" }
            if (-not $dir -and $name -eq "config.toml") { return "file" }
        }
        "pixiBin" { if (-not $dir -and $name -eq "pixi.exe") { return "file" } }
        "startMenu" {
            if (-not $dir -and $name -match '^MSYS2 (MSYS|MINGW32|MINGW64|UCRT64|CLANG64|CLANGARM64)\.lnk$') { return "file" }
        }
    }
    return $null
}
