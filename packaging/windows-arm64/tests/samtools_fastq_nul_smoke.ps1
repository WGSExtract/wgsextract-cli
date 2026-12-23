param(
    [Parameter(Mandatory=$true)][string]$Samtools,
    [Parameter(Mandatory=$true)][string]$Output
)
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path $Output | Out-Null
$sam = Join-Path $Output input.sam
$fastq = Join-Path $Output paired.fastq
@(
    "@HD`tVN:1.6`tSO:queryname",
    "pair`t77`t*`t0`t0`t*`t*`t0`t0`tACGT`tIIII",
    "pair`t141`t*`t0`t0`t*`t*`t0`t0`tTGCA`tJJJJ",
    "singleton`t77`t*`t0`t0`t*`t*`t0`t0`tAAAA`tIIII"
) | Set-Content -Encoding utf8NoBOM $sam
& $Samtools fastq -n -0 nul -s nul $sam > $fastq
if ($LASTEXITCODE) { throw "Native fastq failed to close the NUL singleton sink" }
$expected = "@pair`nACGT`n+`nIIII`n@pair`nTGCA`n+`nJJJJ`n"
if ([IO.File]::ReadAllText($fastq) -cne $expected) {
    throw "Native fastq changed paired output or retained a discarded singleton"
}
@{paired_fastq_identical=$true; nul_close_pass=$true} |
    ConvertTo-Json | Set-Content (Join-Path $Output result.json)
