#requires -Version 7.2
param([string]$Script, [string]$Root, [string]$InstallDir, [string]$ChildPython, [switch]$ResumeSuccess)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force $InstallDir | Out-Null
'fixture' | Set-Content (Join-Path $InstallDir 'pixi.lock')
'fixture' | Set-Content (Join-Path $InstallDir 'pixi.toml')
$FakePixi = Join-Path $InstallDir 'pixi.cmd'
$Child = Join-Path $InstallDir 'pixi.py'
@'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
evidence = root / 'evidence'
for name in ('deps_check', 'samtools_version', 'bcftools_version', 'download_bam', 'download_bai', 'reference_bootstrap', 'reference_install', 'input_check', 'slice_extract', 'slice_index', 'input_records', 'slice_records'):
    (evidence / f'{name}.step.json').write_text(json.dumps({
        'status': 'complete', 'outputs': [], 'step': name, 'started_utc': '2026-01-01',
    }), encoding='utf-8')
if sys.argv[2] == 'True':
    (evidence / 'failure.txt').write_text('stale failure from previous attempt', encoding='utf-8')
else:
    (root / 'evidence.zip').mkdir(exist_ok=True)
print(sys.executable)
'@ | Set-Content $Child
# cmd.exe cannot launch the installed Store pwsh with pytest's isolated home.
# Keep the fake Pixi a native child without depending on another PowerShell launch.
"@echo off`r`n`"$ChildPython`" `"$Child`" `"$Root`" $ResumeSuccess" | Set-Content $FakePixi
function Get-Command {
    [CmdletBinding()]
    param([string]$Name)
    if ($Name -eq 'pixi.exe') { return [pscustomobject]@{ Source = $FakePixi } }
    Microsoft.PowerShell.Core\Get-Command @PSBoundParameters
}
function Get-CimInstance {
    param([string]$ClassName, $Filter)
    switch ($ClassName) {
        'Win32_OperatingSystem' { [pscustomobject]@{ TotalVisibleMemorySize = 64MB; FreePhysicalMemory = 60MB; Caption = 'fixture'; BuildNumber = 'fixture' } }
        'Win32_Processor' { [pscustomobject]@{ Name = 'fixture'; NumberOfCores = 2; NumberOfLogicalProcessors = 2 } }
        'Win32_LogicalDisk' { [pscustomobject]@{ DriveType = 3; FreeSpace = 1TB; FileSystem = 'NTFS' } }
    }
}
& $Script -Root $Root -InstallDir $InstallDir -Phase prepare -Threads 1

exit $LASTEXITCODE
