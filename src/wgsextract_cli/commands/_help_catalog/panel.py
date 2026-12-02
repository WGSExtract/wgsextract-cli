"""Help entries for ``panel``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "panel bed": _h(
        "panel_<targets>_<build>_pad<N>kb.bed (or _exact with --no-merge; "
        "control count and seed when used). BED4, with contig names from --ref.",
        "wgsextract panel bed --preset pharmacogenes",
        "wgsextract panel bed --panel my_panel.json --no-merge --control-pool 500 --seed 1",
        "wgsextract panel bed --list-presets",
    ),
    "panel check": _h(
        "Prints the check; writes no files (--json gives the problems, each "
        "gene's resolution and coding length, and each group's filters).",
        "wgsextract panel check --panel my_panel.toml",
        "wgsextract panel check --panel my_panel.json --build hg19",
    ),
    "panel audit": _h(
        "<sample>.panel_audit.json, <sample>.panel_audit.tsv (or Parquet) "
        "and a result manifest.",
        "wgsextract panel audit --panel my_panel.toml --vcf-input sample.vcf.gz --research-panel",
    ),
}
