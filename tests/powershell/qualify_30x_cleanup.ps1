#requires -Version 7.2
param([string]$Helpers, [string]$Root, [ValidateSet('initial-write', 'copy')][string]$Failure)
$ErrorActionPreference = 'Stop'
$Evidence = Join-Path $Root 'evidence'
$Threads = 1
$Machine = @{}
New-Item -ItemType Directory -Force $Evidence | Out-Null
. $Helpers
$script:SaveAttempt = ${function:Save-StepAttempt}
function Save-StepAttempt($Row, $AttemptDir, $Watch) {
    if ($Failure -eq 'initial-write' -and -not $script:Injected) {
        $script:Injected = $true
        # Retain the actual handles so collection cannot hide missing disposal.
        $script:LogStreams = @($OutStream, $ErrStream)
        New-Item -ItemType Directory (Join-Path $AttemptDir 'step.json') | Out-Null
        try { & $script:SaveAttempt $Row $AttemptDir $Watch }
        finally { Remove-Item (Join-Path $AttemptDir 'step.json') -Recurse }
    } else { & $script:SaveAttempt $Row $AttemptDir $Watch }
}
function Get-CimInstance($ClassName, $Property) {
    if ($ClassName -eq 'Win32_Process') {
        # A real asynchronous copy faults when its destination is closed.
        $OutStream.Dispose()
        return @()
    }
    return [pscustomobject]@{ TotalVisibleMemorySize = 64MB; FreePhysicalMemory = 60MB }
}
$Pwsh = (Get-Process -Id $PID).Path
try {
    Invoke-Step 'cleanup' @($Pwsh, '-NoProfile', '-Command', 'Start-Sleep -Milliseconds 300; [Console]::WriteLine("output")')
    throw 'Expected IO failure'
} catch { $_ | Out-String | Set-Content (Join-Path $Root 'caught.txt') }
foreach ($LogStream in $script:LogStreams) {
    if ($LogStream.CanWrite) { throw 'Log stream was not disposed after the write failure' }
}
foreach ($Name in @('stdout.log', 'stderr.log')) {
    $Path = Join-Path $Evidence "attempts/cleanup/0001/$Name"
    $Stream = [IO.File]::Open($Path, 'Open', 'ReadWrite', 'None')
    $Stream.Dispose()
}
$Summary = Get-Content (Join-Path $Evidence 'cleanup.step.json') -Raw | ConvertFrom-Json
if ($Summary.status -ne 'failed') { throw 'Failed step was not recorded' }
