"""Regression coverage for the #765 agent workflow accounting."""

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from scripts.agent_workflow_usage import main


def store(
    path: Path,
    sessions: Sequence[tuple[str, str | None, str | None, str]],
    usage: Sequence[tuple[str, str, str, str | None, int, int, int | None]],
) -> None:
    with sqlite3.connect(path) as db:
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
