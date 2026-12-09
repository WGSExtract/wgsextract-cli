"""Help entries for ``raw``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "raw to-fasta": _h(
        "<stem>.dfna.gz (+ .fai, .gzi), or <stem>.dfna (+ .fai) with --no-compress: "
        "a coordinate-preserving diploid consensus multi-FASTA with trailing "
        "<chrom>_<pos> insertion contigs. From a BAM/CRAM, also its gVCF, "
        "bcftools.g.vcf.gz (+ .tbi).",
        "wgsextract raw to-fasta --input sample.g.vcf.gz --ref hs38.fa.gz",
        "wgsextract raw to-fasta --input sample.cram --ref hs38.fa.gz --region chr21",
    ),
    "raw from-fasta": _h(
        "<stem>.g.vcf.gz (+ .tbi): a standard VCFv4.2 gVCF with reference blocks "
        "and reconstructed SNV, deletion, insertion, and compound-indel records.",
        "wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz",
        "wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz --haploid-contigs chrY,chrM",
    ),
    "raw info": _h(
        "Header provenance, build, and index summary (fast); with --detailed, "
        "per-contig callability, heterozygosity, indels, sex inference, integrity "
        "checks, and <stem>_dfasta_info.html.",
        "wgsextract raw info --input sample.dfna.gz",
        "wgsextract raw info --input sample.dfna.gz --detailed",
    ),
}
