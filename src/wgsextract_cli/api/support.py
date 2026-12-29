"""``report-issue``: a pre-filled, redacted GitHub bug report.

``build_issue_report`` collects this installation's versions, OS, CPU, RAM,
tools and settings and, by default, the last run recorded on this computer
(command line, exit status, error, warnings, log tail), redacts them, and
fits them into a GitHub new-issue link::

    report = api.support.build_issue_report(api.ReportIssueParams(last_failed=True))
    print(report.body)                     # review it
    api.support.open_issue(report)         # the user submits it on GitHub

Nothing is uploaded: the link opens GitHub's new-issue form in the browser,
where the user reviews and submits it. Local redaction removes identifying and
genetic data, but when batch names cannot be collected reliably, a warning asks
the user to check the report before sharing it.
"""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path

from wgsextract_cli.core.issue_report import DEFAULT_LOG_LINES as DEFAULT_LOG_LINES
from wgsextract_cli.core.issue_report import (
    MAX_URL_LENGTH,
    IssueReport,
    build_report,
    load_run,
    open_in_browser,
)
from wgsextract_cli.core.issue_report import MIN_URL_LENGTH as MIN_URL_LENGTH
from wgsextract_cli.core.issue_report import issue_url as _issue_url
from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._specs.support import ReportIssueParams as ReportIssueParams

__all__ = [
    "IssueReport",
    "ReportIssueParams",
    "build_issue_report",
    "issue_url",
    "open_issue",
    "reports_directory",
    "save_issue_report",
]


def build_issue_report(
    params: ReportIssueParams, *, result: CommandResult | None = None
) -> IssueReport:
    """Collect, redact and fit a report; writes nothing and opens nothing.

    ``result`` reports on that run (e.g. one the API just returned) instead of
    ``params.run`` or the last recorded run. Raises ``UsageError`` when
    ``params.run`` is not a readable manifest, run log or provenance file."""
    from wgsextract_cli.core.config import ensure_settings_loaded
    from wgsextract_cli.core.issue_report import RunRecord

    ensure_settings_loaded()
    run: RunRecord | None
    if result is not None:
        run = RunRecord(f"result of '{result.command}'", result.to_dict())
    else:
        from wgsextract_cli.commands._registry_metadata import COMMAND_TIERS

        run = load_run(
            params.run,
            commands={tier.name for tier in COMMAND_TIERS},
            last_failed=params.last_failed,
        )
    return build_report(
        run=run,
        title=params.title,
        description=params.description,
        log_lines=params.log_lines,
        max_url_length=params.max_url_length,
    )


def reports_directory() -> Path:
    """Where reports are saved by default: ``reports`` in the state directory
    (the ``state_directory`` setting, else ``state`` in the data folder)."""
    from wgsextract_cli.core.last_run import state_directory

    return state_directory() / "reports"


def issue_url(report: IssueReport, *, max_length: int = MAX_URL_LENGTH) -> str:
    """The new-issue link for ``report`` after editing its ``title``,
    ``description`` or ``link_diagnostics`` (``dataclasses.replace``); the
    diagnostics are cut at a line if the link would exceed ``max_length``."""
    return _issue_url(report, max_length=max_length)


def save_issue_report(report: IssueReport, directory: Path | None = None) -> Path:
    """Save the full redacted report (``report.body``) as Markdown in
    ``directory`` (default: ``reports`` in the per-user data folder)."""
    return report.save(directory or reports_directory())


def open_issue(report: IssueReport) -> bool:
    """Open ``report.url`` in the browser; False when no browser could start.
    Only call this after the user has seen the report and agreed."""
    return open_in_browser(report.url)
