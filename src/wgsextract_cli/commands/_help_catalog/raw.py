"""Help entries for ``raw``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "raw to-fasta": _h(
        "<stem>.dfna.gz (+ .fai/.gzi) or plain .dfna with --no-compress.",
        "wgsextract raw to-fasta --input sample.g.vcf.gz --ref hs38.fa.gz",
    ),
    "raw from-fasta": _h(
        "<stem>.g.vcf.gz (+ .tbi) reconstructed from a .dfna file.",
        "wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz",
    ),
    "raw compare": _h(
        "Concordance report (.tsv + .html) for two .dfna files or .dfna vs microarray RAW.",
        "wgsextract raw compare --input a.dfna.gz --input2 b.dfna.gz",
    ),
    "raw info": _h(
        "Header provenance, build, and index summary (fast); with --detailed, "
        "per-contig callability, heterozygosity, indels, sex inference, integrity "
        "checks, and <stem>_dfasta_info.html.",
        "wgsextract raw info --input sample.dfna.gz",
        "wgsextract raw info --input sample.dfna.gz --detailed",
    ),
    "raw phase": _h(
        "Maternal & paternal haploid FASTAs (.hfna.gz) from child + parent .dfna.",
        "wgsextract raw phase --input child.dfna.gz --mother mom.dfna.gz --father dad.dfna.gz",
    ),
}
