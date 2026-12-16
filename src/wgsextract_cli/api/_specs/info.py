"""Parameter declarations for the info API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core import messages

from .._params import Params, param
from .._shared import (
    input_param,
    optional_input_param,
    outdir_param,
    ref_param,
    table_format_param,
)

SHARED_CLI_HELP = messages.CLI_HELP
_ALIGNMENT = "BAM or CRAM to describe."
_TABLES = (
    "Also save the per-chromosome table and the QC stats as "
    "<input>_chromosomes and <input>_qc .tsv or .parquet (needs pyarrow); "
    "implies --detailed"
)


@dataclass(frozen=True, kw_only=True)
class ChipParams(Params):
    """Identify the vendor, chip and revision of a consumer microarray
    raw-data file, compute a detailed per-chromosome/allele/reference summary
    with ``--detailed`` (saved as ``<stem>_raw_info.html`` unless html is off),
    and/or list the catalogued revisions (saved as ``known_chips.html`` unless
    html is off)."""

    COMMAND = "info chip"
    # html and outdir only place the --list page, which is written atomically.
    # detailed is intentionally NOT exempted so HTML, card, and manifest stay locked together.
    ATOMIC_WRITES = frozenset({"html", "outdir"})

    input: Path | None = optional_input_param(
        "Microarray raw-data file; required unless list_revisions without detailed."
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param(
        "WGSEv6/ beside input (for --detailed) or config.toml's folder (for --list)"
    )
    detailed: bool = param(
        False,
        help="Compute a detailed RAW file summary (per-chromosome calls, zygosity, "
        "reference/half-variant/variant rates, ploidy, and allele table) and write "
        "an HTML report alongside the result card.",
        action="store_true",
        writes=True,
    )
    list_revisions: bool = param(
        False,
        help="List the catalogued chip revisions and their matching templates.",
        flags=("--list",),
        dest="list",
        action="store_true",
    )
    html: bool = param(
        True,
        help="Save the HTML report (known_chips.html for --list, "
        "<stem>_raw_info.html for --detailed) in the output folder (default: on)",
        doc="Save the HTML report (``known_chips.html`` for list_revisions or "
        "``<stem>_raw_info.html`` for detailed) in the output folder.",
        action="boolean_optional",
        safe_value=False,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        from wgsextract_cli.core.utils import UsageError

        if self.detailed and self.input is None:
            raise UsageError(
                "--input required with --detailed (a microarray raw-data file)."
            )
        if self.input is None and not self.list_revisions:
            raise UsageError("--input required (a microarray raw-data file).")

    def list_page_folder(self) -> Path | None:
        """Where --list saves known_chips.html: outdir, else config.toml's
        folder (no sample to put WGSEv6/ beside); None when it saves none."""
        if not (self.list_revisions and self.html):
            return None
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import get_config_path

        return get_config_path().parent

    def detailed_page_folder(self) -> Path | None:
        """Where --detailed saves <stem>_raw_info.html: outdir, else
        output_directory([input]) (config.toml's output_directory or WGSEv6/
        beside the input file); None when --detailed is off or --no-html."""
        if not (self.detailed and self.html) or self.input is None:
            return None
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.input)])
        if folder:
            return Path(folder)
        return self.input.expanduser().absolute().parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # The fallback folders are write destinations too: a server checks them.
        yield from super().implied_paths()
        if self.outdir is None:
            seen: set[Path] = set()
            for folder in (self.detailed_page_folder(), self.list_page_folder()):
                if folder is None:
                    continue
                key = folder.expanduser().absolute()
                if key not in seen:
                    seen.add(key)
                    yield "outdir", folder
