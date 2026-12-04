"""Regression coverage for the audit's commit and draft metadata failures."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_pr_metadata import main

BASE = "a" * 40
HEAD = "b" * 40


@pytest.mark.parametrize(
    "credit",
    [
        "Co-authored-by: Copilot <223556219+copilot@users.noreply.github.com>",
        "co-authored-by: Claude Code <noreply@anthropic.com>",
        "Co-authored-by: OpenAI Codex <codex@openai.com>",
        "🤖 Generated with [Claude Code](https://claude.ai/code)",
        "Copilot-Session: abc\nRun details: https://chatgpt.com/codex/tasks/example",
    ],
)
def test_2068_commit_hook_rejects_tool_attribution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], credit: str
) -> None:
    message = tmp_path / "COMMIT_EDITMSG"
    message.write_text(f"Improve input validation\n\n{credit}\n", encoding="utf-8")
    assert main(["commit-message", str(message)]) == 1
    assert "commit message, line 3" in capsys.readouterr().err


def test_2068_commit_hook_preserves_human_credits(tmp_path: Path) -> None:
    message = tmp_path / "COMMIT_EDITMSG"
    original = (
        "Make phase comparisons independent of label order\n\n"
        "Co-authored-by: Claude Shannon <claude@example.invalid>\n"
        "Co-authored-by: Ada Example <123+ada@users.noreply.github.com>\n"
    )
    message.write_text(original, encoding="utf-8")
    assert main(["commit-message", str(message)]) == 0
    assert message.read_text(encoding="utf-8") == original


def page(
    sha: str,
    message: str,
    *,
    body: str,
    author: str = "theontho",
    title: str = "Allow the CLI to read the input",
    has_next: bool = False,
) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "number": 27,
                    "headRefOid": HEAD,
                    "title": title,
                    "body": body,
                    "author": {"login": author},
                    "commits": {
                        "nodes": [{"commit": {"oid": sha, "message": message}}],
                        "totalCount": 2,
                        "pageInfo": {"hasNextPage": has_next},
                    },
                }
            }
        }
    }


def run_pr(tmp_path: Path, pages: list[dict[str, Any]]) -> int:
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"number": 27, "head": {"sha": HEAD}}}),
        encoding="utf-8",
    )
    metadata = tmp_path / "pages.json"
    metadata.write_text(json.dumps(pages), encoding="utf-8")
    return main(["pull-request", str(event), str(metadata)])


@pytest.mark.parametrize(
    ("author", "body", "error"),
    [
        ("theontho", "(AI): Correct file loading.\n\nRefs #17 (input loading)", ""),
        ("theontho", "(AI): Correct file loading.\n\nFixes #17", ""),
        ("theontho", "(AI): Correct file loading; research in #17.", "issue reference"),
        ("theontho", "Correct file loading.\n\nFixes #17", "start with (AI):"),
        ("collaborator", "Correct file loading.", ""),
    ],
)
def test_2068_agent_pr_body_requires_prefix_and_issue_reference(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    author: str,
    body: str,
    error: str,
) -> None:
    pages = [
        page(BASE, "Refactor loader", body=body, author=author, has_next=True),
        page(HEAD, "Verify loading", body=body, author=author),
    ]
    assert run_pr(tmp_path, pages) == bool(error)
    if error:
        assert error in capsys.readouterr().err


def test_2068_checks_all_commit_pages_and_squash_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "More details: https://github.com/copilot/agent/sessions/example"
    title = "Generated with Codex"
    pages = [
        page(
            BASE,
            "Fix bug\n\nCodex-Session-ID: hidden",
            body=body,
            title=title,
            has_next=True,
        ),
        page(HEAD, "Add regression", body=body, title=title),
    ]
    assert run_pr(tmp_path, pages) == 1
    errors = capsys.readouterr().err
    assert (
        "PR title" in errors and "PR body" in errors and f"commit {BASE[:12]}" in errors
    )
    assert "hidden" not in errors and "sessions/example" not in errors


def test_2068_incomplete_commit_pages_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "(AI): Fix loading.\n\nRefs #17"
    assert run_pr(tmp_path, [page(HEAD, "Fix loading", body=body)]) == 1
    assert "do not cover" in capsys.readouterr().err


def test_2068_queue_checks_only_new_commit_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)

    def commit(message: str) -> str:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=CI",
                "-c",
                "user.email=ci@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                message,
                "--allow-empty",
            ],
            check=True,
        )
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    base = commit("Old base commit\n\nCopilot-Session: old")
    clean = commit("Queue squash\n\n(AI): Fix loading.\n\nRefs #17")
    dirty = commit("Queue squash\n\nCo-authored-by: Copilot <copilot@github.com>")
    event = tmp_path / "event.json"
    for head, expected in ((clean, 0), (dirty, 1)):
        event.write_text(
            json.dumps({"merge_group": {"base_sha": base, "head_sha": head}}),
            encoding="utf-8",
        )
        assert main(["merge-group", str(event)]) == expected
    assert f"queue commit {dirty[:12]}" in capsys.readouterr().err
