"""Help entries for ``consensus``."""

from . import _VCF_IN, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "consensus apply": _h(
        "<input stem>_consensus.fa.gz (+ .fai); with --chain, a .chain file.",
        f"wgsextract consensus apply {_VCF_IN} --ref hs38.fa",
    ),
    "consensus to-gvcf": _h(
        "<stem>.g.vcf.gz (+ .tbi) reconstructed from a .dfna file.",
        "wgsextract consensus to-gvcf --input sample.dfna.gz --ref hs38.fa.gz",
    ),
    "consensus dfasta": _h(
        "<stem>.dfna.gz (+ .fai/.gzi) or plain .dfna with --no-compress.",
        "wgsextract consensus dfasta --input sample.g.vcf.gz --ref hs38.fa.gz",
    ),
    "consensus hfasta": _h(
        "<stem>_chrM.hfna.gz or _chrY.hfna.gz (+ .fai/.gzi) guaranteed-haploid FASTA.",
        "wgsextract consensus hfasta --input sample.cram --target mt",
    ),
    "consensus mt": _h(
        "<input stem>_MT.fasta: the mtDNA consensus sequence.",
        "wgsextract consensus mt --input sample.cram",
    ),
    "consensus compare": _h(
        "Concordance report (.tsv + .html) for two .dfna files or .dfna vs microarray RAW.",
        "wgsextract consensus compare --input a.dfna.gz --input2 b.dfna.gz",
    ),
    "consensus phase": _h(
        "Maternal & paternal haploid FASTAs (.hfna.gz) from child + parent .dfna.",
        "wgsextract consensus phase --input child.dfna.gz --mother mom.dfna.gz --father dad.dfna.gz",
    ),
}
