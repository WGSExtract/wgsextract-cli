"""Help entries for ``lineage``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "lineage y": _h(
        "yleaf/: hg_prediction.hg, the per-sample .out/.fmf/.info reports and "
        "run.json (default — fast targeted caller for modern 15x-30x WGS and BigY). "
        "--engine callysnps: callysnps/callysnps.json with top-scoring paths, aDNA "
        "damage flags and TMRCA gap penalties (recommended for ancient DNA and "
        "low-pass <5x WGS; supports --sample-age). --engine clade-finder or a "
        "microarray file: clade_finder/clade_finder.json, tied candidates and branch "
        "evidence; --cross-check: yleaf/clade_finder.json.",
        "wgsextract lineage y --input sample.cram",
        "wgsextract lineage y --input ancient.bam --engine callysnps --sample-age 4500",
        "wgsextract lineage y --input sample_23andMe.txt",
    ),
    "lineage y-private": _h(
        "y_private/: <sample>.y_private.tsv (candidates, with the marker sets, "
        "callable mask and filters in its header) and <sample>.y_private.vcf.gz "
        "(+ .tbi).",
        "wgsextract lineage y-private --input sample.cram",
        "wgsextract lineage y-private --input sample.vcf.gz --build t2t --download",
    ),
    "lineage y-str": _h(
        "ystr/: <sample>.ystr.tsv, <sample>.ftdna.csv (FTDNA marker order) and "
        "run.json; with --compare, also <sample>.ystr.concordance.tsv and .json.",
        "wgsextract lineage y-str --input sample.cram --panel Y-37",
        "wgsextract lineage y-str --input sample.cram --compare ftdna.csv",
    ),
    "lineage mt": _h(
        "haplogrep_results.txt; prints the mtDNA haplogroup and Haplogrep 3 tree. "
        "With --contamination, also haplocheck_contamination.txt (+ .raw.txt, "
        ".html); with --closest, closest_mitogenomes.tsv and "
        "closest_mitogenomes_skipped.tsv.",
        "wgsextract lineage mt --input sample.cram",
        "wgsextract lineage mt --input sample.cram --contamination",
        "wgsextract lineage mt --input sample.vcf.gz --tree mitotree-rcrs",
        "wgsextract lineage mt --input sample.g.vcf.gz --closest 5",
    ),
}
