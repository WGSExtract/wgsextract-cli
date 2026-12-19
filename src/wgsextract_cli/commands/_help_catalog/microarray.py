"""Help entries for ``microarray``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "microarray to-vcf": _h(
        "Sorted <stem>_microarray.vcf.gz + .csi and _microarray_sites.tsv. "
        "Masks no-calls, I/D, unresolved strand, A/T or C/G heterozygotes and "
        "homozygotes complementing REF without a matched probe rule. "
        "Uses local reference bases; no absent sites are filled.",
        "wgsextract microarray to-vcf --input genome.txt",
        "wgsextract microarray to-vcf --input genome.txt --source-build 37 --ref GRCh37.fa",
    ),
    "microarray make": _h(
        "<stem>_<format>.zip per format, <stem>_CombinedKit.txt, and with "
        "--format <stem>_genotypes.tsv/.parquet; each output gets an .inputs.json "
        "so unchanged reruns reuse outputs.",
        "wgsextract microarray make --input sample.cram --formats 23andme_v5",
        "wgsextract microarray make --input sample.cram --formats 23andme_v5,ancestry_v2",
    ),
    "microarray identify": _h(
        "Prints vendor, chip and matching --formats template; --detailed adds "
        "per-chromosome/allele/reference stats (<stem>_raw_info.html); --list "
        "also writes known_chips.html.",
        "wgsextract microarray identify --input genome_raw_data.txt",
        "wgsextract microarray identify --input genome_raw_data.txt --detailed",
        "wgsextract microarray identify --list",
    ),
    "microarray compare": _h(
        "Compares two microarray RAW files (plain/.gz/.zip) with build-aware "
        "XY PAR ploidy; writes <stem1>_vs_<stem2>_mismatches.tsv and _compare.html "
        "(unless --no-html).",
        "wgsextract microarray compare --input file1.csv --input2 file2.zip",
        "wgsextract microarray compare --input ancestry.txt --input2 23andme.txt --outdir ./out",
    ),
    "microarray liftover": _h(
        "Lifts a microarray RAW file (plain/.gz/.zip) to Build 36/37/38 or T2T "
        "as <stem>_<build>.txt/.csv in vendor layout; --targets lists reachable builds.",
        "wgsextract microarray liftover --input genome.txt --target 38",
        "wgsextract microarray liftover --input genome.txt --targets",
    ),
    "microarray merge": _h(
        "Merges 2–10 same-build microarray RAW files into <first_stem>_merged.txt, "
        "<stem>_conflicts.tsv, _merge.html (unless --no-html), and optional "
        "--formats vendor exports.",
        "wgsextract microarray merge ancestry.txt 23andme.zip ftdna.csv",
        "wgsextract microarray merge --conflict priority --formats 23andme_v3,ancestry_v2 file1.txt file2.txt",
    ),
}
