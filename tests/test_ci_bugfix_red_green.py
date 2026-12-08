"""Unit and fixture-repo tests for the bugfix red->green PR check (#2290)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci_bugfix_policy import (
    classify_pull_request,
    evaluate_policy,
    find_bug_issues,
    parse_closing_issues,
    parse_no_regression_reason,
)
from scripts.ci_bugfix_red_green import (
    main as bugfix_main,
)
from scripts.ci_bugfix_red_green import (
    touched_nodes_in_module,
    verify_red_green,
)
from scripts.ci_test_dependencies import ROOT

REPO = "WGSExtract/wgsextract-cli"
GIT_COMMIT = (
    "git",
    "-c",
    "user.name=CI Test",
    "-c",
    "user.email=ci@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "commit",
    "-qm",
)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Fixes #123", [123]),
        ("closes: #42", [42]),
        ("(AI): Resolves #99 (crash on empty BAM)", [99]),
        ("Fix #10, closed #20 and fixed #10", [10, 20]),
        ("Closes wgsextract/wgsextract-cli#55", [55]),
        ("Resolved https://github.com/WGSExtract/wgsextract-cli/issues/77", [77]),
        ("Closes other-org/other-repo#88", []),
        ("Fixes https://github.com/other-org/other-repo/issues/88", []),
        ("(AI): Part of #2290\nRefs #100\nSee #101\nRelated to #102", []),
        ("bug-fixes #12\nunfixes #13\nFixes #0\nCloses #123abc", []),
        (
            "<!-- Fixes #1 -->\n"
            "`Closes #2`\n"
            "```md\nResolves #3\n```\n"
            "~~~\nFixes #4\n~~~\n"
            "Fixes #5\n",
            [5],
        ),
        ("(Closes #64).", [64]),
    ],
)
def test_2290_parse_closing_issues(body: str, expected: list[int]) -> None:
    assert parse_closing_issues(body, REPO) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("No-regression-test: docs-only wording fix", "docs-only wording fix"),
        (
            "- **No-regression-test:** Windows `.bat` installer only",
            "Windows `.bat` installer only",
        ),
        (
            "no-regression-test:   untestable on Linux runner  ",
            "untestable on Linux runner",
        ),
        ("No-regression-test: ", None),
        ("No-regression-test: TBD", None),
        ("No-regression-test: N/A", None),
        ("No-regression-test: -----", None),
        ("No-regression-test: fix", None),
        ("<!-- No-regression-test: hidden comment -->", None),
        ("```\nNo-regression-test: example in fenced block\n```", None),
        ("No escape hatch here", None),
    ],
)
def test_2290_parse_no_regression_reason(body: str, expected: str | None) -> None:
    assert parse_no_regression_reason(body) == expected


def test_2290_find_bug_issues_filters_non_bugs_prs_and_missing() -> None:
    issues: dict[int, dict[str, Any] | None] = {
        10: {"labels": [{"name": "enhancement"}]},
        20: {"labels": [{"name": "Bug"}, {"name": "cli"}]},
        30: {
            "labels": [{"name": "bug"}],
            "pull_request": {"url": "https://example/30"},
        },
        40: None,
        50: {"labels": [{"name": "bug"}]},
    }
    assert find_bug_issues([50, 10, 20, 30, 40, 20], issues.__getitem__) == (20, 50)


def test_2290_evaluate_policy_covers_draft_exempt_error_and_run() -> None:
    draft = evaluate_policy(
        is_draft=True,
        pr_body="Fixes #10",
        pr_labels=[],
        bug_issues=[10],
    )
    assert draft.status == "skip-draft"
    assert not draft.required

    non_bug = evaluate_policy(
        is_draft=False,
        pr_body="Closes #10",
        pr_labels=[],
        bug_issues=[],
    )
    assert non_bug.status == "not-applicable"
    assert not non_bug.required

    exempt = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10\nNo-regression-test: Windows batch installer only",
        pr_labels=["no-regression-test"],
        bug_issues=[10],
    )
    assert exempt.status == "exempt"
    assert not exempt.required
    assert exempt.reason == "Windows batch installer only"

    missing_reason = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10",
        pr_labels=["NO-REGRESSION-TEST"],
        bug_issues=[10],
    )
    assert missing_reason.status == "error-missing-reason"
    assert missing_reason.required
    assert (
        missing_reason.error and "No-regression-test: <reason>" in missing_reason.error
    )

    reason_without_label = evaluate_policy(
        is_draft=False,
        pr_body="Fixes #10\nNo-regression-test: trying to skip without label",
        pr_labels=[],
        bug_issues=[10],
    )
    assert reason_without_label.status == "run"
    assert reason_without_label.required
    assert reason_without_label.should_run_tests


def test_2290_classify_pull_request_skips_issue_api_when_no_closing_refs() -> None:
    issue_calls: list[int] = []

    def fetch_issue(number: int) -> dict[str, Any] | None:
        issue_calls.append(number)
        return {"labels": [{"name": "bug"}]}

    decision = classify_pull_request(
        pr_number=99,
        event_draft=False,
        repository=REPO,
        fetch_pr=lambda _n: {
            "draft": False,
            "body": "(AI): Part of #2290 (not closing)",
            "labels": [],
        },
        fetch_issue=fetch_issue,
    )
    assert decision.status == "not-applicable"
    assert issue_calls == []


def test_2290_classify_pull_request_honors_live_draft_status() -> None:
    pr_calls: list[int] = []
    decision = classify_pull_request(
        pr_number=101,
        event_draft=True,
        repository=REPO,
        fetch_pr=lambda n: pr_calls.append(n) or {},
        fetch_issue=lambda _n: None,
    )
    assert decision.status == "skip-draft"
    assert pr_calls == []

    live_draft = classify_pull_request(
        pr_number=102,
        event_draft=False,
        repository=REPO,
        fetch_pr=lambda _n: {"draft": True, "body": "Fixes #1", "labels": []},
        fetch_issue=lambda _n: {"labels": [{"name": "bug"}]},
    )
    assert live_draft.status == "skip-draft"


def test_2290_touched_nodes_in_module_targets_only_changed_tests() -> None:
    source = (
        "import pytest\n"
        "\n"
        "HELPER = 1\n"
        "\n"
        "def test_first():\n"
        "    assert True\n"
        "\n"
        "@pytest.mark.parametrize('x', [1, 2])\n"
        "def test_second(x):\n"
        "    assert x > 0\n"
        "\n"
        "class TestGroup:\n"
        "    VALUE = 1\n"
        "    def test_a(self):\n"
        "        assert True\n"
        "    def test_b(self):\n"
        "        assert True\n"
    )
    path = "tests/test_sample.py"
    assert touched_nodes_in_module(path, source, {6}) == [f"{path}::test_first"]
    assert touched_nodes_in_module(path, source, {8}) == [f"{path}::test_second"]
    assert touched_nodes_in_module(path, source, {15}) == [f"{path}::TestGroup::test_a"]
    assert touched_nodes_in_module(path, source, {13}) == [f"{path}::TestGroup"]
    assert touched_nodes_in_module(path, source, {3}) == [path]
    assert touched_nodes_in_module(path, source, None) == [path]
    assert touched_nodes_in_module(path, "def broken(:\n", {1}) == [path]


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "fixture-repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    _write_files(
        repo,
        {
            "src/demo/__init__.py": "",
            "src/demo/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a - b  # intentional bug on merge-base\n"
            ),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
            ),
        },
    )
    base = _commit(repo, "base with bug")
    return repo, base


def _write_files(repo: Path, files: dict[str, str | None]) -> None:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run([*GIT_COMMIT, message], cwd=repo, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, encoding="utf-8"
    ).strip()


def _worktree_count(repo: Path) -> int:
    out = subprocess.check_output(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        text=True,
        encoding="utf-8",
    )
    return sum(1 for line in out.splitlines() if line.startswith("worktree "))


def test_2290_fixture_repo_detects_red_to_green_and_runs_only_changed_test(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_positive_sum():\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
    )
    head = _commit(repo, "fix add and add regression test")

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[123],
    )
    assert verdict.passed is True
    assert verdict.classification == "red-green"
    assert verdict.targets == ("tests/test_calc.py::test_positive_sum",)
    assert any("test_positive_sum" in item for item in verdict.red_tests)
    assert _worktree_count(repo) == 1


def test_2290_fixture_repo_rejects_green_to_green_test(tmp_path: Path) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_weak_zero_again():\n"
                "    assert add(7, 0) == 7\n"
            ),
        },
    )
    head = _commit(repo, "fix add but add weak test")

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[124],
    )
    assert verdict.passed is False
    assert verdict.classification == "green-green"
    assert "#124" in verdict.summary
    assert _worktree_count(repo) == 1


def test_2290_fixture_repo_rejects_failing_head_and_missing_tests(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
        },
    )
    no_test_head = _commit(repo, "fix without test")
    no_test = verify_red_green(
        repo=repo,
        base=base,
        head=no_test_head,
        python_executable=sys.executable,
        bug_issues=[125],
    )
    assert no_test.passed is False
    assert no_test.classification == "no-tests"

    _write_files(
        repo,
        {
            "tests/test_broken.py": ("def test_always_fails():\n    assert False\n"),
        },
    )
    broken_head = _commit(repo, "add broken test")
    broken = verify_red_green(
        repo=repo,
        base=base,
        head=broken_head,
        python_executable=sys.executable,
        bug_issues=[125],
    )
    assert broken.passed is False
    assert broken.classification == "head-failed"


def test_2290_fixture_repo_accepts_import_error_on_parent_and_helper_overlay(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def mul(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_mul.py": (
                "from demo.calc import mul\n"
                "\n"
                "def test_mul():\n"
                "    assert mul(3, 4) == 12\n"
            ),
        },
    )
    import_head = _commit(repo, "add new symbol tested by new file")
    import_verdict = verify_red_green(
        repo=repo,
        base=base,
        head=import_head,
        python_executable=sys.executable,
        bug_issues=[126],
    )
    assert import_verdict.passed is True
    assert import_verdict.classification == "red-green-collection"

    repo2, base2 = _make_fixture_repo(tmp_path / "overlay")
    _write_files(
        repo2,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/calc_helpers.py": "EXPECTED_SUM = 5\n",
            "tests/test_calc_overlay.py": (
                "from calc_helpers import EXPECTED_SUM\n"
                "from demo.calc import add\n"
                "\n"
                "def test_add_with_helper():\n"
                "    assert add(2, 3) == EXPECTED_SUM\n"
            ),
        },
    )
    overlay_head = _commit(repo2, "add test helper and test")
    overlay_verdict = verify_red_green(
        repo=repo2,
        base=base2,
        head=overlay_head,
        python_executable=sys.executable,
        bug_issues=[127],
    )
    assert overlay_verdict.passed is True
    assert overlay_verdict.classification == "red-green"


def test_2290_fixture_repo_rejects_all_skipped_on_head(tmp_path: Path) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_skipped.py": (
                "import pytest\n"
                "\n"
                "@pytest.mark.skip(reason='wrong platform')\n"
                "def test_only_skipped():\n"
                "    assert True\n"
            ),
        },
    )
    head = _commit(repo, "add skipped-only test")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[128],
    )
    assert verdict.passed is False
    assert verdict.classification == "no-head-passes"


def test_2290_cli_verify_and_classify_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _make_fixture_repo(tmp_path / "cli")
    _write_files(
        repo,
        {
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": (
                "from demo.calc import add\n\n"
                "def test_zero_identity():\n    assert add(5, 0) == 5\n\n"
                "def test_sum():\n    assert add(1, 2) == 3\n"
            ),
        },
    )
    head = _commit(repo, "fix add")
    summary = tmp_path / "summary.md"
    rc = bugfix_main(
        [
            "verify",
            "--repo",
            str(repo),
            "--base",
            base,
            "--head",
            head,
            "--bug-issues",
            "[2290]",
            "--summary",
            str(summary),
        ]
    )
    assert rc == 0
    assert "Red->green verified" in summary.read_text(encoding="utf-8")

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"number": 42, "draft": False}}),
        encoding="utf-8",
    )
    output = tmp_path / "gh-output.txt"
    responses: dict[str, dict[str, Any]] = {
        f"repos/{REPO}/pulls/42": {
            "draft": False,
            "body": "Fixes #99",
            "labels": [],
        },
        f"repos/{REPO}/issues/99": {
            "labels": [{"name": "bug"}],
        },
    }
    monkeypatch.setattr(
        "scripts.ci_bugfix_policy.gh_api_json",
        lambda path, **_kwargs: responses.get(path),
    )
    assert (
        bugfix_main(
            [
                "classify",
                "--event",
                str(event),
                "--repository",
                REPO,
                "--output",
                str(output),
            ]
        )
        == 0
    )
    parsed = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert parsed["required"] == "true"
    assert parsed["status"] == "run"
    assert parsed["bug_issues"] == "[99]"

    # Preflight succeeds and sets run_tests=true when tests changed.
    preflight_out = tmp_path / "preflight-out.txt"
    assert (
        bugfix_main(
            [
                "preflight",
                "--event",
                str(event),
                "--repository",
                REPO,
                "--repo",
                str(repo),
                "--base",
                base,
                "--head",
                head,
                "--output",
                str(preflight_out),
            ]
        )
        == 0
    )
    pf = dict(
        line.split("=", 1)
        for line in preflight_out.read_text(encoding="utf-8").splitlines()
    )
    assert pf["run_tests"] == "true"
    assert pf["bug_issues"] == "[99]"

    # Adding no-regression-test label without reason fails preflight fast.
    responses[f"repos/{REPO}/pulls/42"] = {
        "draft": False,
        "body": "Fixes #99",
        "labels": [{"name": "no-regression-test"}],
    }
    assert (
        bugfix_main(
            [
                "preflight",
                "--event",
                str(event),
                "--repository",
                REPO,
                "--repo",
                str(repo),
                "--base",
                base,
                "--head",
                head,
            ]
        )
        == 1
    )

    # Adding a valid reason line lets a failed-job rerun pass without pytest.
    responses[f"repos/{REPO}/pulls/42"] = {
        "draft": False,
        "body": "Fixes #99\nNo-regression-test: Windows installer script only",
        "labels": [{"name": "no-regression-test"}],
    }
    exempt_out = tmp_path / "exempt-out.txt"
    assert (
        bugfix_main(
            [
                "preflight",
                "--event",
                str(event),
                "--repository",
                REPO,
                "--repo",
                str(repo),
                "--base",
                base,
                "--head",
                head,
                "--output",
                str(exempt_out),
            ]
        )
        == 0
    )
    ex = dict(
        line.split("=", 1)
        for line in exempt_out.read_text(encoding="utf-8").splitlines()
    )
    assert ex["run_tests"] == "false"


def test_2290_pr_ci_wires_bugfix_red_green_with_read_only_permissions() -> None:
    workflow_text = (ROOT / ".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(workflow_text)
    jobs = parsed["jobs"]

    assert jobs["changes"]["permissions"]["issues"] == "read"
    assert jobs["changes"]["permissions"]["pull-requests"] == "read"
    assert all(perm == "read" for perm in jobs["changes"]["permissions"].values())
    assert (
        jobs["changes"]["outputs"]["bugfix_red_green"]
        == "${{ steps.bugfix-check.outputs.required || 'false' }}"
    )

    bugfix_job = jobs["bugfix-red-green"]
    assert all(perm == "read" for perm in bugfix_job["permissions"].values())
    assert {"contents", "issues", "pull-requests"} <= set(bugfix_job["permissions"])

    job_text = workflow_text.split("\n  bugfix-red-green:\n", 1)[1].split(
        "\n  ready-gate:\n", 1
    )[0]
    assert "github.event_name == 'pull_request'" in job_text
    assert "github.event.pull_request.draft != true" in job_text
    assert "needs.changes.outputs.bugfix_red_green == 'true'" in job_text
    assert "persist-credentials: false" in job_text
    assert "uses: ./.github/actions/setup-pixi" in job_text
    assert "scripts.ci_bugfix_red_green preflight" in job_text
    assert "scripts.ci_bugfix_red_green verify" in job_text

    for gate in ("ready-gate", "required"):
        assert "bugfix-red-green" in jobs[gate]["needs"]
    assert '"bugfix-red-green": "${{ needs.bugfix-red-green.result }}"' in workflow_text
