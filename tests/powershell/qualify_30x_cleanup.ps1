#requires -Version 7.2
param([string]$Helpers, [string]$Root, [ValidateSet('initial-write', 'copy')][string]$Failure)
$ErrorActionPreference = 'Stop'
$Evidence = Join-Path $Root 'evidence'
$Threads = 1
$Machine = @{}
New-Item -ItemType Directory -Force $Evidence | Out-Null
. $Helpers
$script:SaveAttempt = ${function:Save-StepAttempt}
$script:Injected = $null
function Save-StepAttempt($Row, $AttemptDir, $Watch) {
    if ($script:Failure -eq 'initial-write' -and -not $script:Injected) {
        $script:Injected = 'initial-write'
        # Retain the actual handles so collection cannot hide missing disposal.
        $script:LogStreams = @($OutStream, $ErrStream)
        New-Item -ItemType Directory (Join-Path $AttemptDir 'step.json') | Out-Null
        try { & $script:SaveAttempt $Row $AttemptDir $Watch }
        finally { Remove-Item (Join-Path $AttemptDir 'step.json') -Recurse }
    } else { & $script:SaveAttempt $Row $AttemptDir $Watch }
}
function Get-CimInstance($ClassName, $Property) {
    if ($ClassName -eq 'Win32_Process') {
        if ($script:Failure -eq 'copy' -and -not $script:Injected) {
            # A real asynchronous copy faults when its destination is closed.
            $script:LogStreams = @($OutStream, $ErrStream)
            $OutStream.Dispose()
            $script:Injected = 'copy'
        }
        return @()
    }
    return [pscustomobject]@{ TotalVisibleMemorySize = 64MB; FreePhysicalMemory = 60MB }
}
$Pwsh = (Get-Process -Id $PID).Path
try {
    Invoke-Step 'cleanup' @($Pwsh, '-NoProfile', '-Command', 'Start-Sleep -Milliseconds 300; [Console]::WriteLine("output")')
    throw 'Expected IO failure'
} catch { $_ | Out-String | Set-Content (Join-Path $Root 'caught.txt') }
if ($script:Injected -ne $script:Failure) {
    throw "Expected $script:Failure fault, injected $script:Injected"
}
if (@($script:LogStreams).Count -ne 2) { throw 'Expected both retained log streams' }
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
