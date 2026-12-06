"""Help entries for ``mygenomes``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "mygenomes list": _h(
        "Prints one row per entry; writes no files.",
        "wgsextract mygenomes list --json",
    ),
    "mygenomes show": _h(
        "Prints the entry's files; writes no files.",
        'wgsextract mygenomes show "Joe Bloggs"',
    ),
    "mygenomes scan": _h(
        "Prints a plan for 'mygenomes import'; writes no files.",
        "wgsextract mygenomes scan ~/DNA --json",
    ),
    "mygenomes import": _h(
        "Entry folders and catalogs in the library.",
        "wgsextract mygenomes import plan.json",
    ),
    "mygenomes add": _h(
        "Entry folders and catalogs in the library.",
        "wgsextract mygenomes add ~/DNA/Joe",
        'wgsextract mygenomes add extra.vcf.gz --entry "Joe Bloggs"',
    ),
    "mygenomes remove": _h(
        "Updates or deletes the entry's catalog; lab files are kept.",
        'wgsextract mygenomes remove "Joe Bloggs" --file extra.vcf.gz',
    ),
    "mygenomes set": _h(
        "The entry's catalog and wgsextract.sample.toml.",
        'wgsextract mygenomes set "Joe Bloggs" --sex Male --first-tested 2021',
    ),
    "mygenomes migrate": _h(
        "Rewrites retired command and op names in result manifests and saved job records.",
        "wgsextract mygenomes migrate",
    ),
}
