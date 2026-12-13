"""Unit tests for sharded Linux selection receipt reassembly."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci_shard_receipt import RECEIPT_FILES, combine
from scripts.ci_test_shards import Shard

CI_POLICY = True


def _shards(
    first_gate: str = "symbol",
    second_gate: str = "symbol",
    *,
    second_label: str = "shard-2",
    second_selection: str = '["tests/test_second.py"]',
) -> list[Shard]:
    return [
        {
            "label": "all",
            "selection": '["tests/test_first.py"]',
            "gate": first_gate,
            "seconds": 1,
        },
        {
            "label": second_label,
            "selection": second_selection,
            "gate": second_gate,
            "seconds": 1,
        },
    ]


def _write_shard(
    reports: Path,
    label: str,
    *,
    status: str | None = "0\n",
    junit: str | None = (
        '<testsuite><testcase classname="tests.test_case" name="test_ok" time="1"/></testsuite>'
    ),
) -> None:
    shard_dir = reports / f"tests-ubuntu-{label}"
    shard_dir.mkdir(parents=True, exist_ok=True)
    if status is not None:
        (shard_dir / "shard-exit-status").write_text(status, encoding="utf-8")
    if junit is not None:
        (shard_dir / "pytest.xml").write_text(junit, encoding="utf-8")


def test_2654_combine_omits_receipt_and_warns_when_shard_artifact_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reports = tmp_path / "reports"
    output = tmp_path / "receipt"
    _write_shard(reports, "all")

    # Pre-seed stale outputs to prove incomplete evidence never leaves a partial receipt behind.
    output.mkdir()
    for name in RECEIPT_FILES:
        (output / name).write_text("stale", encoding="utf-8")

    assert combine(_shards(), reports, output) is False
    captured = capsys.readouterr()
    assert "::warning::" in captured.out
    assert "shard-2" in captured.out
    for name in RECEIPT_FILES:
        assert not (output / name).exists()


@pytest.mark.parametrize(
    ("status", "junit", "expected_detail"),
    [
        (None, "<testsuite/>", "shard-exit-status"),
        ("", "<testsuite/>", "shard-exit-status"),
        ("not-an-int\n", "<testsuite/>", "shard-exit-status"),
        ("0\n", "<testsuite><broken", "pytest.xml"),
    ],
)
def test_2654_combine_omits_receipt_on_unreadable_shard_evidence(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str | None,
    junit: str,
    expected_detail: str,
) -> None:
    reports = tmp_path / "reports"
    output = tmp_path / "receipt"
    _write_shard(reports, "all")
    _write_shard(reports, "shard-2", status=status, junit=junit)

    assert combine(_shards(), reports, output) is False
    captured = capsys.readouterr()
    assert "::warning::" in captured.out
    assert expected_detail in captured.out
    for name in RECEIPT_FILES:
        assert not (output / name).exists()


@pytest.mark.parametrize(
    ("shards", "match"),
    [
        (_shards(first_gate="", second_gate=""), "nonempty selector mode"),
        (_shards(first_gate="symbol", second_gate="legacy"), "nonempty selector mode"),
        (_shards(second_label="shard-9"), "Invalid Linux shard matrix"),
        (_shards(second_label="all"), "Invalid Linux shard matrix"),
        (
            _shards(second_selection='["tests/test_first.py"]'),
            "Linux pytest shards overlap",
        ),
    ],
)
def test_2654_combine_keeps_invalid_selector_decisions_gating(
    tmp_path: Path, shards: list[Shard], match: str
) -> None:
    # Even when reports are absent, invalid selector/matrix decisions must raise.
    with pytest.raises(ValueError, match=match):
        combine(shards, tmp_path / "missing-reports", tmp_path / "receipt")
