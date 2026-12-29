"""Failures in historical selector replay evidence."""

import json
import subprocess

from scripts import ci_select_replay as replay

CI_POLICY = True


def test_empty_replay_writes_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "gh_json", lambda *a: [])
    summary = replay.replay("owner/repo", 2, tmp_path, 125)
    assert summary["mean_selected_percent"] is None
    assert json.loads((tmp_path / "summary.json").read_text())["prs"] == 0


def test_timed_out_log_does_not_stop_replay(tmp_path, monkeypatch):
    replies = iter(
        [
            [{"number": 1, "mergedAt": "today", "headRefOid": "abc"}],
            [[{"filename": "README.md"}]],
            [
                {
                    "workflow_runs": [
                        {"id": 1, "conclusion": "failure"},
                        {"id": 2, "conclusion": "failure"},
                    ]
                }
            ],
        ]
    )
    monkeypatch.setattr(replay, "gh_json", lambda *a: next(replies))
    monkeypatch.setattr(
        replay, "test_module_paths", lambda root: [root / "tests/test_one.py"]
    )
    monkeypatch.setattr(replay, "select_tests", lambda paths: "all")
    calls = []

    def download(command, **kwargs):
        calls.append(command)
        assert kwargs.get("timeout") is not None
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(replay.subprocess, "run", download)
    summary = replay.replay("owner/repo", 2, tmp_path, 125)
    assert len(calls) == 2
    assert summary["unavailable_logs"] == 1
