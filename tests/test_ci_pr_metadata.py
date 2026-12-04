"""Regression coverage for the audit's commit and draft metadata failures."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_pr_metadata import main

HEAD = "b" * 40
PR_EVENT = {"pull_request": {"number": 27, "head": {"sha": HEAD}}}
QUEUE_EVENT = {
    "merge_group": {"head_ref": "refs/heads/gh-readonly-queue/main/pr-27-test"}
}


@pytest.mark.parametrize(
    "credit",
    [
        "Co-authored-by: Copilot <223556219+copilot@users.noreply.github.com>",
        "co-authored-by: Claude Code <noreply@anthropic.com>",
        "Co-authored-by: OpenAI Codex <codex@openai.com>",
        "(AI): 🤖 Generated with [Claude Code](https://claude.ai/code)",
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


def test_2068_commit_hook_preserves_human_credits_and_non_ai_provenance(
    tmp_path: Path,
) -> None:
    message = tmp_path / "COMMIT_EDITMSG"
    original = (
        "Make phase comparisons independent of label order\n\n"
        "Generated with bcftools\n"
        "Co-authored-by: Claude Shannon <claude@example.invalid>\n"
        "Co-authored-by: Ada Example <123+ada@users.noreply.github.com>\n"
    )
    message.write_text(original, encoding="utf-8")
    assert main(["commit-message", str(message)]) == 0
    assert message.read_text(encoding="utf-8") == original


def pr(
    *,
    body: str | None,
    author: str = "theontho",
    title: str = "Allow the CLI to read the input",
    labels: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "number": 27,
        "head": {"sha": HEAD},
        "title": title,
        "body": body,
        "user": {"login": author},
        "labels": [{"name": label} for label in labels],
    }


def run_pr(
    tmp_path: Path, metadata: dict[str, Any], *, event: object = PR_EVENT
) -> int:
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return main(["pull-request", str(event_path), str(metadata_path)])


@pytest.mark.parametrize(
    "body",
    [
        "(AI): Correct file loading.\n\nFixes #17 (inputs). Fixes #18 (outputs).",
        "(AI): Correct file loading.\n\nCloses #17",
        "(AI): Correct file loading.\n\nResolves #17",
        "(AI): Correct file loading.\n\nRefs #17",
        "(AI): Part of #17 (input loading). The GUI work is tracked separately.",
    ],
)
def test_2068_agent_pr_accepts_existing_issue_reference_forms(
    tmp_path: Path, body: str
) -> None:
    assert run_pr(tmp_path, pr(body=body)) == 0


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("(AI): Correct file loading; research in #17.", "issue reference"),
        ("Correct file loading.\n\nFixes #17", "start with (AI):"),
    ],
)
def test_2068_agent_pr_body_requires_prefix_and_issue_reference(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    error: str,
) -> None:
    assert run_pr(tmp_path, pr(body=body)) == 1
    assert error in capsys.readouterr().err


@pytest.mark.parametrize(
    "author", ["RandyHarr", "dependabot[bot]", "github-actions[bot]", "pixi-bot[bot]"]
)
def test_2068_collaborators_and_bots_are_exempt(tmp_path: Path, author: str) -> None:
    assert run_pr(tmp_path, pr(body="Generated with Claude Code", author=author)) == 0


def test_2068_human_label_skips_formatting_but_not_attribution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    label = ("human-authored",)
    assert run_pr(tmp_path, pr(body="Correct the file loader.", labels=label)) == 0
    metadata = pr(
        body="More details: https://github.com/copilot/agent/sessions/example",
        title="Generated with Codex",
        labels=label,
    )
    assert run_pr(tmp_path, metadata) == 1
    errors = capsys.readouterr().err
    assert "PR title" in errors and "PR body" in errors
    assert "sessions/example" not in errors


@pytest.mark.parametrize(
    ("title", "body", "error"),
    [
        ("Fix loading (#27)", "(AI): Fix loading.\n\nRefs #17", ""),
        (
            "Generated with Claude Code (#27)",
            "(AI): Fix loading.\n\nRefs #17",
            "PR title",
        ),
        (
            "Fix loading (#27)",
            "(AI): Generated with Claude Code\n\nRefs #17",
            "PR body, line 1",
        ),
        ("Fix loading (#27)", "Fix loading.", "start with (AI):"),
        (
            "Fix loading (#28)",
            "(AI): Fix loading.\n\nRefs #17",
            "does not end with (#27)",
        ),
    ],
)
def test_2068_queue_validates_squash_text_immutable_after_enqueue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    title: str,
    body: str,
    error: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=unused-hooks",
            "commit",
            "-qm",
            f"{title}\n\n{body}",
            "--allow-empty",
        ],
        check=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    queue = {"merge_group": {**QUEUE_EVENT["merge_group"], "head_sha": head}}
    event = tmp_path / "queue.json"
    event.write_text(json.dumps(queue), encoding="utf-8")
    assert main(["pr-number", str(event)]) == 0
    assert capsys.readouterr().out.strip() == "27"
    live_body = (
        "(AI): Fix loading.\n\nRefs #17" if error else "Generated with Claude Code"
    )
    assert run_pr(tmp_path, pr(body=live_body), event=queue) == int(bool(error))
    if error:
        assert error in capsys.readouterr().err


def test_2068_verbose_commit_ignores_scissors_and_git_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    hook_dir = tmp_path / "hooks"
    hook_dir.mkdir()
    git = [
        "git",
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        f"core.hooksPath={hook_dir.as_posix()}",
        "-c",
        "core.commentChar=;",
        "-c",
        "commit.cleanup=strip",
    ]
    subprocess.run([*git, "commit", "-qm", "Base", "--allow-empty"], check=True)
    hook = hook_dir / "commit-msg"
    hook.write_text(
        f"#!/bin/sh\nexec {shlex.quote(Path(sys.executable).as_posix())}"
        ' -m scripts.ci_pr_metadata commit-message "$1"\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)
    path = tmp_path / "fixture.txt"
    path.write_text("https://claude.ai/chat/private-example\n", encoding="utf-8")
    subprocess.run([*git, "add", "--", path.name], check=True)
    editor = tmp_path / "editor.py"
    editor.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "path = Path(sys.argv[1])\n"
        "raw = path.read_text(encoding='utf-8')\n"
        "assert '; ------------------------ >8 ------------------------' in raw\n"
        "assert '+https://claude.ai/chat/private-example' in raw\n"
        "path.write_text('Record fixture\\n\\n; https://claude.ai/chat/comment\\n' + raw, encoding='utf-8')\n",
        encoding="utf-8",
    )
    subprocess.run(
        [*git, "commit", "-qv"],
        env=dict(
            os.environ,
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
            GIT_EDITOR=shlex.join([Path(sys.executable).as_posix(), editor.as_posix()]),
        ),
        check=True,
    )
    assert (
        subprocess.check_output([*git, "log", "-1", "--format=%B"], text=True).strip()
        == "Record fixture"
    )
