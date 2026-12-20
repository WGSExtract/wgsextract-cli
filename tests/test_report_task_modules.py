"""Report facades and lazy CLI dispatch use the task-owned runners."""

import argparse
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.commands.report import diff, hirisplex, make


def test_report_make_dispatches_to_task_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[api.ReportMakeParams] = []
    monkeypatch.setattr(make, "run_report", seen.append)
    params = api.ReportMakeParams(workspace=tmp_path)

    result = api.report.make(params)
    parser, _ = build_parser(lazy=True)
    args = parser.parse_args(["report", "make", "--workspace", str(tmp_path)])
    args.func(args)

    assert result.status == "ok"
    assert len(seen) == 2
    assert all(item.workspace == tmp_path for item in seen)


def test_report_diff_dispatches_to_task_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[api.ReportDiffParams] = []
    monkeypatch.setattr(diff, "run_delta", seen.append)
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    params = api.ReportDiffParams(before=before, after=after)

    result = api.report.diff(params)
    parser, _ = build_parser(lazy=True)
    args = parser.parse_args(
        ["report", "diff", "--before", str(before), "--after", str(after)]
    )
    args.func(args)

    assert result.status == "ok"
    assert len(seen) == 2
    assert all(item.before == before and item.after == after for item in seen)


def test_report_hirisplex_dispatches_to_task_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_seen: list[api.HirisPlexParams] = []
    cli_seen: list[argparse.Namespace] = []
    monkeypatch.setattr(hirisplex, "run_hirisplex", api_seen.append)
    monkeypatch.setattr(hirisplex, "run", cli_seen.append)
    source = tmp_path / "sample.vcf"
    params = api.HirisPlexParams(input=source)

    result = api.report.hirisplex_s(params)
    parser, _ = build_parser(lazy=True)
    args = parser.parse_args(["report", "hirisplex-s", "--input", str(source)])
    args.func(args)

    assert result.status == "ok"
    assert len(api_seen) == 1
    assert api_seen[0].input == source
    assert api_seen[0].outdir == tmp_path / "WGSEv6"
    assert len(cli_seen) == 1
    assert Path(cli_seen[0].input) == source
