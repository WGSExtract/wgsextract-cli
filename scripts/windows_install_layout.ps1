[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Record', 'RecordPixi', 'RemoveProject', 'RemovePixi', 'RemoveCaches', 'RemoveTree', 'ValidatePath')]
    [string]$Action,
    [string]$Root = $PWD.ProviderPath,
    [string]$Path,
    [switch]$PathEntryAdded,
    [switch]$KeepEnvironments,
    [switch]$KeepCache
)

$ErrorActionPreference = 'Stop'

function Test-RedirectingReparsePoint($Item) {
    if (-not ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    if ($Item.LinkType -or [IO.Path]::DirectorySeparatorChar -ne '\') { return $true }
    # OneDrive placeholders are reparse points, but only the cloud tags are
    # known not to redirect traversal. Refuse an unreadable or unknown tag.
    if (-not ('WGSE.FileTags' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace WGSE {
    public static class FileTags {
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct FindData {
            public uint Attributes, CreatedLow, CreatedHigh, AccessedLow, AccessedHigh;
            public uint ModifiedLow, ModifiedHigh, SizeHigh, SizeLow, ReparseTag, Reserved;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string Name;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)] public string ShortName;
        }
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        private static extern IntPtr FindFirstFile(string path, out FindData data);
        [DllImport("kernel32.dll")]
        private static extern bool FindClose(IntPtr handle);
        public static bool IsCloudPlaceholder(string path) {
            FindData data;
            IntPtr handle = FindFirstFile(path, out data);
            if (handle == new IntPtr(-1)) return false;
            FindClose(handle);
            return (data.ReparseTag & 0xFFFF0FFFu) == 0x9000001Au;
        }
    }
}
'@
    }
    return -not [WGSE.FileTags]::IsCloudPlaceholder($Item.FullName)
}

function Get-FullPath([string]$Value) {
    if ([IO.Path]::DirectorySeparatorChar -eq '\') {
        $Value = $Value.Replace('/', '\')
        if ($Value -match '^\\\\[?.]\\|^[A-Za-z]:(?!\\)|^\\(?!\\)') {
            throw "Refusing an ambiguous Windows path: $Value"
        }
    }
    if (-not [IO.Path]::IsPathRooted($Value)) {
        $Value = Join-Path $Root $Value
    }
    $resolved = [IO.Path]::GetFullPath($Value)
    if ($resolved -ne [IO.Path]::GetPathRoot($resolved)) { return $resolved.TrimEnd('\', '/') }
    return $resolved
}

function Assert-PlainPath([string]$Target) {
    for ($current = $Target; $current; $current = [IO.Path]::GetDirectoryName($current)) {
        $item = Get-Item -LiteralPath $current -Force -ErrorAction SilentlyContinue
        if ($item -and (Test-RedirectingReparsePoint $item)) {
            throw "Refusing to use a path through a reparse point: $Target"
        }
    }
}

function Assert-RemovalPath([string]$Target) {
    $trim = $Target.TrimEnd('\', '/')
    $blocked = @([IO.Path]::GetPathRoot($Target), $Root, $env:USERPROFILE,
        $env:LOCALAPPDATA, $env:APPDATA, $env:SystemRoot, $env:ProgramFiles,
        ${env:ProgramFiles(x86)}, $env:ProgramData)
    if ($env:USERPROFILE) { $blocked += Join-Path $env:USERPROFILE 'wgs-extract' }
    foreach ($entry in $blocked) {
        if (-not $entry) { continue }
        $protected = (Get-FullPath $entry).TrimEnd('\', '/')
        # A custom folder must never contain a protected folder either.
        if ($trim -ieq $protected -or $protected.StartsWith(
            ($trim + [IO.Path]::DirectorySeparatorChar), [StringComparison]::OrdinalIgnoreCase)) {
            throw "Refusing to remove a protected path: $Target"
        }
    }
    if ($env:USERPROFILE) {
        $workspace = Join-Path (Get-FullPath $env:USERPROFILE) 'wgs-extract'
        if ($trim.StartsWith(($workspace + [IO.Path]::DirectorySeparatorChar), [StringComparison]::OrdinalIgnoreCase)) {
            throw "Refusing to remove a path inside the users workspace: $Target"
        }
    }
    Assert-PlainPath $Target
}

function Remove-PlainTree([string]$Target, [switch]$PixiCache) {
    Assert-RemovalPath $Target
    if (-not (Test-Path -LiteralPath $Target)) { return }
    if (-not (Test-Path -LiteralPath $Target -PathType Container)) {
        throw "Expected a directory: $Target"
    }
    # Do not recurse into a junction or symlink, including on PowerShell 5.1.
    $pending = New-Object 'System.Collections.Generic.Stack[object]'
    $pending.Push(@{ Path = $Target; DisposableEnvs = $false })
    while ($pending.Count) {
        $directory = $pending.Pop()
        foreach ($item in Get-ChildItem -LiteralPath $directory.Path -Force) {
            if (Test-RedirectingReparsePoint $item) {
                throw "Refusing to remove a directory containing a reparse point: $($item.FullName)"
            }
            if ($item.PSIsContainer) {
                if ($PixiCache -and -not $directory.DisposableEnvs -and $item.Name -ieq 'conda-meta') {
                    Write-Host "Keeping Pixi cache containing a project environment: $Target"
                    return
                }
                $pending.Push(@{ Path = $item.FullName; DisposableEnvs = $directory.DisposableEnvs -or
                    ($directory.Path -eq $Target -and $item.Name -ieq 'cached-envs-v0') })
            }
        }
    }
    Write-Host "Removing: $Target"
    Remove-Item -LiteralPath $Target -Recurse -Force
}

function Remove-EmptyDirectory([string]$Target) {
    if (Test-Path -LiteralPath $Target -PathType Container) {
        if (-not (Get-ChildItem -LiteralPath $Target -Force | Select-Object -First 1)) {
            [IO.Directory]::Delete($Target)
        }
    }
}

function Remove-PixiCache([string]$Target) {
    Assert-RemovalPath $Target
    if (Test-Path -LiteralPath $Target -PathType Container) {
        $unexpected = Get-ChildItem -LiteralPath $Target -Force |
            Where-Object Name -NotIn @('cached-envs-v0', 'conda-pypi-mapping', 'pkgs', 'rattler', 'repodata', 'uv-cache') |
            Select-Object -First 1
        if ($unexpected) {
            Write-Host "Keeping Pixi cache containing an unexpected entry: $($unexpected.FullName)"
            return
        }
    }
    Remove-PlainTree $Target -PixiCache
}

# Installs share the large entries of the CLI's cache folder. Each keeps a record
# there of those it uses (src/wgsextract_cli/core/cache_records.py describes the
# layout), so this install's can go without taking another install's.
function Remove-OwnCacheEntries {
    $cacheHome = $env:XDG_CACHE_HOME
    if (-not $cacheHome) {
        if (-not $env:USERPROFILE) { return }
        $cacheHome = Join-Path $env:USERPROFILE '.cache'
    } elseif ($cacheHome -match '^~(?=[\\/]|$)' -and $env:USERPROFILE) {
        $cacheHome = $env:USERPROFILE + $cacheHome.Substring(1)
    }
    $cacheHome = Get-FullPath $cacheHome
    $cache = Join-Path $cacheHome 'wgsextract'
    $installs = Join-Path $cache 'installs'
    if (-not (Test-Path -LiteralPath $installs -PathType Container)) { return }
    try { Assert-PlainPath $installs } catch {
        Write-Host "Keeping cached data, which is reached through a link: $cache"
        return
    }
    $own = Get-CacheRecords $installs | Where-Object {
        $rootFile = Join-Path $_.FullName 'install-root'
        (Test-Path -LiteralPath $rootFile -PathType Leaf) -and
            (Test-SamePath ([IO.File]::ReadAllText($rootFile).TrimEnd("`r", "`n")) $Root)
    } | Select-Object -First 1
    if (-not $own) { return }
    $guard = Join-Path $installs 'records.guard'
    # The lock keeps other installs from recording an entry between the check for
    # their records and its removal.
    $lock = Open-CacheRecordsLock $guard
    try {
        Remove-RecordedCacheEntries $cache $own
        $createdHome = Test-Path -LiteralPath (Join-Path $own.FullName 'created-cache-home') -PathType Leaf
        Remove-PlainTree $own.FullName
    } finally { $lock.Dispose() }
    if (-not (Get-CacheRecords $installs)) {
        # Fails, as it should, while another install waits for the lock or has it.
        try { [IO.File]::Delete($guard) } catch { Write-Host "Keeping: $guard" }
    }
    foreach ($area in Get-ChildItem -LiteralPath $cache -Directory -Force) {
        if (-not (Test-RedirectingReparsePoint $area)) { Remove-EmptyDirectory $area.FullName }
    }
    Remove-EmptyDirectory $cache
    if ($createdHome) { Remove-EmptyDirectory $cacheHome }
}

function Get-CacheRecords([string]$Installs) {
    Get-ChildItem -LiteralPath $Installs -Directory -Force | Where-Object { -not (Test-RedirectingReparsePoint $_) }
}

# The first byte, as Python's msvcrt.locking locks it. .NET's byte locks elsewhere
# are not the flock that Python takes, but an unshared file is.
function Open-CacheRecordsLock([string]$Guard) {
    Assert-PlainPath $Guard
    $windows = [IO.Path]::DirectorySeparatorChar -eq '\'
    $share = if ($windows) { 'ReadWrite' } else { 'None' }
    for ($attempt = 1; ; $attempt++) {
        $file = $null
        try {
            $file = [IO.File]::Open($Guard, 'OpenOrCreate', 'ReadWrite', $share)
            if ($windows) { $file.Lock(0, 1) }
            return $file
        } catch {
            if ($file) { $file.Dispose() }
            if ($attempt -ge 60) { throw "Could not lock the records of cached data in ${Guard}: $_" }
            Start-Sleep -Milliseconds 500
        }
    }
}

function Remove-RecordedCacheEntries([string]$Cache, $Own) {
    $others = @(Get-CacheRecords $Own.Parent.FullName | Where-Object { $_.FullName -ne $Own.FullName })
    $failed = $false
    foreach ($area in Get-ChildItem -LiteralPath $Own.FullName -Directory -Force) {
        if (Test-RedirectingReparsePoint $area) { continue }
        foreach ($use in Get-ChildItem -LiteralPath $area.FullName -File -Force) {
            # Named by a file in the record, an entry is <cache>\<area>\<name>.
            $relative = Join-Path $area.Name $use.Name
            $entry = Join-Path $Cache $relative
            if ($use.Length) {
                Write-Host "Keeping cached data no install recorded saving: $entry"
                continue
            }
            $running = Join-Path 'running' $area.Name
            $users = @($others | Where-Object {
                (Test-Path -LiteralPath (Join-Path $_.FullName $relative)) -or
                    (Get-ChildItem -LiteralPath (Join-Path $_.FullName $running) -Force -ErrorAction SilentlyContinue)
            })
            if ($users.Count) {
                Write-Host "Keeping cached data another install uses: $entry"
                continue
            }
            try { Assert-RemovalPath $entry } catch {
                Write-Host "Keeping cached data: $_"
                continue
            }
            try {
                if (Test-Path -LiteralPath $entry -PathType Leaf) {
                    Write-Host "Removing: $entry"
                    Remove-Item -LiteralPath $entry -Force
                } else { Remove-PlainTree $entry }
            } catch {
                # Its record stays, so another try can finish.
                [Console]::Error.WriteLine("Could not remove cached data ${entry}: $_")
                $failed = $true
            }
        }
    }
    if ($failed) { throw "Some of this install's cached data in $Cache could not be removed." }
}

function Test-SamePath([string]$Left, [string]$Right) {
    if (-not $Left -or -not $Right) { return $false }
    # Pixi and NTFS can report extended paths. Only normalize that prefix
    # for comparisons, and only if it cannot change the path's identity.
    if ($Left -match '^\\\\\?\\[A-Za-z]:\\') {
        if ($Left -match '[. ](?:\\|$)') { return $false }
        $Left = $Left.Substring(4)
    }
    return (Get-FullPath $Left) -ieq (Get-FullPath $Right)
}

function Test-ContainsPath([string]$Parent, [string]$Child) {
    if (-not $Parent -or -not $Child) { return $false }
    $base = (Get-FullPath $Parent).TrimEnd('\', '/')
    $target = (Get-FullPath $Child).TrimEnd('\', '/')
    return $base -ieq $target -or $target.StartsWith(
        ($base + [IO.Path]::DirectorySeparatorChar), [StringComparison]::OrdinalIgnoreCase)
}

function Write-InstallLayout([string]$File, $Layout) {
    # Emit only JSON scalars; Windows PowerShell 5.1 can serialize values
    # copied from a deserialized object as {} instead of an absent value.
    @{
        root = [string]$Layout.root
        cache = [string]$Layout.cache
        envs = [string]$Layout.envs
        ownedCache = $Layout.ownedCache -is [bool] -and $Layout.ownedCache
        ownedPixi = [string]$Layout.ownedPixi
        pixiCandidate = [string]$Layout.pixiCandidate
        ownsPixiHome = $Layout.ownsPixiHome -is [bool] -and $Layout.ownsPixiHome
        newPixiHome = $Layout.newPixiHome -is [bool] -and $Layout.newPixiHome
        ownedPixiPathEntry = $Layout.ownedPixiPathEntry -is [bool] -and $Layout.ownedPixiPathEntry
        ownedDefaultCache = [string]$Layout.ownedDefaultCache
        ownedDefaultCacheParent = [string]$Layout.ownedDefaultCacheParent
    } | ConvertTo-Json -Depth 2 | Set-Content -LiteralPath $File -Encoding UTF8
}

function Test-ProjectEnvironments([string]$Envs, [string]$Manifest) {
    Assert-PlainPath $Envs
    if (-not (Test-Path -LiteralPath $Envs -PathType Container)) { return $false }
    $entries = @(Get-ChildItem -LiteralPath $Envs -Force)
    if (-not $entries.Count) { return $false }
    foreach ($entry in $entries) {
        $metadata = Join-Path $entry.FullName 'conda-meta/pixi'
        if (-not $entry.PSIsContainer) { return $false }
        Assert-PlainPath $metadata
        if (-not (Test-Path -LiteralPath $metadata -PathType Leaf)) { return $false }
        $record = Get-Content -LiteralPath $metadata -Raw | ConvertFrom-Json
        if (-not (Test-SamePath $record.manifest_path $Manifest)) { return $false }
    }
    return $true
}

function Remove-UserPixiPath([string]$Bin) {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
    if (-not $key) { return }
    try {
        $current = $key.GetValue('Path', $null, 'DoNotExpandEnvironmentNames')
        if (-not $current) { return }
        $kind = $key.GetValueKind('Path')
        $kept = foreach ($entry in ($current -split ';')) {
            if ($entry) {
                try { $normalized = [IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables($entry)).TrimEnd('\') }
                catch { $normalized = $entry.TrimEnd('\') }
                if ($normalized -ieq $Bin) { continue }
            }
            $entry
        }
        $replacement = $kept -join ';'
        if ($replacement -cne $current) {
            $key.SetValue('Path', $replacement, $kind)
            [Environment]::SetEnvironmentVariable('WGSEXTRACT_UNINSTALL_NOTIFY', $null, 'User')
            Write-Host "Removed from user PATH: $Bin"
        }
    } finally { $key.Dispose() }
}

$Root = [IO.Path]::GetFullPath($Root)
if ($Action -eq 'ValidatePath') {
    if (-not $Path) { $Path = $env:TARGET_PATH }
    if ($Path) { Assert-PlainPath (Get-FullPath $Path) }
    return
}
if ($Action -eq 'RemoveTree') {
    if (-not $Path) { $Path = $env:TARGET_DIR }
    if (-not $Path) { throw 'A directory is required.' }
    Remove-PlainTree (Get-FullPath $Path)
    return
}
if ($Action -eq 'RemoveCaches') {
    Remove-OwnCacheEntries
    return
}

$layoutFile = Join-Path $Root 'tmp/.wgse-windows-install.json'
Assert-PlainPath $layoutFile
$layout = $null
if (Test-Path -LiteralPath $layoutFile -PathType Leaf) {
    $layout = Get-Content -LiteralPath $layoutFile -Raw | ConvertFrom-Json
    if ($layout.root -ine $Root) { throw 'The Windows install layout belongs to another installation.' }
}
[string]$homePath = if ($env:PIXI_HOME) { Get-FullPath $env:PIXI_HOME }
    elseif ($env:USERPROFILE) { Get-FullPath (Join-Path $env:USERPROFILE '.pixi') }
$exe = if ($homePath) { Get-FullPath (Join-Path $homePath 'bin/pixi.exe') }
$defaultCache = if ($env:LOCALAPPDATA) {
    Join-Path $env:LOCALAPPDATA 'rattler/cache'
}
$defaultCacheParent = if ($defaultCache) { Split-Path -Parent $defaultCache }

if ($Action -eq 'RemovePixi') {
    if (-not $homePath) { throw 'Set PIXI_HOME or USERPROFILE before removing Pixi.' }
    $bin = Join-Path $homePath 'bin'
    Assert-RemovalPath $homePath
    Assert-PlainPath $exe
    if (-not $layout -or -not (Test-SamePath $layout.ownedPixi $exe)) {
        Write-Host "Keeping Pixi and its PATH entry; this installer did not record creating $exe."
        return
    }
    $hasExe = Test-Path -LiteralPath $exe -PathType Leaf
    $otherBin = if (Test-Path -LiteralPath $bin -PathType Container) {
        Get-ChildItem -LiteralPath $bin -Force | Where-Object {
            $_.Name -ine 'pixi.exe' -or $_.PSIsContainer
        } | Select-Object -First 1
    }
    $otherHome = if (Test-Path -LiteralPath $homePath -PathType Container) {
        Get-ChildItem -LiteralPath $homePath -Force | Where-Object {
            if ($_.Name -ieq 'bin' -and $_.PSIsContainer) { return $false }
            # Pixi initializes this directory even if the user never creates a
            # global environment. Only its empty, ordinary directory is disposable.
            if ($_.Name -ieq 'envs' -and $_.PSIsContainer -and -not (Test-RedirectingReparsePoint $_)) {
                return [bool](Get-ChildItem -LiteralPath $_.FullName -Force | Select-Object -First 1)
            }
            return $true
        } | Select-Object -First 1
    }
    if ($otherBin -or $otherHome -or $layout.ownsPixiHome -isnot [bool] -or -not $layout.ownsPixiHome) {
        Write-Host "Keeping shared Pixi home and its PATH entry; removing only $exe."
        if ($hasExe) { Remove-Item -LiteralPath $exe -Force }
        return
    }
    if ($hasExe) { Remove-Item -LiteralPath $exe -Force }
    Remove-EmptyDirectory $bin
    Remove-EmptyDirectory (Join-Path $homePath 'envs')
    Remove-EmptyDirectory $homePath
    if (Test-Path -LiteralPath $homePath) {
        Write-Host "Keeping Pixi's PATH entry because its home still contains files: $homePath"
        return
    }
    if ($layout.ownedPixiPathEntry -is [bool] -and $layout.ownedPixiPathEntry) {
        Remove-UserPixiPath $bin
    }
    if (-not $KeepCache -and $defaultCache -and $layout.ownedDefaultCache -ieq $defaultCache) {
        Remove-PixiCache $defaultCache
        if ($layout.ownedDefaultCacheParent -ieq $defaultCacheParent) {
            Remove-EmptyDirectory $defaultCacheParent
        }
    }
    return
}

if ($Action -eq 'RecordPixi') {
    if (-not $layout -or -not (Test-SamePath $Path $exe) -or -not (Test-SamePath $layout.pixiCandidate $exe)) {
        throw 'Cannot record Pixi ownership without a matching install layout.'
    }
    # The boolean is bound to the exact executable confirmed above. An
    # already-present home only becomes eligible if previously owned.
    $layout.ownedPixi = $exe
    $layout.pixiCandidate = ''
    $layout.ownsPixiHome = ($layout.ownsPixiHome -is [bool] -and $layout.ownsPixiHome) -or
        ($layout.newPixiHome -is [bool] -and $layout.newPixiHome)
    $layout.newPixiHome = $false
    $layout.ownedPixiPathEntry = ($layout.ownedPixiPathEntry -is [bool] -and $layout.ownedPixiPathEntry) -or [bool]$PathEntryAdded
    Write-InstallLayout $layoutFile $layout
    return
}

if ($Action -eq 'Record') {
    $cache = Get-FullPath $env:PIXI_CACHE_DIR
    $envs = Get-FullPath $env:PIXI_PROJECT_ENVIRONMENT_DIR
    Assert-RemovalPath $cache
    Assert-RemovalPath $envs
    $ownedCache = (-not (Test-Path -LiteralPath $cache)) -or
        ($layout -and $layout.cache -ieq $cache -and $layout.ownedCache)
    $ownedPixi = if ($layout -and (Test-SamePath $layout.ownedPixi $exe)) { $exe }
    $pixiCandidate = if ($exe -and -not (Test-Path -LiteralPath $exe)) { $exe }
    if ($pixiCandidate) { Assert-PlainPath $homePath }
    $ownsPixiHome = $ownedPixi -and ($layout.ownsPixiHome -is [bool] -and $layout.ownsPixiHome)
    $newPixiHome = $homePath -and -not (Test-Path -LiteralPath $homePath)
    $ownedDefaultCache = if ($defaultCache -and ((-not (Test-Path -LiteralPath $defaultCache)) -or
        ($layout -and $layout.ownedDefaultCache -ieq $defaultCache))) { $defaultCache }
    $ownedDefaultCacheParent = if ($defaultCacheParent -and ((-not (Test-Path -LiteralPath $defaultCacheParent)) -or
        ($layout -and $layout.ownedDefaultCacheParent -ieq $defaultCacheParent))) { $defaultCacheParent }
    $record = @{ root = $Root; cache = $cache; envs = $envs; ownedCache = $ownedCache;
        ownedPixi = $ownedPixi; pixiCandidate = $pixiCandidate; ownsPixiHome = $ownsPixiHome;
        newPixiHome = $newPixiHome; ownedDefaultCache = $ownedDefaultCache;
        ownedDefaultCacheParent = $ownedDefaultCacheParent;
        ownedPixiPathEntry = $ownedPixi -and ($layout.ownedPixiPathEntry -is [bool] -and $layout.ownedPixiPathEntry) }
    New-Item -ItemType Directory -Path (Split-Path -Parent $layoutFile) -Force | Out-Null
    Write-InstallLayout $layoutFile $record
    return
}

$manifest = Join-Path $Root 'pixi.toml'
$recordedCache = if ($layout) { $layout.cache }
if (-not $KeepEnvironments) {
    $shared = Join-Path $Root '.pixi/envs'
    $linksParent = Split-Path -Parent $shared
    Assert-PlainPath $linksParent
    $link = Get-Item -LiteralPath $shared -Force -ErrorAction SilentlyContinue
    $recognizedLink = $false
    $detachedRoot = if ($layout) { $layout.envs } else { Join-Path $Root 'tmp/pixi-envs/windows' }
    Assert-RemovalPath $detachedRoot
    if (Test-Path -LiteralPath $detachedRoot -PathType Container) {
        foreach ($project in Get-ChildItem -LiteralPath $detachedRoot -Directory -Force) {
            if (Test-RedirectingReparsePoint $project) {
                throw "Refusing to remove through a reparse point: $($project.FullName)"
            }
            $unexpected = Get-ChildItem -LiteralPath $project.FullName -Force | Where-Object {
                $_.Name -ne 'envs' -and ($_.PSIsContainer -or $_.Name -notin @('.gitignore', '.condapackageignore'))
            } | Select-Object -First 1
            $projectEnvs = Join-Path $project.FullName 'envs'
            if (Test-ProjectEnvironments $projectEnvs $manifest) {
                $matchesLink = $false
                if ($link -and (Test-RedirectingReparsePoint $link) -and
                    @(foreach ($target in $link.Target) { if (Test-SamePath $target $projectEnvs) { $target } }).Count) {
                    $matchesLink = $true
                    $recognizedLink = $true
                }
                # Remove any owned cache separately, never as a side effect of
                # deleting its parent environment (the cache may be shared).
                if (Test-ContainsPath $project.FullName $recordedCache) {
                    Write-Host "Keeping environments that contain the recorded Pixi cache: $($project.FullName)"
                    continue
                }
                if ($unexpected) { continue }
                if ($matchesLink) {
                    [IO.Directory]::Delete($shared)
                    $link = $null
                }
                Remove-PlainTree $project.FullName
            }
        }
        if (-not $layout -or $detachedRoot -ieq (Join-Path $Root 'tmp/pixi-envs/windows')) {
            Remove-EmptyDirectory $detachedRoot
        }
    }
    if ($link -and (Test-RedirectingReparsePoint $link) -and -not $recognizedLink) {
        throw "Refusing to remove an unexpected Pixi environments link: $shared"
    }
    if ((-not $link -or -not (Test-RedirectingReparsePoint $link)) -and
        (Test-ProjectEnvironments $shared $manifest)) {
        if (Test-ContainsPath $shared $recordedCache) {
            Write-Host "Keeping environments that contain the recorded Pixi cache: $shared"
        } else {
            Remove-PlainTree $shared
        }
    }
}
if (-not $KeepCache) {
    if ($layout -and $layout.ownedCache) {
        $cache = $layout.cache
    } elseif ($layout) {
        Write-Host "Keeping pre-existing Pixi cache: $($layout.cache)"
    }
    if ($cache) {
        if ((Test-ContainsPath $cache $layout.envs) -or (Test-ContainsPath $cache (Join-Path $Root '.pixi/envs'))) {
            Write-Host "Keeping Pixi cache containing the environments directory: $cache"
        } else {
            Remove-PixiCache $cache
        }
    }
}
