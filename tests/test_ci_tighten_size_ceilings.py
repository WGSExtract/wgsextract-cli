"""Unit and workflow-contract tests for weekly size-ceiling tightening (#2433)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import ci_tighten_size_ceilings as tightener
from scripts import validate_github_actions as actions_policy
from tests.test_github_actions_policy import WORKFLOWS, matches_workflow_condition

CI_POLICY = True


def _write_repo(
    root: Path,
    *,
    py_files: dict[str, int],
    py_baseline: dict[str, int],
    next_files: dict[str, int],
    next_baseline: dict[str, int],
) -> tuple[Path, Path]:
    for rel, lines in py_files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("pass\n" * lines, encoding="utf-8")
    for rel, lines in next_files.items():
        path = root / "gui" / "next" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// line\n" * lines, encoding="utf-8")
    py_json = root / tightener.PYTHON_BASELINE_REL
    py_json.parent.mkdir(parents=True, exist_ok=True)
    py_json.write_text(
        json.dumps({"version": 1, "files": py_baseline}, indent=2) + "\n",
        encoding="utf-8",
    )
    next_json = root / tightener.NEXT_BASELINE_REL
    next_json.parent.mkdir(parents=True, exist_ok=True)
    next_json.write_text(
        json.dumps(next_baseline, indent=2) + "\n",
        encoding="utf-8",
    )
    return py_json, next_json


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=root, text=True, encoding="utf-8"
    ).strip()


def _init_git_repo(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "initial")
    return _git(root, "rev-parse", "HEAD")


def test_2433_diff_ceilings_reports_lowered_and_removed_entries_sorted() -> None:
    before = {
        "src/unchanged.py": 1100,
        "src/lowered.py": 1200,
        "src/retired.py": 1050,
    }
    after = {
        "src/unchanged.py": 1100,
        "src/lowered.py": 1150,
    }
    assert tightener.diff_ceilings(before, after, scope=tightener.PYTHON_SCOPE) == [
        tightener.CeilingChange(
            scope=tightener.PYTHON_SCOPE, path="src/lowered.py", old=1200, new=1150
        ),
        tightener.CeilingChange(
            scope=tightener.PYTHON_SCOPE, path="src/retired.py", old=1050, new=None
        ),
    ]


@pytest.mark.parametrize(
    ("before", "after", "match"),
    [
        ({"src/a.py": 1100}, {"src/a.py": 1101}, "ceiling raised from 1100 to 1101"),
        ({"src/a.py": 1100}, {"src/a.py": 1100, "src/b.py": 1050}, "ceiling added"),
        ({}, {"src/new.svelte": 900}, "ceiling added"),
    ],
)
def test_2433_diff_ceilings_rejects_raised_or_added_ceilings(
    before: dict[str, int], after: dict[str, int], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        tightener.diff_ceilings(before, after, scope=tightener.PYTHON_SCOPE)


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (tightener.parse_python_baseline, '{"version": 2, "files": {}}'),
        (tightener.parse_python_baseline, '{"version": 1, "files": {"a.py": true}}'),
        (tightener.parse_python_baseline, '{"version": 1, "files": {"a.py": 0}}'),
        (tightener.parse_next_baseline, '["not", "an", "object"]'),
        (tightener.parse_next_baseline, '{"src/App.svelte": true}'),
        (tightener.parse_next_baseline, '{"src/App.svelte": -5}'),
    ],
)
def test_2433_baseline_parsers_reject_malformed_entries(
    parser: object, payload: str
) -> None:
    assert callable(parser)
    with pytest.raises(ValueError):
        parser(payload)


def test_2433_format_changes_markdown_and_pr_body_list_old_and_new_values() -> None:
    changes = [
        tightener.CeilingChange(
            scope=tightener.PYTHON_SCOPE,
            path="scripts/sample.py",
            old=1061,
            new=1060,
        ),
        tightener.CeilingChange(
            scope=tightener.PYTHON_SCOPE,
            path="tests/test_sample.py",
            old=1223,
            new=None,
        ),
        tightener.CeilingChange(
            scope=tightener.NEXT_SCOPE,
            path="src/App.svelte",
            old=961,
            new=957,
        ),
    ]
    markdown = tightener.format_changes_markdown(changes)
    assert "### Python (`scripts/python_size_baseline.json`)" in markdown
    assert "| `scripts/sample.py` | 1061 | 1060 |" in markdown
    assert "| `tests/test_sample.py` | 1223 | removed (default) |" in markdown
    assert "### Next UI (`gui/tools/next_size_baseline.json`)" in markdown
    assert "| `src/App.svelte` | 961 | 957 |" in markdown

    body = tightener.format_pr_body(
        changes,
        run_url="https://github.com/WGSExtract/wgsextract-cli/actions/runs/12345",
        repository="WGSExtract/wgsextract-cli",
        head_sha="a" * 40,
    )
    assert markdown.strip() in body
    assert "https://github.com/WGSExtract/wgsextract-cli/actions/runs/12345" in body
    assert f"--commit {'a' * 40}" in body


def test_2433_format_changes_omits_unchanged_scope_and_handles_empty() -> None:
    only_next = [
        tightener.CeilingChange(
            scope=tightener.NEXT_SCOPE, path="src/App.svelte", old=961, new=957
        )
    ]
    markdown = tightener.format_changes_markdown(only_next)
    assert "Next UI" in markdown
    assert "Python" not in markdown
    assert tightener.format_changes_markdown([]) == ""
    with pytest.raises(ValueError, match="without ceiling changes"):
        tightener.format_pr_body(
            [],
            run_url="https://example.invalid/run",
            repository="owner/repo",
            head_sha="b" * 40,
        )


def test_2433_run_tighteners_updates_both_baselines_and_writes_markdown(
    tmp_path: Path,
) -> None:
    py_json, next_json = _write_repo(
        tmp_path,
        py_files={"src/large.py": 840, "tests/shrunk.py": 800},
        py_baseline={"src/large.py": 880, "tests/shrunk.py": 850},
        next_files={"src/App.svelte": 830, "src/Small.ts": 790},
        next_baseline={"src/App.svelte": 860, "src/Small.ts": 820},
    )
    out_md = tmp_path / "out/changes.md"
    code = tightener.main(
        ["tighten", "--root", str(tmp_path), "--output-markdown", str(out_md)]
    )
    assert code == 0
    assert json.loads(py_json.read_text(encoding="utf-8")) == {
        "version": 1,
        "files": {"src/large.py": 840},
    }
    assert json.loads(next_json.read_text(encoding="utf-8")) == {"src/App.svelte": 830}
    summary = out_md.read_text(encoding="utf-8")
    assert "| `src/large.py` | 880 | 840 |" in summary
    assert "| `tests/shrunk.py` | 850 | removed (default) |" in summary
    assert "| `src/App.svelte` | 860 | 830 |" in summary
    assert "| `src/Small.ts` | 820 | removed (default) |" in summary


def test_2433_run_tighteners_is_noop_when_no_ceiling_drops_even_with_formatting_diff(
    tmp_path: Path,
) -> None:
    py_json, next_json = _write_repo(
        tmp_path,
        py_files={"src/large.py": 1080},
        py_baseline={"src/large.py": 1080},
        next_files={"src/App.svelte": 860},
        next_baseline={"src/App.svelte": 860},
    )
    # Compact formatting triggers a byte-level rewrite in check_python_size --refresh
    # even though no ceiling value changes; the helper must keep it a no-op.
    py_json.write_text(
        '{"version":1,"files":{"src/large.py":1080}}\n', encoding="utf-8"
    )
    py_before = py_json.read_bytes()
    next_before = next_json.read_bytes()

    out_md = tmp_path / "out/changes.md"
    assert (
        tightener.main(
            ["tighten", "--root", str(tmp_path), "--output-markdown", str(out_md)]
        )
        == 0
    )
    assert py_json.read_bytes() == py_before
    assert next_json.read_bytes() == next_before
    assert out_md.read_text(encoding="utf-8") == ""


def test_2433_run_tighteners_restores_baselines_if_a_tightener_raises_a_ceiling(
    tmp_path: Path,
) -> None:
    py_json, next_json = _write_repo(
        tmp_path,
        py_files={"src/large.py": 1080},
        py_baseline={"src/large.py": 1080},
        next_files={"src/App.svelte": 860},
        next_baseline={"src/App.svelte": 860},
    )
    py_before = py_json.read_bytes()
    next_before = next_json.read_bytes()

    bad_checker = tmp_path / "bad_checker.py"
    bad_checker.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[sys.argv.index('--baseline') + 1])\n"
        "path.write_text(json.dumps({'version': 1, 'files': {'src/large.py': 1090}}) + '\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="ceiling raised from 1080 to 1090"):
        tightener.run_tighteners(tmp_path, python_checker=bad_checker)
    assert py_json.read_bytes() == py_before
    assert next_json.read_bytes() == next_before


def test_2433_run_tighteners_fails_and_restores_when_ceiling_is_exceeded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    py_json, next_json = _write_repo(
        tmp_path,
        py_files={"src/large.py": 1050},
        py_baseline={"src/large.py": 1080},
        next_files={"src/App.svelte": 861},
        next_baseline={"src/App.svelte": 860},
    )
    py_before = py_json.read_bytes()
    next_before = next_json.read_bytes()

    code = tightener.main(["tighten", "--root", str(tmp_path)])
    assert code == 1
    assert "Tightener failed" in capsys.readouterr().err
    assert py_json.read_bytes() == py_before
    assert next_json.read_bytes() == next_before


def test_2433_verify_checks_git_diff_and_renders_pr_body(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    py_json, next_json = _write_repo(
        tmp_path,
        py_files={"src/large.py": 1040},
        py_baseline={"src/large.py": 1080},
        next_files={"src/App.svelte": 830},
        next_baseline={"src/App.svelte": 860},
    )
    base_sha = _init_git_repo(tmp_path)

    # No change yet -> verify rejects empty diff.
    assert (
        tightener.main(["verify", "--root", str(tmp_path), "--base-ref", "HEAD"]) == 1
    )
    assert "No size ceilings were lowered or removed" in capsys.readouterr().err

    # Raised ceiling -> verify rejects it.
    next_json.write_text(
        json.dumps({"src/App.svelte": 870}, indent=2) + "\n", encoding="utf-8"
    )
    assert (
        tightener.main(["verify", "--root", str(tmp_path), "--base-ref", "HEAD"]) == 1
    )
    assert "ceiling raised from 860 to 870" in capsys.readouterr().err

    # Legitimate tightening -> verify passes and renders PR body from git commits.
    py_json.write_text(
        json.dumps({"version": 1, "files": {"src/large.py": 1040}}, indent=2) + "\n",
        encoding="utf-8",
    )
    next_json.write_text(
        json.dumps({"src/App.svelte": 830}, indent=2) + "\n", encoding="utf-8"
    )
    assert (
        tightener.main(["verify", "--root", str(tmp_path), "--base-ref", "HEAD"]) == 0
    )

    _git(tmp_path, "add", tightener.PYTHON_BASELINE_REL, tightener.NEXT_BASELINE_REL)
    _git(tmp_path, "commit", "-q", "-m", "chore(ci): tighten size ceilings")
    head_sha = _git(tmp_path, "rev-parse", "HEAD")

    body_path = tmp_path / "pr-body.md"
    code = tightener.main(
        [
            "verify",
            "--root",
            str(tmp_path),
            "--base-ref",
            base_sha,
            "--head-ref",
            head_sha,
            "--pr-body",
            str(body_path),
            "--run-url",
            "https://github.com/WGSExtract/wgsextract-cli/actions/runs/99",
            "--repository",
            "WGSExtract/wgsextract-cli",
            "--head-sha",
            head_sha,
        ]
    )
    assert code == 0
    body = body_path.read_text(encoding="utf-8")
    assert "| `src/large.py` | 1080 | 1040 |" in body
    assert "| `src/App.svelte` | 860 | 830 |" in body
    assert f"--commit {head_sha}" in body


def test_2433_workflow_contract_enforces_main_only_rolling_pr_and_minimal_perms() -> (
    None
):
    workflow_path = WORKFLOWS / "tighten_size_ceilings.yml"
    text = workflow_path.read_text(encoding="utf-8")
    assert (
        actions_policy.validate_workflow(
            Path(".github/workflows/tighten_size_ceilings.yml"), text
        )
        == []
    )

    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    events = workflow["on"]
    assert set(events) == {"schedule", "workflow_dispatch"}
    assert len(events["schedule"]) == 1

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "tighten-size-ceilings",
        "cancel-in-progress": "false",
    }

    tighten_job = workflow["jobs"]["tighten"]
    pr_job = workflow["jobs"]["pull-request"]

    assert matches_workflow_condition(
        tighten_job["if"], {"github.ref": "refs/heads/main"}
    )
    assert not matches_workflow_condition(
        tighten_job["if"], {"github.ref": "refs/heads/feature"}
    )
    assert not matches_workflow_condition(
        tighten_job["if"], {"github.ref": "refs/tags/main"}
    )

    assert pr_job["needs"] == "tighten"
    assert pr_job["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
    }
    assert pr_job["env"]["BRANCH"] == "bot/tighten-size-ceilings"
    assert pr_job["env"]["BASE"] == "main"
    assert not matches_workflow_condition(
        pr_job["if"],
        {
            "needs.tighten.result": "success",
            "github.ref": "refs/heads/feature",
            "needs.tighten.outputs.changed": "true",
            "needs.tighten.outputs.open_pr": "",
        },
    )
    assert not matches_workflow_condition(
        pr_job["if"],
        {
            "needs.tighten.result": "success",
            "github.ref": "refs/heads/main",
            "needs.tighten.outputs.changed": "false",
            "needs.tighten.outputs.open_pr": "",
        },
    )
    assert matches_workflow_condition(
        pr_job["if"],
        {
            "needs.tighten.result": "success",
            "github.ref": "refs/heads/main",
            "needs.tighten.outputs.changed": "true",
            "needs.tighten.outputs.open_pr": "",
        },
    )
    assert "HEAD:refs/heads/$BRANCH" in text
    assert "HEAD:refs/heads/main" not in text
    assert f"{sys.executable}" not in text  # never hardcode a local interpreter path
