"""Help entries for ``microarray``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "microarray": _h(
        "<input stem>_<format>.zip per format, holding the vendor's .txt or .csv "
        "(such as sample_23andMe_V5.zip), and a plain <input stem>_CombinedKit.txt; with "
        "--format also <input stem>_genotypes.tsv or .parquet. Each output "
        "gets an <output>.inputs.json of the inputs and options that made it; "
        "a rerun reuses outputs whose inputs are unchanged.",
        "wgsextract microarray --input sample.cram --formats 23andme_v5",
        "wgsextract microarray --input sample.cram --formats 23andme_v5,ancestry_v2",
    ),
    "microarray compare": _h(
        "Compares two consumer microarray RAW files (plain, .gz or .zip), "
        "reconciling XY PAR (always diploid) vs non-PAR X (haploid in males). "
        "Writes <stem1>_vs_<stem2>_mismatches.tsv and (unless --no-html) "
        "<stem1>_vs_<stem2>_compare.html; mismatches appear inline only when "
        "fewer than 100.",
        "wgsextract microarray compare --input file1.csv --input2 file2.zip",
        "wgsextract microarray compare --input ancestry.txt --input2 23andme.txt --outdir ./out",
    ),
    "microarray liftover": _h(
        "Lifts one consumer microarray RAW file (plain, .gz or .zip) to Build "
        "36, 37, 38 or T2T CHM13 v2.0 as <stem>_<build>.txt (or .csv), "
        "keeping the vendor's layout. Markers that don't map once to the same "
        "chromosome are dropped and counted; calls in inverted regions are "
        "complemented. --targets lists the builds the installed chains reach.",
        "wgsextract microarray liftover --input genome.txt --target 38",
        "wgsextract microarray liftover --input genome.txt --targets",
    ),
    "microarray merge": _h(
        "Merges 2 to 10 consumer microarray RAW files (plain, .gz or .zip) on "
        "the same reference build into a 23andMe-style 4-column superkit "
        "(<first_stem>_merged.txt), reconciling XY PAR (diploid) vs male "
        "non-PAR X / Y / MT (haploid). Writes <stem>_conflicts.tsv and (unless "
        "--no-html) <stem>_merge.html, and with --formats also exports selected "
        "vendor template files.",
        "wgsextract microarray merge ancestry.txt 23andme.zip ftdna.csv",
        "wgsextract microarray merge --conflict priority --formats 23andme_v3,ancestry_v2 file1.txt file2.txt",
    ),
}
