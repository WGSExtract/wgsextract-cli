"""Regression coverage for cache replay run identity and path handling."""

import os
import subprocess
from types import SimpleNamespace

import pytest

from scripts import ci_cache_replay as replay

CI_POLICY = True


def replay_fixture(monkeypatch, tmp_path, runs, base):
    """Keep checkout/fingerprints local while exercising the replay selection path."""
    trees = SimpleNamespace(
        directory=tmp_path / "trees",
        checkout=lambda sha: tmp_path,
        fingerprint=lambda sha: SimpleNamespace(hashes={}, names=set()),
        remove=lambda: None,
    )
    monkeypatch.setattr(replay, "Trees", lambda directory: trees)
    monkeypatch.setattr(
        replay,
        "gh_json",
        lambda *args: (
            [{"workflow_runs": runs}]
            if args[0] == "api"
            else [
                {
                    "number": 2,
                    "createdAt": "0",
                    "mergedAt": "9",
                    "headRepository": {"nameWithOwner": "owner/repo"},
                    "headRefName": "reused",
                    "mergeCommit": {"oid": "merge"},
                }
            ]
        ),
    )
    original_git = replay.git
    monkeypatch.setattr(
        replay,
        "git",
        lambda *args: base if args[0] == "merge-base" else original_git(*args),
    )
    monkeypatch.setattr(replay, "ROOT", tmp_path)
    monkeypatch.setattr(
        replay, "selection_context", lambda tree: SimpleNamespace(tests=[])
    )
    selected = []
    monkeypatch.setattr(
        replay, "select_tests", lambda paths, **kwargs: selected.extend(paths) or []
    )
    return selected


def workflow_run(pr, sha, created):
    return {
        "path": ".github/workflows/pr_ci.yml",
        "display_title": "change / ready",
        "created_at": created,
        "head_sha": sha,
        "conclusion": "success",
        "pull_requests": [{"number": pr}],
    }


def initialize_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("commit", "--allow-empty", "-qm", "base")
    return git, git("rev-parse", "HEAD")


def test_ready_runs_are_scoped_to_pr(monkeypatch, tmp_path):
    _, base = initialize_repo(tmp_path)
    runs = [
        workflow_run(1, base, "1"),
        workflow_run(2, base, "2"),
        workflow_run(2, base, "3"),
    ]
    replay_fixture(monkeypatch, tmp_path, runs, base)
    summary = replay.replay("owner/repo", 2, tmp_path / "out", {})
    assert summary["ready_repushes_after_green"] == 1


@pytest.mark.parametrize(
    "names",
    [
        pytest.param(["test_two words.py"], id="spaces"),
        pytest.param(
            ["test_two words.py", "test_new\nline.py"],
            id="spaces-and-newlines",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows filenames cannot contain newlines"
            ),
        ),
    ],
)
def test_changed_paths_preserve_spaces_and_newlines(tmp_path, monkeypatch, names):
    git, base = initialize_repo(tmp_path)
    for name in names:
        (tmp_path / name).write_text("pass\n")
    git("add", ".")
    git("commit", "-qm", "paths")
    head = git("rev-parse", "HEAD")
    runs = [workflow_run(2, base, "1"), workflow_run(2, head, "2")]
    selected = replay_fixture(monkeypatch, tmp_path, runs, base)
    replay.replay("owner/repo", 2, tmp_path / "out", {})
    assert sorted(selected) == sorted(names)


def test_merged_pr_empty_run_associations_use_identity_and_window(
    monkeypatch, tmp_path
):
    _, base = initialize_repo(tmp_path)
    runs = [workflow_run(2, base, value) for value in ("-1", "1", "2", "z")]
    for run in runs:
        run.update(
            pull_requests=[],
            head_branch="reused",
            head_repository={"full_name": "owner/repo"},
        )
    foreign = dict(runs[1], head_repository={"full_name": "other/repo"})
    runs.append(foreign)
    replay_fixture(monkeypatch, tmp_path, runs, base)
    summary = replay.replay("owner/repo", 2, tmp_path / "out", {})
    assert summary["ready_repushes_after_green"] == 1


def test_deleted_fork_runs_are_skipped(monkeypatch):
    pr = {
        "number": 2,
        "createdAt": "1",
        "mergedAt": "3",
        "headRepository": None,
        "headRefName": "reused",
    }
    run = workflow_run(2, "head", "2")
    run.update(pull_requests=[], head_branch="reused", head_repository=None)
    monkeypatch.setattr(replay, "gh_json", lambda *args: [{"workflow_runs": [run]}])
    assert replay.ready_runs("owner/repo", pr) == []
