#requires -Version 7.2
param(
    [string]$Helpers, [string]$Root,
    [ValidateSet('', 'throw-exited', 'null-exited', 'throw-live', 'null-live')][string]$UnavailableStartTime = '',
    [string]$ChildPython = ''
)
$ErrorActionPreference = 'Stop'
$Evidence = Join-Path $Root 'evidence'
$Threads = 2
$Machine = @{ cpu = 'OS boundary fixture'; cores = 2; logical_cpus = 2; ram_gib = 64; disk = 'SSD'; os = 'fixture'; build = 'fixture'; cli = 'fixture' }
New-Item -ItemType Directory -Force $Evidence | Out-Null
. $Helpers
# The OS is the only substituted boundary; commands are real child processes.
function Get-CimInstance {
    param($ClassName, $Property)
    if ($ClassName -eq 'Win32_Process') {
        if ($WorkingSetOverride) {
            # Supply the retry sample even if the child has already exited.
            return [pscustomobject]@{
                ProcessId = $Process.Id
                ParentProcessId = 0
                CreationDate = [DateTime]::UnixEpoch
                WorkingSetSize = $WorkingSetOverride
            }
        }
        $Target = if ($Process) { Get-Process -Id $Process.Id -ErrorAction SilentlyContinue } else { @() }
        $Target | Select-Object @{n='ProcessId';e={$_.Id}}, @{n='ParentProcessId';e={0}}, @{n='CreationDate';e={Get-ProcessStartTimeUtc $_}}, @{n='WorkingSetSize';e={$_.WorkingSet64}}
    } else {
        [pscustomobject]@{ TotalVisibleMemorySize = 64MB; FreePhysicalMemory = 60MB }
    }
}
$Pwsh = (Get-Process -Id $PID).Path
function Get-ChildCommand([string]$PythonCode, [string]$PwshCode) {
    if ($ChildPython) { return @($ChildPython, '-S', '-c', $PythonCode) }
    return @($Pwsh, '-NoProfile', '-Command', $PwshCode)
}
if ($UnavailableStartTime) {
    # Force the OS-property race without replacing the real child process or pipes.
    $ReadyPath = Join-Path $Root 'child-ready'
    if ($ChildPython) {
        $Child = Join-Path $Root 'metadata-child.py'
        @'
import pathlib, sys, time
pathlib.Path(sys.argv[1]).write_text('ready', encoding='utf-8')
mode = sys.argv[2]
if mode == 'stdout':
    print('captured stdout', flush=True)
    print('captured stderr', file=sys.stderr, flush=True)
elif mode == 'failure':
    print('fast failure', file=sys.stderr, flush=True)
    sys.exit(7)
elif mode == 'live':
    print('still running', file=sys.stderr, flush=True)
    time.sleep(10)
'@ | Set-Content $Child
        $MetaPrefix = @($ChildPython, '-S', '-u', $Child)
    } else {
        $Child = Join-Path $Root 'metadata-child.ps1'
        @'
param([string]$ReadyPath, [string]$Mode)
[IO.File]::WriteAllText($ReadyPath, 'ready')
switch ($Mode) {
    'stdout' { [Console]::WriteLine('captured stdout'); [Console]::Error.WriteLine('captured stderr') }
    'failure' { [Console]::Error.WriteLine('fast failure'); exit 7 }
    'live' { [Console]::Error.WriteLine('still running'); Start-Sleep -Seconds 10 }
}
'@ | Set-Content $Child
        $MetaPrefix = @($Pwsh, '-NoProfile', '-File', $Child)
    }
    $script:ChildProcessId = $null
    Update-TypeData -TypeName System.Diagnostics.Process -MemberType ScriptProperty -MemberName StartTime -Value {
        if ($null -eq $script:ChildProcessId) { $script:ChildProcessId = $this.Id }
        if ($this.Id -eq $script:ChildProcessId) {
            if ($UnavailableStartTime.EndsWith('exited')) {
                $this.WaitForExit()
            } else {
                # Exclude child startup from the exit-notification grace period.
                $Startup = [Diagnostics.Stopwatch]::StartNew()
                while (-not (Test-Path -LiteralPath $ReadyPath)) {
                    if ($Startup.Elapsed.TotalSeconds -gt 30) { throw 'Child readiness timed out' }
                    Start-Sleep -Milliseconds 10
                }
            }
        }
        if ($UnavailableStartTime.StartsWith('throw')) { throw 'Process start time is unavailable' }
        return $null
    } -Force
    try {
        Invoke-Step 'fast_stdout' ($MetaPrefix + @($ReadyPath, 'stdout'))
        Remove-Item -LiteralPath $ReadyPath
        $script:ChildProcessId = $null
        Invoke-Step 'fast_empty' ($MetaPrefix + @($ReadyPath, 'empty'))
        Remove-Item -LiteralPath $ReadyPath
        $script:ChildProcessId = $null
        try {
            Invoke-Step 'fast_failure' ($MetaPrefix + @($ReadyPath, 'failure'))
            throw 'Nonzero exit was accepted'
        } catch {
            if ($_ -notmatch 'exited 7') { throw }
        }
        if ($UnavailableStartTime.EndsWith('live')) {
            Remove-Item -LiteralPath $ReadyPath
            $script:ChildProcessId = $null
            try {
                Invoke-Step 'live_metadata_failure' ($MetaPrefix + @($ReadyPath, 'live'))
                throw 'Missing start time for a live process was accepted'
            } catch {
                if ($_ -notmatch 'start time is unavailable') { throw }
            }
        }
    } finally {
        Remove-TypeData -TypeName System.Diagnostics.Process
    }
    return
}
$Output = Join-Path $Root "space & apostrophe's.bam"
if ($ChildPython) {
    $Child = Join-Path $Root 'child.py'
    @'
import pathlib, sys
pathlib.Path(sys.argv[1]).write_text('public fixture', encoding='utf-8')
print(sys.argv[2])
'@ | Set-Content $Child
    Invoke-Step 'success' @($ChildPython, '-S', $Child, $Output, 'literal & "quotes"') @($Output)
} else {
    $Code = '[IO.File]::WriteAllText($args[0], "public fixture"); [Console]::WriteLine($args[1])'
    $Child = Join-Path $Root 'child.ps1'
    $Code | Set-Content $Child
    Invoke-Step 'success' @($Pwsh, '-NoProfile', '-File', $Child, $Output, 'literal & "quotes"') @($Output)
}
if ((Get-Content (Join-Path $Evidence 'attempts/success/0001/stdout.log') -Raw).Trim() -ne 'literal & "quotes"') {
    throw 'Argument quoting changed'
}
Push-Location $Root
try {
    Invoke-Step 'working_directory' (Get-ChildCommand 'import os; print(os.getcwd())' '[Console]::WriteLine([Environment]::CurrentDirectory)')
} finally { Pop-Location }
if ((Get-Content (Join-Path $Evidence 'attempts/working_directory/0001/stdout.log') -Raw).Trim() -ne $Root) {
    throw 'Child did not run in the selected PowerShell location'
}
Update-TypeData -TypeName System.Diagnostics.Process -MemberType ScriptProperty -MemberName StartTime -Value { [DateTime]::UnixEpoch } -Force
try {
    $WorkingSetOverride = 3GB
    try {
        Invoke-Step 'retry' (Get-ChildCommand 'import sys; print("first failure"); sys.exit(8)' 'Write-Output "first failure"; exit 8')
        throw 'Failed retry was accepted'
    } catch {
        if ($_ -notmatch 'exited 8') { throw }
    }
    $WorkingSetOverride = 1GB
    Invoke-Step 'retry' (Get-ChildCommand 'print("second success")' 'Write-Output "second success"')
} finally {
    $WorkingSetOverride = $null
    Remove-TypeData -TypeName System.Diagnostics.Process
}
$Original = Get-Content (Join-Path $Evidence 'success.step.json') -Raw
Invoke-Step 'success' (Get-ChildCommand 'import sys; sys.exit(9)' 'exit 9') @($Output)
if ((Get-Content (Join-Path $Evidence 'success.step.json') -Raw) -ne $Original) { throw 'Completed step reran' }
try {
    Invoke-Step 'failure' (Get-ChildCommand 'import sys; sys.exit(7)' 'exit 7')
    throw 'Nonzero exit was accepted'
} catch {
    if ($_ -notmatch 'exited 7') { throw }
}
Invoke-Step 'forced_missing_input' (Get-ChildCommand 'import sys; print("deliberately-missing.bam", file=sys.stderr); sys.exit(3)' '[Console]::Error.WriteLine("deliberately-missing.bam"); exit 3') -ExpectedFailure
Invoke-Step 'vcf_stats' (Get-ChildCommand 'print("SN\t0\tnumber of records:\t42")' 'Write-Output "SN`t0`tnumber of records:`t42"') -CountKind vcf
Invoke-Step 'bam_records' (Get-ChildCommand 'print("chr22\t50000\t10\t2"); print("*\t0\t0\t9")' 'Write-Output "chr22`t50000`t10`t2"; Write-Output "*`t0`t0`t9"') -CountKind bam
[IO.File]::WriteAllText($Output, 'changed')
try {
    [void](Test-Complete 'success')
    throw 'Changed output was accepted'
} catch {
    if ($_ -notmatch 'Completed output missing/changed') { throw }
}

