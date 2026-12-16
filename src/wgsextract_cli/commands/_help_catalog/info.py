"""Help entries for ``info``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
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
