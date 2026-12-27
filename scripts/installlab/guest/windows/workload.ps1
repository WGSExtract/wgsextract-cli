# Run the real WGS Extract workload (the same steps as guest/workload.sh) the
# way a Windows user does after install_windows.bat: `pixi run wgsextract ...`
# from the install folder.
#
# Usage: workload.ps1 <install-dir> <dataset-dir> <out-dir>
param([string]$InstallDir, [string]$Data, [string]$Out)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "lab-common.ps1")
$Evidence = Join-Path $Out "evidence"
New-Item -ItemType Directory -Force -Path $Evidence | Out-Null

$REF = Join-Path $Data "hg19-mini.fa.gz"
$BAM = Join-Path $Data "HG00096.hg19-mini.bam"
$CRAM = Join-Path $Data "HG00096.hg19-mini.cram"
$TARGETS = Join-Path $Data "HG00096.hg19-mini.targets.tab.gz"
$R1 = Join-Path $Data "HG00096.hg19-mini_R1.fastq.gz"
$R2 = Join-Path $Data "HG00096.hg19-mini_R2.fastq.gz"

function W([string]$Name, [string[]]$CliArgs) {
    Invoke-Step -Evidence $Evidence -Name $Name -WorkingDirectory $InstallDir `
        -Command (@("pixi", "run", "wgsextract") + $CliArgs) | Out-Null
}

W "help" @("--help")
W "deps" @("tools", "check")
# Save the library path: microarray's --ref FASTA is outside the vendor templates.
W "bootstrap" @("data", "get", "bootstrap", "--ref", (Join-Path $Out "reference"), "--save-config")
# The truncated mini genome cannot infer HG00096's known male sex.
W "sample_sex" @("library", "facts", "set", "--input", $BAM, "--sex", "Male")
W "info" @("inspect", "--input", $BAM, "--ref", $REF, "--outdir", (Join-Path $Out "info"), "--detailed")
W "info_cram" @("inspect", "--input", $CRAM, "--ref", $REF, "--outdir", (Join-Path $Out "info_cram"))
W "mt_bam" @("reads", "extract", "--region", "mt", "--input", $BAM, "--ref", $REF, "--outdir", (Join-Path $Out "mt_bam"))
W "mito_vcf" @("call", "mt", "--input", $BAM, "--ref", $REF, "--outdir", (Join-Path $Out "mito_vcf"))
W "mt_haplo" @("lineage", "mt", "--download", "--input", $BAM, "--ref", $REF, "--outdir", (Join-Path $Out "mt_haplo"))
# The rebased hg19 fixture needs a build declaration to reach Yleaf's expected
# no-matching-markers result instead of an unknown-build refusal.
W "y_haplo" @("lineage", "y", "--download", "--input", $BAM, "--ref", $REF, "--build", "hg19", "--outdir", (Join-Path $Out "y_haplo"))
# Evidence includes predictions, not the downloaded reference-table cache.
foreach ($Cache in @("reference/yleaf", "reference/haplogrep3")) {
    $CachePath = Join-Path $Out $Cache
    if (Test-Path -LiteralPath $CachePath) {
        Remove-Item -LiteralPath $CachePath -Recurse -Force
    }
}
W "snp" @("call", "small", "--input", $BAM, "--ref", $REF, "--region", "20", "--ploidy", "2", "--outdir", (Join-Path $Out "snp"))
# HG00096 is male, but the mini genome has no chrX reads, so microarray refuses
# Unknown-sex ploidy until the sex is declared (#975).
W "sample_sex" @("library", "facts", "set", "--input", $BAM, "--sex", "Male")
# The 5x fixture uses the real confidence defaults; explain weak-site no-calls.
W "microarray" @("microarray", "make", "--input", $BAM, "--ref", $REF, "--ref-vcf-tab", $TARGETS, "--ploidy-file", (Join-Path (Split-Path $PSScriptRoot) "hg19-mini.ploidy.txt"), "--formats", "23andme_v5", "--call-reasons", "--outdir", (Join-Path $Out "microarray"))
W "align" @("reads", "align", "--r1", $R1, "--r2", $R2, "--ref", $REF, "--outdir", (Join-Path $Out "align"))
W "gatk" @("call", "small", "--caller", "gatk", "--input", $BAM, "--ref", $REF, "--region", "20:1-200000", "--outdir", (Join-Path $Out "gatk"))
# Fill every cache the CLI keeps outside its install folder, so the last
# snapshot shows whether the uninstaller removes them (#3105).
$VCF = Join-Path $Data "HG00096.hg19-mini.vcf.gz"
W "annotate" @("annotate", "gnomad", "--input", $VCF, "--ref", $REF, "--gnomad-file", $VCF, "--outdir", (Join-Path $Out "annotate"))
W "save_index" @("ref", "index", "--aligner", "minimap2", "--preset", "map-ont", "--ref", $REF)
$POD5 = Join-Path $Out "reads.pod5"
[IO.File]::WriteAllText($POD5, "")
W "basecall" @("reads", "basecall", "--download", "--model", "fast", "--device", "cpu", "--dorado-path", (Join-Path $PSScriptRoot "dorado.cmd"), "--input", $POD5, "--outdir", (Join-Path $Out "basecall"))
$CacheHome = if ($env:XDG_CACHE_HOME) { $env:XDG_CACHE_HOME } else { Join-Path $HOME ".cache" }
$Cached = @(Get-ChildItem -Path (Join-Path $CacheHome "wgsextract/*/*") -Force -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
[IO.File]::WriteAllLines((Join-Path $Evidence "caches.txt"), [string[]]$Cached)
W "must_fail" @("inspect", "--input", (Join-Path $Data "does-not-exist.bam"), "--outdir", (Join-Path $Out "must_fail"))
Write-Host "workload finished"
