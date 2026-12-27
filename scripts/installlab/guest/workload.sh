#!/bin/sh
# Run a real WGS Extract workload against the HG00096 mini genome.
#
# Usage: workload.sh <wgsextract-launcher> <dataset-dir> <out-dir>
#
# Every step leaves <out-dir>/evidence/<step>.{rc,seconds,log}. This script never
# decides whether the run passed: the host's oracle reads the evidence and the
# output files, so a step that "succeeds" without producing correct output fails.
set -u

WGSE="$1"
DATA="$2"
OUT="$3"
EVIDENCE="$OUT/evidence"
mkdir -p "$EVIDENCE"

REF="$DATA/hg19-mini.fa.gz"
BAM="$DATA/HG00096.hg19-mini.bam"
CRAM="$DATA/HG00096.hg19-mini.cram"
TARGETS="$DATA/HG00096.hg19-mini.targets.tab.gz"
R1="$DATA/HG00096.hg19-mini_R1.fastq.gz"
R2="$DATA/HG00096.hg19-mini_R2.fastq.gz"

step() {
    name="$1"
    shift
    start=$(date +%s)
    "$@" > "$EVIDENCE/$name.log" 2>&1
    rc=$?
    echo "$rc" > "$EVIDENCE/$name.rc"
    echo $(( $(date +%s) - start )) > "$EVIDENCE/$name.seconds"
    echo "step $name rc=$rc"
}

step help        "$WGSE" --help
step deps        "$WGSE" tools check
# The reference library bootstrap is a real download (GitHub release asset with a
# verified digest); save its library path so microarray can find the vendor
# templates even though --ref points at the mini FASTA outside the library.
step bootstrap   "$WGSE" data get bootstrap --ref "$OUT/reference" --save-config
# HG00096 is male, but the rebased mini genome has no informative chrX assay.
# Declare the fixture metadata rather than weakening unknown-sex ploidy checks.
step sample_sex  "$WGSE" library facts set --input "$BAM" --sex Male
step info        "$WGSE" inspect --input "$BAM" --ref "$REF" --outdir "$OUT/info" --detailed
step info_cram   "$WGSE" inspect --input "$CRAM" --ref "$REF" --outdir "$OUT/info_cram"
step mt_bam      "$WGSE" reads extract --region mt --input "$BAM" --ref "$REF" --outdir "$OUT/mt_bam"
step mito_vcf    "$WGSE" call mt --input "$BAM" --ref "$REF" --outdir "$OUT/mito_vcf"
step mt_haplo    "$WGSE" lineage mt --download --input "$BAM" --ref "$REF" --outdir "$OUT/mt_haplo"
# The rebased hg19 fixture cannot identify its build from contig lengths. Reach
# Yleaf's expected no-matching-markers result, not the unknown-build refusal.
step y_haplo     "$WGSE" lineage y --download --input "$BAM" --ref "$REF" --build hg19 --outdir "$OUT/y_haplo"
# Keep predictions/evidence, not downloaded tables or the fresh user's private lock.
rm -rf "$OUT/reference/yleaf" "$OUT/reference/haplogrep3"
step snp         "$WGSE" call small --input "$BAM" --ref "$REF" --region 20 --ploidy 2 --outdir "$OUT/snp"
# HG00096 is a male 1000 Genomes sample, but the mini genome has no chrX reads, so
# its sex is Unknown and microarray refuses sex-dependent ploidy (#975). Declare
# it as the refusal tells a user to.
step sample_sex  "$WGSE" library facts set --input "$BAM" --sex Male
# This 5x sample deliberately uses the product's confidence defaults. Weak
# evidence is no-called; the reason table explains that to the user and oracle.
step microarray  "$WGSE" microarray make --input "$BAM" --ref "$REF" --ref-vcf-tab "$TARGETS" --ploidy-file "$(dirname "$0")/hg19-mini.ploidy.txt" --formats 23andme_v5 --call-reasons --outdir "$OUT/microarray"
step align       "$WGSE" reads align --r1 "$R1" --r2 "$R2" --ref "$REF" --outdir "$OUT/align"
# The scenario explicitly installed this optional environment before the workload.
step gatk        "$WGSE" call small --caller gatk --input "$BAM" --ref "$REF" --region 20:1-200000 --outdir "$OUT/gatk"
# Fill every cache the CLI keeps outside its install folder, so the last
# snapshot shows whether the uninstaller removes them (#3105).
VCF="$DATA/HG00096.hg19-mini.vcf.gz"
step annotate    "$WGSE" annotate gnomad --input "$VCF" --ref "$REF" --gnomad-file "$VCF" --outdir "$OUT/annotate"
step save_index  "$WGSE" ref index --aligner minimap2 --preset map-ont --ref "$REF"
: > "$OUT/reads.pod5"
step basecall    "$WGSE" reads basecall --download --model fast --device cpu --dorado-path "$(dirname "$0")/dorado.sh" --input "$OUT/reads.pod5" --outdir "$OUT/basecall"
find "${XDG_CACHE_HOME:-$HOME/.cache}/wgsextract" -mindepth 1 -maxdepth 2 > "$EVIDENCE/caches.txt" 2>&1
# A bad input must fail loudly, not "succeed" with no output.
step must_fail   "$WGSE" inspect --input "$DATA/does-not-exist.bam" --outdir "$OUT/must_fail"
echo "workload finished"
