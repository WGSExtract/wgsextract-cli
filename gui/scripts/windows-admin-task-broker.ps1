param(
    [Parameter(Mandatory = $true)][string]$QueueDirectory
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

function Write-ExitCodeAtomically {
    param(
        [string]$ExitCodePath,
        [int]$ExitCode
    )

    if (-not $ExitCodePath) {
        return
    }
    $tmpPath = "$ExitCodePath.tmp"
    [System.IO.File]::WriteAllText($tmpPath, ([string]$ExitCode), [System.Text.Encoding]::ASCII)
    Move-Item -LiteralPath $tmpPath -Destination $ExitCodePath -Force
}

function Write-BrokerFailure {
    param(
        [object]$Request,
        [string]$Message,
        [bool]$SynthesizeExitCode = $true
    )

    $stderrPath = if ($Request -and $Request.PSObject.Properties["stderrPath"]) { [string]$Request.stderrPath } else { "" }
    if ($stderrPath) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::AppendAllText($stderrPath, $Message + [Environment]::NewLine, $utf8NoBom)
    }
    if ($SynthesizeExitCode) {
        $exitCodePath = if ($Request -and $Request.PSObject.Properties["exitCodePath"]) { [string]$Request.exitCodePath } else { "" }
        if ($exitCodePath -and -not (Test-Path -LiteralPath $exitCodePath)) {
            Write-ExitCodeAtomically -ExitCodePath $exitCodePath -ExitCode 1
        }
    }
}

function Invoke-AdminRequest {
    param([string]$RequestPath)

    $request = $null
    $isCancellationAware = $false
    $launcherRan = $false
    try {
        $request = Get-Content -LiteralPath $RequestPath -Raw | ConvertFrom-Json
        if (-not $request.PSObject.Properties["launcherPath"] -or -not $request.launcherPath) {
            throw "Admin broker request is missing launcherPath."
        }
        $launcherPath = [string]$request.launcherPath
        $exitCodePath = if ($request.PSObject.Properties["exitCodePath"] -and $request.exitCodePath) { [string]$request.exitCodePath } else { "" }
        $cancelPath = if ($request.PSObject.Properties["cancelPath"] -and $request.cancelPath) { [string]$request.cancelPath } else { "" }
        $pidPath = if ($request.PSObject.Properties["pidPath"] -and $request.pidPath) { [string]$request.pidPath } else { "" }
        $isCancellationAware = [bool]($cancelPath -or $pidPath)
        if ($cancelPath -and (Test-Path -LiteralPath $cancelPath)) {
            if ($exitCodePath -and -not (Test-Path -LiteralPath $exitCodePath)) {
                Write-ExitCodeAtomically -ExitCodePath $exitCodePath -ExitCode 125
            }
            return
        }
        if (-not (Test-Path -LiteralPath $launcherPath -PathType Leaf)) {
            throw "Admin broker launcher script was not found: $launcherPath"
        }
        $launcherProbe = $null
        try {
            $launcherProbe = [System.IO.File]::Open(
                $launcherPath,
                [System.IO.FileMode]::Open,
                [System.IO.FileAccess]::Read,
                [System.IO.FileShare]::ReadWrite
            )
        }
        finally {
            if ($null -ne $launcherProbe) {
                $launcherProbe.Dispose()
            }
        }
        $powershellPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        if (-not (Test-Path -LiteralPath $powershellPath -PathType Leaf)) {
            throw "Admin broker PowerShell host was not found: $powershellPath"
        }
        $pushedLocation = $false
        if ($request.PSObject.Properties["workingDirectory"] -and $request.workingDirectory) {
            Push-Location -LiteralPath ([string]$request.workingDirectory)
            $pushedLocation = $true
        }
        try {
            & $powershellPath `
                -NoProfile `
                -NonInteractive `
                -ExecutionPolicy Bypass `
                -File $launcherPath
            $launcherRan = $true
            $exitCode = if ($LASTEXITCODE -is [int]) { $LASTEXITCODE } else { 0 }
            # Cancellation-aware launchers intentionally omit exitCodePath when elevated
            # child termination is unconfirmed; never synthesize an exit code after launch.
            if (-not $isCancellationAware -and $exitCodePath -and -not (Test-Path -LiteralPath $exitCodePath)) {
                Write-ExitCodeAtomically -ExitCodePath $exitCodePath -ExitCode $exitCode
            }
        }
        finally {
            if ($pushedLocation) {
                Pop-Location
            }
        }
    }
    catch {
        Write-BrokerFailure -Request $request -Message $_.Exception.Message -SynthesizeExitCode (-not ($isCancellationAware -and $launcherRan))
    }
}

New-Item -ItemType Directory -Force -Path $QueueDirectory | Out-Null
$pendingRequests = @(
    Get-ChildItem -LiteralPath $QueueDirectory -Filter "*.pending.json" -File -ErrorAction SilentlyContinue |
        Sort-Object CreationTimeUtc, Name
)

foreach ($pendingRequest in $pendingRequests) {
    $runningPath = [System.IO.Path]::ChangeExtension($pendingRequest.FullName, ".running.json")
    try {
        Move-Item -LiteralPath $pendingRequest.FullName -Destination $runningPath -ErrorAction Stop
    }
    catch {
        continue
    }
    try {
        Invoke-AdminRequest -RequestPath $runningPath
    }
    finally {
        Remove-Item -LiteralPath $runningPath -Force -ErrorAction SilentlyContinue
    }
}
