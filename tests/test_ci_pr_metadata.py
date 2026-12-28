"""Regression coverage for the audit's commit and draft metadata failures."""

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_pr_metadata import main

CI_POLICY = True

HEAD = "b" * 40
PR_EVENT = {"pull_request": {"number": 27, "head": {"sha": HEAD}}}
QUEUE_EVENT = {
    "merge_group": {"head_ref": "refs/heads/gh-readonly-queue/main/pr-27-test"}
}
_QUEUE_SQUASH_CASES = (
    (
        "Fix loading (#27)",
        "No prefix or issue reference needed in the queue.",
        "",
        False,
    ),
    (
        "Generated with Claude Code (#27)",
        "(AI): Fix loading.\n\nRefs #17",
        "queued squash commit, line 1",
        False,
    ),
    (
        "Fix loading (#27)",
        "(AI): Generated with Claude Code\n\nRefs #17",
        "queued squash commit, line 3",
        False,
    ),
    (
        "Fix loading (#27)",
        "Fix loading.\n\n---------\n\nCo-authored-by: Copilot <copilot@github.com>",
        "queued squash commit, line 7",
        True,
    ),
)


def _fast_import_empty_commits(
    repo: Path, entries: list[tuple[str, str, str | None]]
) -> None:
    """Create empty commits in ``repo`` with a single ``git fast-import`` call."""
    chunks: list[bytes] = []
    for index, (ref, message, parent_mark) in enumerate(entries, start=1):
        encoded = message.encode()
        chunks.append(
            f"commit {ref}\n"
            f"mark :{index}\n"
            f"committer CI <ci@example.invalid> 1700000000 +0000\n"
            f"data {len(encoded)}\n".encode()
            + encoded
            + b"\n"
        )
        if parent_mark is not None:
            chunks.append(f"from {parent_mark}\n".encode())
    chunks.append(b"done\n")
    subprocess.run(
        [
            "git",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            "fast-import",
            "--quiet",
            "--done",
        ],
        cwd=repo,
        input=b"".join(chunks),
        check=True,
    )


@pytest.fixture(scope="module")
def _queue_git_repo(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, str]]:
    repo = tmp_path_factory.mktemp("ci-pr-metadata-queue")
    subprocess.run(["git", "init", "-q", "--template="], cwd=repo, check=True)
    messages = [f"{title}\n\n{body}" for title, body, _, _ in _QUEUE_SQUASH_CASES]
    refs = [f"refs/heads/case-{i}" for i in range(len(messages))]
    _fast_import_empty_commits(
        repo, [(ref, msg, None) for ref, msg in zip(refs, messages, strict=True)]
    )
    shas = subprocess.check_output(
        ["git", "rev-parse", *refs], cwd=repo, text=True
    ).splitlines()
    return repo, dict(zip(messages, shas, strict=True))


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


def pr_page(
    metadata: dict[str, Any],
    *,
    sha: str = HEAD,
    message: str = "Improve input validation",
    count: int = 1,
    more: bool = False,
) -> dict[str, Any]:
    pull = {
        "number": metadata["number"],
        "headRefOid": metadata["head"]["sha"],
        "title": metadata["title"],
        "body": metadata["body"] or "",
        "author": metadata["user"],
        "labels": {"nodes": metadata["labels"]},
        "commits": {
            "totalCount": count,
            "pageInfo": {"hasNextPage": more},
            "nodes": [{"commit": {"oid": sha, "message": message}}],
        },
    }
    return {"data": {"repository": {"pullRequest": pull}}}


def run_pr(
    tmp_path: Path,
    metadata: dict[str, Any] | list[dict[str, Any]],
    *,
    event: object = PR_EVENT,
) -> int:
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    metadata_path = tmp_path / "metadata.json"
    response = (
        [pr_page(metadata)]
        if isinstance(metadata, dict)
        and isinstance(event, dict)
        and "pull_request" in event
        else metadata
    )
    metadata_path.write_text(json.dumps(response), encoding="utf-8")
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


def test_2068_branch_trailers_fail_pr_checks_even_with_clean_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    metadata = pr(body="Correct the file loader.", labels=("human-authored",))
    legacy = "a" * 40
    pages = [
        pr_page(
            metadata,
            sha=legacy,
            message="Prepare loader\n\nCo-authored-by: Copilot <copilot@github.com>",
            count=2,
            more=True,
        ),
        pr_page(metadata, count=2),
    ]
    assert run_pr(tmp_path, pages) == 1
    assert (
        f"branch commit {legacy[:12]}, line 3: remove AI-tool co-author"
        in capsys.readouterr().err
    )


