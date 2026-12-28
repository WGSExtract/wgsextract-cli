"""Help entries for ``consensus``."""

from . import _VCF_IN, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "consensus apply": _h(
        "<input stem>_consensus.fa.gz (+ .fai); with --chain, a .chain file.",
        f"wgsextract consensus apply {_VCF_IN} --ref hs38.fa",
    ),
    "consensus to-gvcf": _h(
        "<stem>.g.vcf.gz (+ .tbi) reconstructed from a .cfa file.",
        "wgsextract consensus to-gvcf --input sample.cfa.gz --ref hs38.fa.gz",
    ),
    "consensus cfasta": _h(
        "<stem>.cfa.gz (+ .fai/.gzi) or plain .cfa with --no-compress.",
        "wgsextract consensus cfasta --input sample.g.vcf.gz --ref hs38.fa.gz",
    ),
    "consensus hfasta": _h(
        "<stem>_chrM.cfa.gz or _chrY.cfa.gz (+ .fai/.gzi) guaranteed-haploid consensus FASTA.",
        "wgsextract consensus hfasta --input sample.cram --target mt",
    ),
    "consensus mt": _h(
        "<input stem>_MT.fasta: the mtDNA consensus sequence.",
        "wgsextract consensus mt --input sample.cram",
    ),
    "consensus compare": _h(
        "Concordance report (.tsv + .html) for two .cfa files or .cfa vs microarray RAW.",
        "wgsextract consensus compare --input a.cfa.gz --input2 b.cfa.gz",
    ),
    "consensus phase": _h(
        "Maternal & paternal haploid consensus FASTAs (.cfa.gz) from child + parent .cfa.",
        "wgsextract consensus phase --input child.cfa.gz --mother mom.cfa.gz --father dad.cfa.gz",
    ),
}
