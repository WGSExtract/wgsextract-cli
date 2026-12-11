"""Help entries for ``repair``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "repair ftdna-vcf": _h(
        "<input stem>_repaired.vcf, or the --output path.",
        "wgsextract repair ftdna-vcf --input ftdna.vcf",
    ),
}
