"""Private, one-shot desktop preview bridge. No command dispatch or run history."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import DEFAULT_LOG_LINES, MAX_URL_LENGTH, build_report
from .classic_runs import ReportTooLarge, classic_run


def preview(request: Mapping[str, Any]) -> dict[str, Any]:
    mode = request.get("mode", "redacted")
    if mode not in ("full", "redacted"):
        raise ValueError("Invalid report mode")
    run, log_status = classic_run(
        Path(request["run"]) if request.get("run") else None,
        request.get("lastFailed", False),
        Path(request["jobsDir"]) if request.get("jobsDir") else None,
        mode == "full",
    )
    if mode == "redacted" and run:
        # Progress updates separated by bare CR count as lines for redaction.
        run.log_tail = "\n".join(run.log_tail).splitlines()[-400:]
    if run and run.command.split(" ", 1)[0] == "report-issue":
        raise ValueError("Cannot report on a report")
    available = len(run.log_tail) if run else 0
    default_lines = available if mode == "full" else DEFAULT_LOG_LINES
    report = build_report(
        run=run,
        classic_mode=mode,
        log_status=log_status,
        title=request.get("title"),
        description=request.get("description"),
        log_lines=min(available, int(request.get("logLines") or default_lines)),
        max_url_length=min(
            MAX_URL_LENGTH, int(request.get("maxUrlLength") or MAX_URL_LENGTH)
        ),
    )
    return {
        "local": report.body,
        "logStatus": log_status,
        "url": report.url,
        "shortened": bool(report.truncated),
    }


if __name__ == "__main__":
    from wgsextract_cli.core.config import select_process_config

    request = json.load(sys.stdin.buffer)
    select_process_config(request.get("config") or None)
    try:
        sys.stdout.buffer.write(
            json.dumps(preview(request), ensure_ascii=False).encode("utf-8")
        )
    except ReportTooLarge:
        sys.exit(65)
