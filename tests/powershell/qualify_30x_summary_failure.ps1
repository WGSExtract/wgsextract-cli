#requires -Version 7.2
param([string]$Script, [string]$Root, [string]$InstallDir, [switch]$ResumeSuccess)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force $InstallDir | Out-Null
'fixture' | Set-Content (Join-Path $InstallDir 'pixi.lock')
'fixture' | Set-Content (Join-Path $InstallDir 'pixi.toml')
$FakePixi = Join-Path $InstallDir 'pixi.cmd'
$Child = Join-Path $InstallDir 'pixi.ps1'
@'
param([string]$Root, [string]$ResumeSuccess)
$Evidence = Join-Path $Root 'evidence'
foreach ($Name in @('deps_check','samtools_version','bcftools_version','download_bam','download_bai','reference_bootstrap','reference_install','input_check','slice_extract','slice_index','input_records','slice_records')) {
    @{ status = 'complete'; outputs = @(); step = $Name; started_utc = '2026-01-01' } | ConvertTo-Json | Set-Content (Join-Path $Evidence "$Name.step.json")
}
if ($ResumeSuccess -eq 'True') {
    'stale failure from previous attempt' | Set-Content (Join-Path $Evidence 'failure.txt')
} else {
    New-Item -ItemType Directory -Force (Join-Path $Root 'evidence.zip') | Out-Null
}
(Get-Process -Id $PID).Path
'@ | Set-Content $Child
"@echo off`r`npwsh -NoProfile -File `"$Child`" `"$Root`" $ResumeSuccess" | Set-Content $FakePixi
function Get-Command {
    param([string]$Name)
    if ($Name -eq 'pixi.exe') { return [pscustomobject]@{ Source = $FakePixi } }
    Microsoft.PowerShell.Core\Get-Command $Name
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
