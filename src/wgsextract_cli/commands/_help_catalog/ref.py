"""Help entries for ``ref``."""

from . import _LIBRARY, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "ref list": _h(
        "Prints catalog genomes with their local status; writes no files unless "
        "--remote-sizes refreshes the cached size table.",
        "wgsextract ref list",
        "wgsextract ref list --dense-sa --ref hs38.fa",
    ),
    "ref status": _h(
        "Prints reference library status; writes no files.",
        "wgsextract ref status",
    ),
    "ref get": _h(
        f"{_LIBRARY}: the chosen catalog reference genome and its indexes, or "
        "the FASTA at --out when --url is given.",
        "wgsextract ref get hs38",
        "wgsextract ref get --url https://example.org/genome.fa.gz --out genome.fa.gz",
    ),
    "ref check": _h(
        "Prints what is missing or damaged and creates a missing .fai/.gzi "
        "beside the FASTA; with --count-ns, writes <stem>_ncnt.csv and "
        "<stem>_nbin.csv.",
        "wgsextract ref check --ref hs38.fa",
        "wgsextract ref check --ref hs38.fa --count-ns",
    ),
    "ref index": _h(
        "Beside the FASTA: .fai, .dict and the aligner's index files; with "
        "minimap2, a .<preset>.mmi and .mmi.json pair for reads align and reads realign. With "
        "--dense-sa, builds wgse-bwa's optional <FASTA>.wgse-sa<N> dense "
        "suffix-array file.",
        "wgsextract ref index --ref hs38.fa",
        "wgsextract ref index --ref hs38.fa --aligner bwa-mem2",
        "wgsextract ref index --ref hs38.fa --aligner minimap2 --preset map-ont",
        "wgsextract ref index --ref hs38.fa --dense-sa",
    ),
    "ref remove": _h(
        f"Deletes the catalog reference genome and its indexes from {_LIBRARY}, "
        "or with --dense-sa only a FASTA's <FASTA>.wgse-sa<N> files.",
        "wgsextract ref remove hs38",
        "wgsextract ref remove --dense-sa --ref hs38.fa",
    ),
}
