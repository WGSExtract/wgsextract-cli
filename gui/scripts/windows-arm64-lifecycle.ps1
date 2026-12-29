# Checks for the native ARM64 run of validate-windows-tauri-lifecycle.ps1.

# Until the CLI installs on Windows ARM64 (#2950), Setup must stop at the CLI step with the installer's own
# message: any other failure, or a Setup that succeeds, means this expectation is out of date.
function Assert-CliSetupRefused {
    param(
        [Parameter(Mandatory = $true)]$Summary,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Output
    )

    $failed = @($Summary.results | Where-Object { $_.status -ne "ok" })
    $ids = ($failed | ForEach-Object { $_.id }) -join ", "
    if ($Summary.status -ne "failed" -or $ids -ne "install-wgsextract-windows") {
        throw "Setup should have refused only the CLI on Windows ARM64; status=$($Summary.status) failed=$ids"
    }
    if ($Output -notmatch 'Native Windows ARM64 \(win-arm64\) is not yet qualified\.') {
        throw "The CLI step failed without saying that Windows ARM64 isn't supported."
    }
}

# Every installed program and the running app must be ARM64. NSIS has no ARM64 target, so the installer and
# the uninstaller it writes are 32-bit x86 on every architecture.
function Assert-NativeArm64App {
    param(
        [Parameter(Mandatory = $true)][string]$Directory,
        [Parameter(Mandatory = $true)][int]$AppProcessId,
        [Parameter(Mandatory = $true)][string]$Report
    )

    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $AppProcessId")
    $running = @($children | ForEach-Object { $_.Name })
    $expected = @("wgsextractd.exe", "msedgewebview2.exe")
    foreach ($name in $expected) {
        if ($running -notcontains $name) { throw "The app isn't running $name; it runs: $($running -join ', ')" }
    }
    $audited = @($children | Where-Object { $_.Name -in $expected })
    Remove-Item -LiteralPath $Report -ErrorAction SilentlyContinue
    $audit = Join-Path $PSScriptRoot "..\..\scripts\audit_windows_arm64.ps1"
    $auditError = ""
    try {
        & $audit -Prefix $Directory -ProcessIds (@($AppProcessId) + @($audited.ProcessId)) -Report $Report
    } catch {
        $auditError = $_.Exception.Message
    }
    # The audit writes its report before it fails. Without one, it couldn't check everything.
    if (-not (Test-Path -LiteralPath $Report -PathType Leaf)) { throw $auditError }
    $result = Get-Content -LiteralPath $Report -Raw | ConvertFrom-Json
    $uninstaller = Join-Path $Directory "uninstall.exe"
    $uninstallerRows = @($result.files | Where-Object { $_.path -eq $uninstaller })
    if ($uninstallerRows.Count -ne 1 -or $uninstallerRows[0].machine -ne "014C") {
        throw "Expected one x86 (014C) uninstaller report row: $uninstaller"
    }
    $foreign = @($result.failures | Where-Object { $_ -ne $uninstaller })
    if ($foreign.Count -gt 0) { throw "Not native ARM64: $($foreign -join ', ')" }
    return "$(@($result.files).Count - 1) programs, processes: wgsextract-gui.exe, $($audited.Name -join ', ')"
}
