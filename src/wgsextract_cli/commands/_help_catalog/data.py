"""Help entries for ``data``."""

from . import _LIBRARY, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "data list": _h(
        "Prints all managed datasets and their local status; writes no files.",
        "wgsextract data list",
    ),
    "data status": _h(
        "Prints status of installed annotation and analysis datasets; writes no files.",
        "wgsextract data status",
    ),
    "data get": _h(
        f"{_LIBRARY}: installs the chosen dataset (or into --vep-cache for vep).",
        "wgsextract data get bootstrap",
        "wgsextract data get clinvar",
        "wgsextract data get gnomad --release 4.1",
        "wgsextract data get vep --assembly GRCh38",
    ),
    "data check": _h(
        "Prints verification results for the chosen dataset. Checking gnomAD v4.1 "
        "without --build can create a missing index from local files, without downloading.",
        "wgsextract data check clinvar --build hg38",
        "wgsextract data check vep --assembly GRCh38",
    ),
    "data remove": _h(
        f"Deletes the chosen dataset from {_LIBRARY} (or --vep-cache for vep).",
        "wgsextract data remove clinvar",
        "wgsextract data remove vep --assembly GRCh38",
    ),
    "data recheck": _h(
        "Prints each recorded resource release, the newest and its status; "
        "writes no files except --save-answers. With --json, details are "
        "the wgsextract.recheck/1 document.",
        "wgsextract data recheck HG002/HG002_personal_report.manifest.json "
        "--answers answers.json",
        "wgsextract data recheck HG002/HG002_personal_report.manifest.json "
        "--online --save-answers answers.json",
    ),
}
