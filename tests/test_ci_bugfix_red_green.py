"""Unit and fixture-repo tests for the bugfix red->green PR check (#2290)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci_bugfix_red_green import (
    main as bugfix_main,
)
from scripts.ci_bugfix_red_green import (
    run_pytest,
    targets_widened,
    touched_nodes_in_module,
    verify_red_green,
)
from scripts.ci_test_dependencies import ROOT

CI_POLICY = True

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


def test_2290_touched_nodes_in_module_selects_module_for_module_level_changes() -> None:
    source = (
        '"""Sample tests."""\n'
        "import pytest\n"
        "\n"
        "CASES = [1, 2]\n"
        "\n"
        "@pytest.fixture\n"
        "def value():\n"
        '    """Fixture value."""\n'
        "    # comment\n"
        "    return 1\n"
        "\n"
        "def test_first():\n"
        "    assert True\n"
        "\n"
        "@pytest.mark.parametrize('x', CASES)\n"
        "def test_cases(x):\n"
        "    assert x > 0\n"
    )
    path = "tests/test_sample.py"
    # Parameter list or fixture changed beside an unrelated test edit.
    assert touched_nodes_in_module(path, source, {4, 13}) == [path]
    assert touched_nodes_in_module(path, source, {10, 13}) == [path]
    # Imports, docstrings, comments and blank lines don't widen the selection.
    first = [f"{path}::test_first"]
    assert touched_nodes_in_module(path, source, {1, 2, 13}) == first
    assert touched_nodes_in_module(path, source, {8, 9, 11, 12, 13}) == first


def test_2290_targets_widened_ignores_added_modules_and_named_tests() -> None:
    entries = [("A", "tests/test_new.py"), ("M", "tests/test_old.py")]
    assert not targets_widened(entries, ["tests/test_new.py", "tests/test_old.py::t"])
    assert targets_widened(entries, ["tests/test_new.py", "tests/test_old.py"])
    assert targets_widened([("M", "tests/helpers.py")], ["tests/test_user.py"])


@pytest.mark.skipif(sys.platform == "win32", reason="requires directory symlinks")
def test_2290_run_pytest_keeps_junit_ids_under_symlinked_root(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    alias = tmp_path / "alias"
    _write_files(tree, {"tests/test_sample.py": "def test_sample():\n    pass\n"})
    alias.symlink_to(tree, target_is_directory=True)

    result = run_pytest(
        alias,
        ["tests/test_sample.py"],
        junit_path=tmp_path / "result.xml",
        basetemp=tmp_path / "pytest-tmp",
        python_executable=sys.executable,
    )

    assert result.passed == {("tests.test_sample", "test_sample")}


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


def test_2290_fixture_repo_neutral_without_tests_and_fails_broken_head(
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
    assert (no_test.outcome, no_test.classification) == ("neutral", "no-tests")
    assert no_test.passed is True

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


def test_2290_fixture_repo_test_only_diff_is_neutral_without_running(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(9, 0) == 9\n"
            ),
            "docs/flake.md": "Pinned the flaky input.\n",
        },
    )
    head = _commit(repo, "fix a flaky test")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[129],
    )
    assert (verdict.outcome, verdict.classification) == (
        "neutral",
        "no-product-change",
    )
    assert verdict.targets == ()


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
    assert import_verdict.outcome == "pass"
    assert import_verdict.classification == "red-green-collection"
    assert "weak" in import_verdict.summary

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


def test_2290_fixture_repo_unions_helper_consumers_with_changed_tests(
    tmp_path: Path,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/calc_cases.py": "CASES = [(5, 0, 5)]\n",
            "tests/test_calc_cases.py": (
                "from calc_cases import CASES\n"
                "from demo.calc import add\n"
                "\n"
                "def test_cases():\n"
                "    for a, b, total in CASES:\n"
                "        assert add(a, b) == total\n"
            ),
        },
    )
    base = _commit(repo, "shared cases miss the bug")
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/calc_cases.py": "CASES = [(5, 0, 5), (2, 3, 5)]\n",
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "    assert add(7, 0) == 7\n"
            ),
        },
    )
    head = _commit(repo, "fix add, strengthen shared cases, touch another test")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[132],
    )
    assert verdict.targets == (
        "tests/test_calc.py::test_zero_identity",
        "tests/test_calc_cases.py",
    )
    assert verdict.classification == "red-green"
    assert any("test_cases" in item for item in verdict.red_tests)


def test_2290_fixture_repo_prefers_assertion_red_over_collection_error(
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
            "tests/test_a_mul.py": (
                "from demo.calc import mul\n"
                "\n"
                "def test_mul():\n"
                "    assert mul(3, 4) == 12\n"
            ),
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
    head = _commit(repo, "fix add, add mul and tests")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[130],
    )
    assert verdict.classification == "red-green"
    assert any("test_positive_sum" in item for item in verdict.red_tests)


def test_2290_fixture_repo_parent_conftest_crash_is_parent_error(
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
            "tests/conftest.py": (
                "import pytest\n"
                "\n"
                "from demo.calc import mul\n"
                "\n"
                "@pytest.fixture\n"
                "def product():\n"
                "    return mul\n"
            ),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_product(product):\n"
                "    assert product(3, 4) == 12\n"
            ),
        },
    )
    head = _commit(repo, "conftest imports a name the fix adds")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[131],
    )
    assert (verdict.outcome, verdict.classification) == ("neutral", "parent-error")
    assert "also passed" not in verdict.summary
    assert "ImportError" in verdict.summary or "mul" in verdict.summary


def test_2290_fixture_repo_skipped_tests_on_runner_are_neutral(
    tmp_path: Path,
) -> None:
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
    assert (verdict.outcome, verdict.classification) == ("neutral", "no-head-passes")

    _write_files(
        repo,
        {
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_zero_again():\n"
                "    assert add(7, 0) == 7\n"
            ),
        },
    )
    partly = verify_red_green(
        repo=repo,
        base=base,
        head=_commit(repo, "add a test that runs here"),
        python_executable=sys.executable,
        bug_issues=[128],
    )
    assert (partly.outcome, partly.classification) == (
        "neutral",
        "green-green-skipped",
    )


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


def test_2290_pr_ci_wires_advisory_bugfix_red_green_read_only() -> None:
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
    assert bugfix_job["timeout-minutes"] == 15

    # Base policy code decides when the base has it, so a PR can't loosen it.
    steps = {step.get("id"): step for step in bugfix_job["steps"]}
    assert "git archive HEAD^1 scripts" in steps["policy-root"]["run"]
    classify_run = next(
        step["run"]
        for step in jobs["changes"]["steps"]
        if step.get("id") == "bugfix-check"
    )
    assert "git archive HEAD^1 scripts" in classify_run
    for step_id, command in (("policy", "preflight"), ("verify", "verify")):
        assert (
            f'"$POLICY_ROOT/scripts/ci_bugfix_red_green.py" {command}'
            in (steps[step_id]["run"])
        )

    # Advisory period: failures are reported, not gating.
    assert steps["policy"]["continue-on-error"] is True
    assert steps["verify"]["continue-on-error"] is True
    for gate in ("ready-gate", "required"):
        assert "bugfix-red-green" not in jobs[gate]["needs"]
    assert "needs.bugfix-red-green" not in workflow_text
