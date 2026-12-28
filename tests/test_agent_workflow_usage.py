"""Regression coverage for the #765 agent workflow accounting."""

import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import agent_workflow_usage
from scripts.agent_workflow_usage import main


def store(
    path: Path,
    sessions: Sequence[tuple[str, str | None, str | None, str]],
    usage: Sequence[
        tuple[str, str, str, str | None, int | None, int | None, int | None]
    ],
) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            """CREATE TABLE sessions (id, repository, cwd, created_at);
            CREATE TABLE assistant_usage_events (
                session_id, created_at, initiator, parent_tool_call_id,
                input_tokens, output_tokens, total_nano_aiu
            );"""
        )
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?)", sessions)
        db.executemany(
            "INSERT INTO assistant_usage_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            usage,
        )


def test_765_counts_child_initiators_and_pools_prompt_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    day = "2026-11-29"
    begin = f"{day}T08:00:00Z"
    end = f"{day}T09:00:00Z"
    paths = []
    for host, sessions, usage in (
        (
            "first",
            [
                ("a", "theontho/wgsextract-cli", None, day),
                ("other", "other/project", "/src/wgsextract-cli", day),
            ],
            [
                ("a", begin, "user", None, 10, 5, 2_000_000_000),
                ("a", f"{day}T08:01:00Z", "sub-agent", None, 20, 1, 4_000_000_000),
                ("a", end, "user", None, 999, 0, 0),
                ("other", begin, "user", None, 999, 0, 0),
            ],
        ),
        (
            "second",
            [("b", None, r"C:\src\wgsextract-cli", day)],
            [("b", f"{day}T08:59:59.999Z", "user", "parent", 90, 2, 6_000_000_000)],
        ),
    ):
        db = tmp_path / f"{host}.db"
        store(db, sessions, usage)
        assert (
            main(["collect", "--store", str(db), "--start", begin, "--end", end]) == 0
        )
        path = tmp_path / f"{host}.json"
        path.write_text(capsys.readouterr().out, encoding="utf-8")
        paths.append(str(path))

    assert main(["summarize", "--merges", "4", *paths]) == 0
    result = json.loads(capsys.readouterr().out)["roles"]
    assert result["all"]["aiu_per_merge"] == 3
    assert result["all"]["tokens_per_merge"] == 32
    assert result["all"]["prompt_p50"] == 20
    assert result["all"]["prompt_p90"] == 90
    assert result["root"]["calls"] == 1
    assert result["subagent"]["calls"] == 2
    assert result["subagent"]["aiu_per_merge"] == 2.5


