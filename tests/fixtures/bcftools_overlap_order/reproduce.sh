#!/usr/bin/env bash
set -euo pipefail
fixture=$(cd -- "$(dirname -- "$0")" && pwd)
mkdir -p -- "${1:?Give an output directory}"
cd -- "$1"
cp -- "$fixture/ref.fa" ref.fa
cp -- "$fixture/reads.sam" original.sam
# Three header lines, two first mates, then two tied second mates.
awk 'NR == 6 {mate=$0; next} {print} END {print mate}' original.sam > swapped.sam
samtools faidx ref.fa
bcftools --version
samtools --version | head -n 2
for order in original swapped; do
    samtools view -b -o "$order.bam" "$order.sam"
    samtools index "$order.bam"
    for correction in on off; do
        options=()
        if [[ $correction == off ]]; then options=(-x); fi
        bcftools mpileup -B -a FORMAT/AD,FORMAT/DP -C 50 ${options[@]+"${options[@]}"} \
            -f ref.fa -r ref -Ou "$order.bam" |
            bcftools call -P 0 -v -m -V snps -Ou |
            bcftools norm -f ref.fa -Ov -o "$order.$correction.vcf"
        printf '%s %s\n' "$order" "$correction"
        bcftools query -f '%CHROM\t%POS\t%REF\t%ALT\t%QUAL[\t%GT\t%PL\t%DP\t%AD]\n' \
            "$order.$correction.vcf"
    done
done