def test_2068_strip_attribution_keeps_human_trailers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = (
        "Preserve the header\n\nGenerated with bcftools\n\n"
        "Co-authored-by: Ada Example <ada@example.invalid>\n"
    )
    message = (
        original
        + "Copilot-Session: abc\nCo-authored-by: Copilot <copilot@github.com>\n"
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(message))
    assert main(["strip-attribution"]) == 0
    assert capsys.readouterr().out == original


@pytest.mark.parametrize(
    ("title", "body", "error", "trailer_hint"),
    _QUEUE_SQUASH_CASES,
)
def test_2068_queue_validates_squash_text_immutable_after_enqueue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _queue_git_repo: tuple[Path, dict[str, str]],
    title: str,
    body: str,
    error: str,
    trailer_hint: bool,
) -> None:
    repo, shas = _queue_git_repo
    monkeypatch.chdir(repo)
    head = shas[f"{title}\n\n{body}"]
    queue = {"merge_group": {**QUEUE_EVENT["merge_group"], "head_sha": head}}
    event = tmp_path / "queue.json"
    event.write_text(json.dumps(queue), encoding="utf-8")
    assert main(["pr-number", str(event)]) == 0
    assert capsys.readouterr().out.strip() == "27"
    live_body = (
        "(AI): Fix loading.\n\nRefs #17" if error else "Generated with Claude Code"
    )
    assert run_pr(tmp_path, pr(body=live_body), event=queue) == int(bool(error))
    diagnostics = capsys.readouterr().err
    assert error in diagnostics
    assert ("these come from branch commits" in diagnostics) is trailer_hint
    if trailer_hint:
        assert "strip-attribution" in diagnostics


def test_2068_verbose_commit_ignores_scissors_and_git_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "--template="], check=True)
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
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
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
    if os.name != "nt" and shutil.which("sh") and shutil.which("grep"):
        editor_sh = tmp_path / "editor.sh"
        editor_sh.write_bytes(
            b"#!/bin/sh\n"
            b"set -eu\n"
            b'if [ "$#" -ne 1 ]; then exit 2; fi\n'
            b"grep -Fq -- '; ------------------------ >8 ------------------------' \"$1\" || exit 2\n"
            b"grep -Fq -- '+https://claude.ai/chat/private-example' \"$1\" || exit 2\n"
            b'tmp="$1.tmp.$$"\n'
            b"printf 'Record fixture\\n\\n; https://claude.ai/chat/comment\\n' > \"$tmp\"\n"
            b'cat "$1" >> "$tmp"\n'
            b'mv "$tmp" "$1"\n'
        )
        editor_sh.chmod(0o755)
        git_editor = shlex.quote(editor_sh.as_posix())
    else:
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
        git_editor = shlex.join([Path(sys.executable).as_posix(), editor.as_posix()])
    subprocess.run(
        [*git, "commit", "-qv"],
        env=dict(
            os.environ,
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
            GIT_EDITOR=git_editor,
        ),
        check=True,
    )
    assert (
        subprocess.check_output([*git, "log", "-1", "--format=%B"], text=True).strip()
        == "Record fixture"
    )


@pytest.mark.parametrize(
    ("body", "title", "error"),
    [
        ("Correct file loading.\n\nFixes #17", "Fix loading", "start with (AI):"),
        ("(AI): Correct file loading; see #17.", "Fix loading", "issue reference"),
        ("(AI): Fixes #17\n\nGenerated with Claude Code", "Fix loading", "PR body"),
        ("(AI): Fixes #17", "Generated with Codex", "PR title"),
    ],
)
def test_pr_body_command_rejects_draft_bodies_the_ready_check_rejects(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    title: str,
    error: str,
) -> None:
    draft = tmp_path / "body.md"
    draft.write_text(body, encoding="utf-8")
    assert main(["pr-body", str(draft), "--title", title]) == 1
    assert error in capsys.readouterr().err
    assert run_pr(tmp_path, pr(body=body, title=title)) == 1