def test_765_rejects_duplicate_sessions_and_does_not_report_unmetered_aiu(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    begin = "2026-11-29T08:00:00Z"
    end = "2026-11-30T08:00:00Z"
    db = tmp_path / "host.db"
    store(
        db,
        [("a", "WGSExtract/wgsextract-cli", None, begin)],
        [("a", begin, "user", None, 10, 6, None)],
    )
    assert main(["collect", "--store", str(db), "--start", begin, "--end", end]) == 0
    path = tmp_path / "host.json"
    path.write_text(capsys.readouterr().out, encoding="utf-8")

    assert main(["summarize", "--merges", "2", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)["roles"]["all"]
    assert result["aiu_per_merge"] is None
    assert result["tokens_per_merge"] == 8
    with pytest.raises(SystemExit) as failed:
        main(["summarize", "--merges", "2", str(path), str(path)])
    assert failed.value.code == 2
    assert "overlapping sessions" in capsys.readouterr().err


def test_765_weekly_summary_keeps_call_coverage_per_collection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    start, end = "2026-03-07T00:00:00-08:00", "2026-03-10T00:00:00-07:00"
    zone = "America/Los_Angeles"
    collected = tmp_path / "collected.db"
    store(
        collected,
        [("active", "WGSExtract/wgsextract-cli", None, start)],
        [
            ("active", "2026-03-08T07:59:59Z", "user", None, 1, 2, 0),
            ("active", "2026-03-09T07:00:00Z", "user", None, 1, 2, 0),
            ("active", end, "user", None, 1, 2, 0),
        ],
    )
    empty = tmp_path / "empty.db"
    store(empty, [], [])
    collections = []
    for db in (collected, empty):
        assert (
            main(
                [
                    "collect",
                    "--store",
                    str(db),
                    "--start",
                    start,
                    "--end",
                    end,
                    "--calendar-zone",
                    zone,
                ]
            )
            == 0
        )
        path = db.with_suffix(".json")
        path.write_text(capsys.readouterr().out, encoding="utf-8")
        collections.append(str(path))
    legacy = tmp_path / "legacy.json"
    payload = json.loads(empty.with_suffix(".json").read_text(encoding="utf-8"))
    del payload["call_coverage"]
    legacy.write_text(json.dumps(payload), encoding="utf-8")

    assert main(["summarize", "--merges", "2", *collections, str(legacy)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["call_coverage_by_collection"] == [
        {
            "calendar_zone": zone,
            "calls_by_date": {"2026-03-07": 1, "2026-03-08": 0, "2026-03-09": 1},
        },
        {
            "calendar_zone": zone,
            "calls_by_date": {"2026-03-07": 0, "2026-03-08": 0, "2026-03-09": 0},
        },
        None,
    ]
    assert result["roles"]["all"]["tokens_per_merge"] == 3


@pytest.mark.parametrize(
    ("prompt", "output", "expected_rate"),
    [(10, None, None), (None, 10, None), (10, 0, 18)],
)
def test_765_does_not_report_token_rate_for_incomplete_token_totals(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    prompt: int | None,
    output: int | None,
    expected_rate: int | None,
) -> None:
    db = tmp_path / "host.db"
    begin, end = "2026-03-02T08:00:00Z", "2026-03-09T07:00:00Z"
    store(
        db,
        [("a", "WGSExtract/wgsextract-cli", None, begin)],
        [
            ("a", begin, "user", None, prompt, output, 1_000_000_000),
            ("a", begin, "sub-agent", None, 20, 6, 1_000_000_000),
        ],
    )
    assert main(["collect", "--store", str(db), "--start", begin, "--end", end]) == 0
    collection = tmp_path / "host.json"
    collection.write_text(capsys.readouterr().out, encoding="utf-8")

    assert main(["summarize", "--merges", "2", str(collection)]) == 0
    roles = json.loads(capsys.readouterr().out)["roles"]
    assert roles["all"]["tokens_per_merge"] == expected_rate
    assert roles["all"]["missing_prompt"] == int(prompt is None)
    assert roles["all"]["missing_output"] == int(output is None)
    assert roles["subagent"]["tokens_per_merge"] == 13


@pytest.mark.parametrize(
    ("start_suffix", "end_suffix", "expected"),
    [("", "", 2), (".500", ".500", 3)],
)
def test_765_default_denominator_counts_all_merges_in_the_pacific_window(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    start_suffix: str,
    end_suffix: str,
    expected: int,
) -> None:
    db = tmp_path / "host.db"
    begin = f"2026-03-02T00:00:00{start_suffix}-08:00"
    end = f"2026-03-09T00:00:00{end_suffix}-07:00"
    usage_at = "2026-03-02T08:01:00Z"
    store(
        db,
        [("a", "WGSExtract/wgsextract-cli", None, usage_at)],
        [("a", usage_at, "user", None, 90, 10, 6_000_000_000)],
    )
    assert main(["collect", "--store", str(db), "--start", begin, "--end", end]) == 0
    collection = tmp_path / "host.json"
    collection.write_text(capsys.readouterr().out, encoding="utf-8")

    def search(path: str) -> bytes:
        terms = parse_qs(urlsplit(path).query)["q"][0].split()
        lo, hi = next(term for term in terms if term.startswith("merged:"))[7:].split(
            ".."
        )
        # A feature-branch merge must count just like a merge to main.
        activity = [
            ("2026-03-02T07:59:59Z", "main"),
            ("2026-03-02T08:00:00Z", "main"),
            ("2026-03-09T06:59:59Z", "feature"),
            ("2026-03-09T07:00:00Z", "main"),
            ("2026-03-09T07:00:00Z", "feature"),
        ]
        count = sum(
            lo <= at <= hi
            and {"repo:WGSExtract/wgsextract-cli", "is:pr", "is:merged"}.issubset(terms)
            and (
                not any(term.startswith("base:") for term in terms)
                or f"base:{base}" in terms
            )
            for at, base in activity
        )
        return json.dumps({"total_count": count, "incomplete_results": False}).encode()

    monkeypatch.setattr(agent_workflow_usage, "gh_api_bytes", search)
    assert main(["summarize", str(collection)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["repo_merges"] == expected
    assert result["roles"]["all"]["aiu_per_merge"] == 6 / expected


def test_765_incomplete_merge_search_does_not_report_partial_cost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "host.db"
    begin, end = "2026-03-02T08:00:00Z", "2026-03-09T07:00:00Z"
    store(db, [], [])
    assert main(["collect", "--store", str(db), "--start", begin, "--end", end]) == 0
    collection = tmp_path / "host.json"
    collection.write_text(capsys.readouterr().out, encoding="utf-8")

    def incomplete(_: str) -> bytes:
        return b'{"total_count": 1, "incomplete_results": true}'

    monkeypatch.setattr(agent_workflow_usage, "gh_api_bytes", incomplete)
    with pytest.raises(SystemExit) as failed:
        main(["summarize", str(collection)])
    assert failed.value.code == 2
    assert "complete merge count" in capsys.readouterr().err

    def unexpected(_: str) -> bytes:
        pytest.fail("--merges should not use the network")

    monkeypatch.setattr(agent_workflow_usage, "gh_api_bytes", unexpected)
    assert main(["summarize", "--merges", "0", str(collection)]) == 0
    assert json.loads(capsys.readouterr().out)["repo_merges"] == 0
