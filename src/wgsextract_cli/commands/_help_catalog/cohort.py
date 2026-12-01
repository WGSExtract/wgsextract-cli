"""Help entries for ``cohort``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "cohort export-beacon": _h(
        "cohort.beacon.json with disclosure-filtered allele aggregates, and a private result manifest.",
        "wgsextract cohort export-beacon cohort.json --outdir beacon",
    ),
    "cohort summarize": _h(
        "cohort.variants.tsv (or .parquet) and a result manifest; "
        "a reduced local table only with --export; "
        "a private participant join only with --include-identifiers.",
        "wgsextract cohort summarize cohort.json --region chr22 --outdir summary",
    ),
}