def test_pr_body_command_checks_branch_commits_since_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(
        ["git", "init", "-q", "--template=", "--initial-branch=main"], check=True
    )
    credit = "Co-authored-by: Copilot <copilot@github.com>"
    _fast_import_empty_commits(
        tmp_path,
        [
            ("refs/heads/main", "Base", None),
            ("refs/heads/main", f"Prepare loader\n\n{credit}", ":1"),
        ],
    )
    draft = tmp_path / "body.md"
    draft.write_text("(AI): Correct file loading.\n\nFixes #17\n", encoding="utf-8")
    assert main(["pr-body", str(draft), "--base", "HEAD"]) == 0
    assert main(["pr-body", str(draft), "--base", "HEAD~1"]) == 1
    assert "line 3: remove AI-tool co-author" in capsys.readouterr().err


@pytest.fixture(scope="module")
def capped_history(tmp_path_factory):
    root = tmp_path_factory.mktemp("metadata-capped")
    histories = {}
    for kind in ("clean", "bad"):
        repo = root / kind
        subprocess.run(
            ["git", "init", "-q", "--template=", "--initial-branch=main", str(repo)],
            check=True,
        )
        entries = [("refs/heads/main", "Base", None)]
        for number in range(1, 261):
            message = f"Change {number}"
            if kind == "bad" and number == 255:
                message += "\n\nCo-authored-by: Copilot <copilot@github.com>"
            entries.append(("refs/heads/topic", message, f":{number}"))
        _fast_import_empty_commits(repo, entries)
        base = subprocess.check_output(
            ["git", "rev-parse", "main"], cwd=repo, text=True
        ).strip()
        shas = subprocess.check_output(
            ["git", "rev-list", "--reverse", "main..topic"], cwd=repo, text=True
        ).splitlines()
        messages = [entry[1] for entry in entries[1:]]
        histories[kind] = (repo, base, shas, messages)
    return histories


def _capped_pages(history, *, count=260):
    _repo, base, shas, messages = history
    metadata = pr(body="(AI): Fix metadata\n\nRefs #3176")
    metadata["head"]["sha"] = shas[-1]
    # Reproduce the API's 250-node cap while retaining the actual PR head.
    nodes = [
        {"commit": {"oid": sha, "message": message}}
        for sha, message in zip(shas, messages, strict=True)
    ]
    visible = nodes[:249] + nodes[-1:]
    pages = []
    for index, chunk in enumerate((visible[:100], visible[100:200], visible[200:])):
        page = pr_page(metadata, count=count, more=index < 2)
        page["data"]["repository"]["pullRequest"]["commits"]["nodes"] = chunk
        pages.append(page)
    event = {
        "pull_request": {"number": 27, "head": {"sha": shas[-1]}, "base": {"sha": base}}
    }
    return pages, event


def test_capped_pr_commits_are_verified_from_complete_git_history(
    tmp_path, monkeypatch, capped_history
):
    history = capped_history["clean"]
    monkeypatch.chdir(history[0])
    pages, event = _capped_pages(history)
    assert run_pr(tmp_path, pages, event=event) == 0


def test_capped_pr_rejects_bad_commit_beyond_api_limit(
    tmp_path, monkeypatch, capsys, capped_history
):
    history = capped_history["bad"]
    monkeypatch.chdir(history[0])
    pages, event = _capped_pages(history)
    assert run_pr(tmp_path, pages, event=event) == 1
    error = capsys.readouterr().err
    assert history[2][254][:12] in error
    assert "AI-tool co-author" in error


def test_capped_pr_rejects_shallow_history(
    tmp_path, monkeypatch, capsys, capped_history
):
    history = capped_history["clean"]
    shallow = tmp_path / "shallow"
    subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--depth=1",
            "--branch=topic",
            history[0].as_uri(),
            str(shallow),
        ],
        check=True,
    )
    monkeypatch.chdir(shallow)
    pages, event = _capped_pages(history)
    assert run_pr(tmp_path, pages, event=event) == 1
    assert "shallow" in capsys.readouterr().err


def test_capped_pr_requires_git_count_to_match_reported_count(
    tmp_path, monkeypatch, capsys, capped_history
):
    history = capped_history["clean"]
    monkeypatch.chdir(history[0])
    pages, event = _capped_pages(history, count=261)
    assert run_pr(tmp_path, pages, event=event) == 1
    assert "Git commit count" in capsys.readouterr().err


def test_capped_pr_requires_api_messages_to_match_git(
    tmp_path, monkeypatch, capsys, capped_history
):
    history = capped_history["clean"]
    monkeypatch.chdir(history[0])
    pages, event = _capped_pages(history)
    pages[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
        "message"
    ] = "Different message"
    assert run_pr(tmp_path, pages, event=event) == 1
    assert "API commit does not match Git" in capsys.readouterr().err
