"""Parameter declarations for the support API and command runners."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.issue_report import (
    DEFAULT_LOG_LINES,
    MAX_URL_LENGTH,
    MIN_URL_LENGTH,
)
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param


@dataclass(frozen=True, kw_only=True)
class ReportIssueParams(Params):
    """Build a redacted GitHub bug report about this installation and a run
    (by default the last one recorded on this computer)."""

    COMMAND = "report-issue"

    run: Path | None = param(
        None,
        help="Report on this run: a result manifest (*.manifest.json), a run "
        "log (*.log) or its *.provenance.json (default: the last run).",
        flags=("--run",),
        path="file",
        exclusive="run",
        metavar="FILE",
    )
    last_failed: bool = param(
        False,
        help="Report on the last failed run instead of the last run.",
        flags=("--last-failed",),
        action="store_true",
        exclusive="run",
    )
    title: str | None = param(
        None,
        help="Issue title (default: the command and its exit code; the error goes in the body).",
        flags=("--title",),
    )
    description: str | None = param(
        None,
        help="What you did and what went wrong, for the 'What happened?' field.",
        flags=("--description",),
    )
    log_lines: int = param(
        DEFAULT_LOG_LINES,
        help=f"Log lines to include, from the end (default: {DEFAULT_LOG_LINES}).",
        flags=("--log-lines",),
        metavar="N",
    )
    max_url_length: int = param(
        MAX_URL_LENGTH,
        help="Longest link to produce; diagnostics are shortened to fit "
        f"(default: {MAX_URL_LENGTH}; at least {MIN_URL_LENGTH}).",
        flags=("--max-url-length",),
        metavar="N",
    )
    outdir: Path | None = param(
        None,
        doc="Folder to save the full report in (default: 'reports' in the "
        "per-user data folder).",
        flags=("--outdir", "-o"),
        path="directory",
        shared=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.run is not None and self.last_failed:
            raise UsageError("Choose either --run or --last-failed, not both.")
