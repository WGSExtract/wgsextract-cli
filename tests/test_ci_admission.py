"""Local admission evidence and request-window reports (#2848)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_admission

CI_POLICY = True
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_2848_report_counts_never_admitted_and_uses_nearest_rank(
    tmp_path: Path,
) -> None:
    path = tmp_path / "requests.jsonl"
    for number in range(10):
        request = ci_admission.Request(path, "owner/repo", number + 1, "ready")
        request.requested_at = START.isoformat()
        request.record("requested")
        request.record("admitted", elapsed_seconds=(number + 1) * 60)
    for outcome in ("requested", "timeout", "error", "interrupted"):
        ci_admission.append(
            path,
            {
                "request_id": outcome,
                "requested_at": START.isoformat(),
                "outcome": outcome,
            },
        )
    # Half-open window: a request at the end must not enter the denominator.
    ci_admission.append(
        path,
        {
            "request_id": "outside",
            "requested_at": END.isoformat(),
            "outcome": "requested",
        },
    )
    report = ci_admission.report(path, START, END)
    assert report["requests"] == 14
    assert report["admitted"] == 10
    assert report["never_admitted"] == 4
    assert report["timeouts"] == 1
    assert report["errors"] == 1
    assert report["interrupted"] == 1
    assert report["pending"] == 1
    assert report["pre_admission_seconds"] == {"p50": 300, "p90": 540}


def test_2848_report_without_admissions_has_no_percentiles(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    request = ci_admission.Request(path, "owner/repo", None, "dispatch-macos")
    request.requested_at = START.isoformat()
    request.record("requested")
    report = ci_admission.report(path, START, END)
    assert report["never_admitted"] == 1
    assert report["pre_admission_seconds"] == {"p50": None, "p90": None}


def test_2848_config_log_is_relative_to_config_and_flag_wins(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[ci_admission]\nlog = "out/shared.jsonl"\n')
    assert ci_admission.log_path(None, config) == tmp_path / "out/shared.jsonl"
    override = tmp_path / "override.jsonl"
    assert ci_admission.log_path(override, config) == override


@pytest.mark.parametrize("outcome", ["requested", "timeout", "admitted"])
def test_2848_link_run_requires_admission_and_preserves_outcome(
    tmp_path: Path, capsys: Any, outcome: str
) -> None:
    path = tmp_path / "requests.jsonl"
    request = ci_admission.Request(path, "owner/repo", 4, "ready")
    request.requested_at = START.isoformat()
    request.record(outcome, elapsed_seconds=120)
    args = [
        "--admission-log",
        str(path),
        "--link-request",
        request.request_id,
        "--run-id",
        "42",
    ]
    code = ci_admission.main(args)
    assert code == (0 if outcome == "admitted" else 1)
    capsys.readouterr()
    stored = ci_admission.records(path)[request.request_id]
    assert stored["outcome"] == outcome
    assert stored.get("run_id") == (42 if outcome == "admitted" else None)
    if outcome == "admitted":
        assert (
            ci_admission.main(
                [
                    "--admission-log",
                    str(path),
                    "--since",
                    START.isoformat(),
                    "--until",
                    END.isoformat(),
                ]
            )
            == 0
        )
        report = json.loads(capsys.readouterr().out)
        assert report["linked_runs"] == 1
        assert report["requests"] == 1
        assert report["pre_admission_seconds"] == {"p50": 120, "p90": 120}


def test_2848_bad_log_does_not_silently_drop_requests(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    path.write_text('{"request_id":')
    with pytest.raises(ValueError, match="invalid admission event"):
        ci_admission.report(path, START, END)