# CIM snapshots model PID reuse and stale parent IDs, not the command runner.
$Start = [DateTime]::UtcNow.AddMinutes(-1)
function Snapshot($Id, $Parent, $Offset, $Bytes) {
    [pscustomobject]@{ ProcessId = $Id; ParentProcessId = $Parent; CreationDate = $Start.AddSeconds($Offset); WorkingSetSize = $Bytes }
}
$Known = @{ 10 = @{ created = $Start; last_seen = $Start } }
$Bytes = Get-ProcessTreeWorkingSet @(
    (Snapshot 12 11 2 300), (Snapshot 11 10 1 200), (Snapshot 10 0 0 100),
    (Snapshot 13 10 -1 9999),
    ([pscustomobject]@{ ProcessId = 17; ParentProcessId = 10; CreationDate = $null; WorkingSetSize = 9999 })
) $Known
if ($Bytes -ne 600) { throw "Did not include live descendants or included older stale child: $Bytes" }
$Bytes = Get-ProcessTreeWorkingSet @(
    (Snapshot 10 0 20 9999), (Snapshot 14 10 21 9999), (Snapshot 11 10 1 200),
    (Snapshot 12 11 2 300)
) $Known
if ($Bytes -ne 500) { throw "Reused root PID inflated memory: $Bytes" }
$Bytes = Get-ProcessTreeWorkingSet @(
    (Snapshot 11 0 30 9999), (Snapshot 15 11 31 9999), (Snapshot 12 11 2 300)
) $Known
if ($Bytes -ne 300) { throw "Reused child PID inflated memory: $Bytes" }
$Known[12].last_seen = $Start.AddSeconds(3)
$Bytes = Get-ProcessTreeWorkingSet @((Snapshot 16 12 4 9999)) $Known
if ($Bytes -ne 0) { throw 'Child created after its known parent disappeared was included' }
