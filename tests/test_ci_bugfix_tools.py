"""Fixture-repo tests for tool test folders in the bugfix red->green check (#3047)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import ci_bugfix_red_green as bugfix_mod
from scripts.ci_bugfix_red_green import main as bugfix_main
from scripts.ci_bugfix_red_green import verify_red_green
from scripts.ci_bugfix_verdict import RedGreenVerdict, VerdictClass

CI_POLICY = True

# Sandbox paths, not inputs in the checkout used by test selection.
TOOL = "/".join(("gui", "tools", "calc.py"))
TESTS = "/".join(("gui", "tools", "tests"))
BUG = "def add(a, b):\n    return a - b\n"
FIX = "def add(a, b):\n    return a + b\n"
OLD_TEST = """import unittest

from tools.calc import add


class CalcTests(unittest.TestCase):
    def test_known_broken(self) -> None:
        self.assertEqual(add(1, 1), 2)

    def test_zero(self) -> None:
        self.assertEqual(add(5, 0), 5)
"""
ASSERT_SUM = "self.assertEqual(calc.add(2, 3), 5)"


def _new_test(*body: str, imports: str = "", decorator: str = "") -> str:
    lines = "".join(f"        {line}\n" for line in body)
    return (
        f"import unittest\n{imports}\nfrom tools import calc\n\n\n{decorator}"
        f"class BugTests(unittest.TestCase):\n    def test_bug(self):\n{lines}"
    )


def _commit(repo: Path, files: dict[str, str]) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    identity = ["-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid"]
    settings = ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    for command in (["add", "-A"], [*identity, *settings, "commit", "-qm", "change"]):
        subprocess.run(["git", *command], cwd=repo, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    files = {TOOL: BUG, f"{TESTS}/test_calc.py": OLD_TEST}
    return repo, _commit(repo, files)


def test_3047_tool_test_that_reproduces_the_bug_is_red_green(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    head = _commit(
        repo,
        {
            TOOL: FIX,
            # `test_known_broken` also goes from red to green, but it wasn't changed.
            f"{TESTS}/test_calc.py": OLD_TEST.replace("add(5, 0), 5", "add(5, 1), 6"),
            # Neither another tool test that can't load on the parent nor a passing
            # test under tests/ hides the real red.
            "packaging/windows-arm64/added.py": "",
            "packaging/windows-arm64/tests/test_added.py": (
                "import sys\nfrom pathlib import Path\n\n"
                "sys.path.insert(0, str(Path(__file__).parents[1]))\n"
                "import added\n\n\ndef test_added():\n    assert added\n"
            ),
            "tests/test_new.py": "def test_new():\n    assert True\n",
        },
    )

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert (verdict.classification, verdict.passed) == ("red-green", True), verdict
    assert verdict.red_tests == ("gui.tools.tests.test_calc.CalcTests::test_zero",)
    listed = subprocess.check_output(["git", "worktree", "list"], cwd=repo, text=True)
    assert len(listed.splitlines()) == 1


@pytest.mark.parametrize(
    ("files", "classification", "detail"),
    [
        pytest.param(
            {
                # New test data is replayed too, so it can't pass for the fix.
                f"{TESTS}/data/want.txt": "5",
                f"{TESTS}/test_bug.py": _new_test(
                    "want = Path(__file__).parent / 'data/want.txt'",
                    "self.assertTrue(want.is_file())",
                    imports="from pathlib import Path\n",
                ),
            },
            "green-green",
            "all 1 changed test(s) that passed on HEAD also passed on the parent",
            id="does-not-reproduce",
        ),
        pytest.param(
            {
                TOOL: FIX + "\n\nADDED = 5\n",
                f"{TESTS}/test_bug.py": _new_test("self.assertEqual(calc.ADDED, 5)"),
            },
            "parent-error",
            "no assertion failed: AttributeError",
            id="needs-a-new-name",
        ),
        pytest.param(
            {
                TOOL: FIX + "\n\nADDED = 5\n",
                f"{TESTS}/test_bug.py": _new_test(
                    "from tools.calc import ADDED", "self.assertEqual(ADDED, 5)"
                ),
            },
            "red-green-collection",
            "cannot import name 'ADDED'",
            id="needs-a-new-import",
        ),
        pytest.param(
            {
                f"{TESTS}/test_bug.py": _new_test(
                    "if calc.add(2, 3) != 5:",
                    "    raise RuntimeError('AssertionError: crash')",
                )
            },
            "parent-error",
            "no assertion failed: RuntimeError",
            id="crashes-instead-of-failing-an-assertion",
        ),
        pytest.param(
            {
                f"{TESTS}/test_bug.py": _new_test("pass")
                + "\n    @classmethod\n    def setUpClass(cls):\n"
                "        assert calc.add(2, 3) == 5\n"
            },
            "parent-error",
            "setup",
            id="fails-in-setup",
        ),
        pytest.param(
            {
                f"{TESTS}/test_bug.py": _new_test(
                    ASSERT_SUM,
                    imports="import sys\n",
                    decorator="@unittest.skipUnless(sys.platform == 'none', 'other')\n",
                )
            },
            "no-head-passes",
            "skipped",
            id="other-platform",
        ),
        pytest.param(
            {
                # The only subtest that fails on the parent never runs on head.
                f"{TESTS}/test_bug.py": _new_test(
                    "with self.subTest('case'):",
                    "    if calc.add(2, 3) == 5:",
                    "        self.skipTest('head')",
                    "    self.fail('parent')",
                )
            },
            "no-head-passes",
            "skipped",
            id="failing-subtest-skipped-on-head",
        ),
        pytest.param(
            {
                f"{TESTS}/test_bug.py": _new_test(
                    "with self.subTest('fails'):",
                    f"    {ASSERT_SUM}",
                    "if calc.add(2, 3) != 5:",
                    "    pytest.exit('stopped')",
                    imports="import pytest\n",
                )
            },
            "parent-error",
            "pytest stopped early with exit 2",
            id="stops-pytest-after-failing",
        ),
        pytest.param(
            {
                f"{TESTS}/test_bug.py": _new_test(
                    "if calc.add(2, 3) != 5:", "    os._exit(1)", imports="import os\n"
                )
            },
            "parent-error",
            "before running any test",
            id="kills-the-test-process",
        ),
        pytest.param(
            {
                f"{TESTS}/test_calc.py": OLD_TEST.replace(
                    "        self.assertEqual(add(1",
                    "        # Bug.\n\n        self.assertEqual(add(1",
                )
            },
            "no-tests",
            "no tool test was added or edited",
            id="comment-only",
        ),
        pytest.param(
            {f"{TESTS}/test_bug.py": _new_test("self.fail('always')")},
            "head-failed",
            "test_bug",
            id="fails-on-head",
        ),
        pytest.param(
            {
                f"{TESTS}/test_bug.py": _new_test(ASSERT_SUM),
                "tests/test_new.py": "def test_new():\n    assert False\n",
            },
            "head-failed",
            "test_new",
            id="tool-red-does-not-excuse-python-head-failure",
        ),
    ],
)
def test_3047_tool_change_without_a_reproducing_failure_is_rejected(
    tmp_path: Path, files: dict[str, str], classification: str, detail: str
) -> None:
    repo, base = _repo(tmp_path)
    head = _commit(repo, {TOOL: FIX, **files})

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert (verdict.classification, verdict.passed) == (classification, False), verdict
    assert detail in verdict.summary


def test_3047_tool_test_that_hangs_on_the_parent_supplies_no_red(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    hang = _new_test(
        "with self.subTest('fails'):",
        f"    {ASSERT_SUM}",
        "if calc.add(2, 3) != 5:",
        "    time.sleep(600)",
        imports="import time\n",
    )
    head = _commit(repo, {TOOL: FIX, f"{TESTS}/test_bug.py": hang})

    verdict = verify_red_green(
        repo=repo, base=base, head=head, bug_issues=[1], timeout=10
    )

    assert (verdict.classification, verdict.passed) == ("parent-timeout", False)


@pytest.mark.parametrize(
    ("first", "go", "tools_run"),
    [
        ("green-green", None, True),
        ("no-tests", "red-green-collection", True),
        ("green-green", "no-tests", True),
        ("parent-error", None, False),
        ("parent-timeout", None, False),
        ("head-failed", None, False),
        # The earlier verdict was ordinary, but the Go run wasn't.
        ("green-green", "parent-error", False),
        ("green-green", "parent-timeout", False),
        ("green-green", "head-failed", False),
        ("no-tests", "parent-error", False),
    ],
)
def test_3047_tool_fallback_needs_ordinary_unproven_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: VerdictClass,
    go: VerdictClass | None,
    tools_run: bool,
) -> None:
    repo, base = _repo(tmp_path)
    files = {f"{TESTS}/test_bug.py": _new_test(ASSERT_SUM)}
    if go:
        files["daemon/bug_test.go"] = "package daemon\n"
    head = _commit(repo, files)
    targets = () if first == "no-tests" else ("tests/x",)
    verdicts = {
        "_run_python_and_gui_verification": RedGreenVerdict(
            "fail", first, "first", targets=targets
        ),
        "_run_go_verification": RedGreenVerdict("fail", go or "no-tests", "go"),
        "_run_tool_verification": RedGreenVerdict("pass", "red-green", "tools"),
    }
    for name, value in verdicts.items():
        monkeypatch.setattr(bugfix_mod, name, lambda value=value, **_: value)

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert verdict.passed is tools_run
    assert verdict.classification == ("red-green" if tools_run else go or first)


def test_3047_preflight_selects_tool_tests_and_requests_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _repo(tmp_path)
    head = _commit(repo, {f"{TESTS}/test_bug.py": _new_test(ASSERT_SUM)})
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    command = ["preflight", "--repo", str(repo), "--base", base, "--head", head]

    assert bugfix_main([*command, "--bug-issues", "[1]"]) == 0

    assert f"  - {TESTS}/test_bug.py\n" in capsys.readouterr().out
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "python": "true",
        "gui": "false",
        "app": "false",
        "browser": "false",
        "go": "false",
    }
