"""Help entries for ``info``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "info": _h(
        "Prints a summary and caches it as manifests/<input file name>.wgse_info.json; "
        "with --format also <input file name>_chromosomes and _qc (QC stats) "
        "as .tsv or .parquet.",
        "wgsextract info --input sample.cram",
        "wgsextract info --input sample.cram --detailed",
        "wgsextract info --input sample.cram --format parquet",
    ),
    "info chip": _h(
        "Prints the vendor, chip and matching --formats template; --detailed "
        "adds per-chromosome calls, zygosity, reference/variant rates, ploidy "
        "and allele breakdown and saves <stem>_raw_info.html; --list also "
        "saves known_chips.html (default: config output_directory, else "
        "config.toml's folder).",
        "wgsextract info chip --input genome_raw_data.txt",
        "wgsextract info chip --input genome_raw_data.txt --detailed",
        "wgsextract info chip --list",
    ),
}
