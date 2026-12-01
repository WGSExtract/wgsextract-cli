$ErrorActionPreference = 'Stop'
$pixi = (Get-Command pixi -CommandType Application | Select-Object -First 1).Source
$pixiVersion = & $pixi --version
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$safeCache = "$pixiVersion" -match '^pixi (\d+\.\d+\.\d+)(?:\+[0-9A-Za-z.-]+)?$' -and
    [version]$Matches[1] -ge [version]'0.84.1'
$manifest = Join-Path $PWD.Path 'pixi.toml'
$packages = Join-Path $env:PIXI_CACHE_DIR 'pkgs'
# Don't trust entries that might already have been mislabeled by older Pixi.
$installCache = Join-Path $packages 'wgse-v1'
# Keep the pins unchanged across both environment installs and their retries.
$lockPath = Join-Path $PWD.Path 'pixi.lock'
$lock = [IO.File]::Open($lockPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
try {
    if (-not $safeCache) {
        # Older Pixi can record the new hash before replacing an older cached
        # package with the same filename. Scope its cache to the lockfile.
        $sha256 = [Security.Cryptography.SHA256]::Create()
        try {
            $lockDigest = [BitConverter]::ToString($sha256.ComputeHash($lock)).Replace("-", "").ToLowerInvariant()
        }
        finally {
            $sha256.Dispose()
        }
        $installCache = Join-Path $packages $lockDigest
    }
    $env:PIXI_CACHE_DIR = $installCache
    $env:PIXI_CACHE_CONDA_PACKAGES_DIR = Join-Path $installCache 'pkgs'

    foreach ($environment in @('default', 'gatk')) {
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            # Windows PowerShell wraps redirected native stderr in ErrorRecords.
            # Print it as it arrives; use Pixi's exit code to decide whether to retry.
            $fetchFailed = $false
            $integrityFailed = $false
            $global:LASTEXITCODE = 1
            $ErrorActionPreference = 'Continue'
            & $pixi install --manifest-path $manifest --locked --color never -e $environment 2>&1 | ForEach-Object {
                if ($_ -is [System.Management.Automation.ErrorRecord]) {
                    $line = $_.ToString()
                    [Console]::Error.WriteLine($line)
                    if ($line -match 'failed to fetch [^\s]+\.conda\b') { $fetchFailed = $true }
                    if ($line -match 'invalid zip archive|hash mismatch when extracting') { $integrityFailed = $true }
                }
                else {
                    [Console]::WriteLine($_)
                }
            }
            $result = $global:LASTEXITCODE
            $ErrorActionPreference = 'Stop'
            if ($result -eq 0) { break }
            if (-not ($fetchFailed -and $integrityFailed) -or $attempt -eq 3) { exit $result }

            # Pixi checks the digest before publishing a newly extracted package.
            [Console]::Error.WriteLine("Retrying Pixi $environment installation after a package integrity error ($attempt/3).")
            Start-Sleep -Seconds (2 * $attempt)
        }
    }
}
finally {
    $lock.Dispose()
}
