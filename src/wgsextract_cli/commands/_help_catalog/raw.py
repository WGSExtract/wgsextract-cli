"""Help entries for ``raw``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "raw to-fasta": _h(
        "<stem>.dfna.gz (+ .fai, .gzi), or <stem>.dfna (+ .fai) with --no-compress: "
        "a coordinate-preserving diploid consensus multi-FASTA with trailing "
        "<chrom>_<pos> insertion contigs.",
        "wgsextract raw to-fasta --input sample.g.vcf.gz --ref hs38.fa.gz",
        "wgsextract raw to-fasta --input sample.g.vcf.gz --ref hs38.fa.gz --region chr21 --min-dp 10 --min-gq 20",
    ),
    "raw from-fasta": _h(
        "<stem>.g.vcf.gz (+ .tbi): a standard VCFv4.2 gVCF with reference blocks "
        "and reconstructed SNV, deletion, insertion, and compound-indel records.",
        "wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz",
        "wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz --haploid-contigs chrY,chrM",
    ),
}
