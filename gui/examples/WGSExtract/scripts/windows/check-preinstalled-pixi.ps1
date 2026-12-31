# Reports the Pixi and MSYS2 that setup finds. install_windows.bat reuses a Pixi
# on PATH or in ~\.pixi (updating one owned by WGS Extract when older than required)
# and installs one into ~\.pixi otherwise; $env:PIXI overrides the Pixi that
# commands run with, so an unusable one fails here.
$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "install-ownership.ps1")

function Test-ManagedPixi {
    param([string]$Executable)
    $item = Get-Item -LiteralPath $Executable -Force -ErrorAction SilentlyContinue
    if (-not $item -or $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        return $false
    }
    $binDir = Split-Path -Parent $Executable
    $pixiHome = if ($binDir) { Split-Path -Parent $binDir } else { $null }
    if (-not $binDir -or -not $pixiHome -or ((Split-Path -Leaf $binDir) -ine "bin")) {
        return $false
    }
    foreach ($dir in @($binDir, $pixiHome)) {
        $dirItem = Get-Item -LiteralPath $dir -Force -ErrorAction SilentlyContinue
        if (-not $dirItem -or -not $dirItem.PSIsContainer -or ($dirItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            return $false
        }
    }
    $scriptsRoot = Split-Path -Parent $PSScriptRoot
    $bundleRoot = if ($env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE) {
        $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE
    } else {
        Split-Path -Parent $scriptsRoot
    }
    $runtimeCandidates = @()
    if ($env:WGSEXTRACT_INSTALL_DIR) { $runtimeCandidates += $env:WGSEXTRACT_INSTALL_DIR }
    if ($env:WGSEXTRACT_GUI_APP_DATA) {
        $runtimeCandidates += (Join-Path $env:WGSEXTRACT_GUI_APP_DATA "runtime\wgsextract-cli")
    }
    $runtimeCandidates += (Join-Path $bundleRoot "runtime\wgsextract-cli")
    foreach ($runtimeRoot in $runtimeCandidates) {
        $installId = Read-SetupInstallId $runtimeRoot
        if ($installId -and (Test-SetupDirectoryOwner $pixiHome $installId)) {
            return $true
        }
    }
    return $false
}

function Assert-PixiVersion {
    param(
        [string]$Executable,
        [switch]$AllowManagedUpdate
    )
    $minimum = (Get-Content -LiteralPath (Join-Path $PSScriptRoot "..\pixi-minimum-version.txt") -Raw).Trim()
    $installed = & $Executable --version
    if ($LASTEXITCODE -ne 0 -or "$installed" -notmatch '^pixi ([0-9]+\.[0-9]+\.[0-9]+)$' -or
        [version]$Matches[1] -lt [version]$minimum) {
        if ($AllowManagedUpdate -and (Test-ManagedPixi -Executable $Executable)) {
            Write-Host "Found WGS Extract-managed Pixi ($installed at $Executable; requires >=$minimum). Setup will update it."
            return $false
        }
        throw "Pixi >=$minimum is required; found $installed at $Executable. Update that Pixi installation (for example with 'pixi self-update'), then rerun setup. Your Pixi installation was not changed."
    }
    return $true
}

function Report-Pixi {
    if ($env:PIXI) {
        if (-not (Test-Path -LiteralPath $env:PIXI -PathType Leaf)) {
            [Console]::Error.WriteLine("PIXI is set but is not a file: $env:PIXI")
            exit 1
        }
        $null = Assert-PixiVersion -Executable $env:PIXI
        Write-Host "Commands will run with the Pixi set in PIXI: $env:PIXI"
        return
    }
    $command = Get-Command pixi -ErrorAction SilentlyContinue
    if ($command) {
        if (Assert-PixiVersion -Executable $command.Source -AllowManagedUpdate) {
            Write-Host "Setup will reuse the Pixi on PATH: $($command.Source)"
        }
        return
    }
    # Pixi's home: PIXI_HOME (Pixi's own setting), then ~\.pixi.
    foreach ($pixiHome in @($env:PIXI_HOME, (Join-Path $HOME ".pixi"))) {
        if (-not $pixiHome) { continue }
        $homePixi = Join-Path $pixiHome "bin\pixi.exe"
        if (Test-Path -LiteralPath $homePixi -PathType Leaf) {
            if (Assert-PixiVersion -Executable $homePixi -AllowManagedUpdate) {
                Write-Host "Setup will reuse the Pixi in ${pixiHome}: $homePixi"
            }
            return
        }
    }
    $installHome = if ($env:PIXI_HOME) { $env:PIXI_HOME } else { Join-Path $HOME ".pixi" }
    Write-Host "Pixi is not pre-installed; setup will install it into $installHome."
}

function Report-Msys2 {
    $candidates = @()
    . (Join-Path $PSScriptRoot "wgsextract-msys2.ps1")
    $roots = @(Get-WGSExtractMsys2Root)
    foreach ($root in $roots) {
        if ($root -and (Test-Path -LiteralPath (Join-Path $root "usr\bin\pacman.exe") -PathType Leaf)) {
            $candidates += $root
        }
    }
    $pacmanCmd = Get-Command pacman.exe -ErrorAction SilentlyContinue
    if ($pacmanCmd) {
        $root = (Resolve-Path (Join-Path (Split-Path -Parent $pacmanCmd.Source) "..\..")).Path.TrimEnd('\')
        if ($candidates -notcontains $root) { $candidates += $root }
    }
    if ($candidates.Count -gt 0) {
        Write-Host "MSYS2 is pre-installed: $($candidates[0])"
    } else {
        Write-Host "MSYS2 is not pre-installed; setup will install it if needed."
    }
}

# Like the rest of this script (exit 1 above, exit 0 below), a failure is
# reported by exit code: print only the error's message, not PowerShell's
# error record, and exit 1.
trap {
    [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
    exit 1
}

Report-Pixi
Report-Msys2
exit 0
