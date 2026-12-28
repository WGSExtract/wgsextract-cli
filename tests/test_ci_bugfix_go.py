"""Fixture-repo tests for the Go side of the bugfix red->green check (#3047)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from scripts import ci_bugfix_red_green as bugfix_mod
from scripts.ci_bugfix_go import (
    GoCases,
    changed_go_cases,
    is_go_test_entry,
    is_go_test_file,
    prepare_go,
    run_go_tests,
)
from scripts.ci_bugfix_red_green import main as bugfix_main
from scripts.ci_bugfix_red_green import verify_red_green
from scripts.ci_bugfix_verdict import (
    RedGreenVerdict,
    VerdictClass,
    evaluate_red_green,
)
from tests.bugfix_repo_fixtures import commit, copy_fixture_repo, write_files
from tests.vep_pgs_helpers import shared_basetemp_cache

CI_POLICY = True

pytestmark = pytest.mark.skipif(not shutil.which("go"), reason="requires Go")

# Sandbox paths, not inputs in the checkout used by test selection.
CALC = "/".join(("daemon", "internal", "calc"))
OTHER = "/".join(("daemon", "internal", "other"))
SUPPORT = "/".join(("daemon", "internal", "testhome"))
BUG = "package calc\n\nfunc Add(a, b int) int { return a - b }\n"
FIX = "package calc\n\nfunc Add(a, b int) int { return a + b }\n"
OLD_TEST = """package calc

import "testing"

func TestZero(t *testing.T) {
	if Add(5, 0) != 5 {
		t.Fatal("zero")
	}
}

func TestKnownBroken(t *testing.T) {
	if Add(1, 1) != 2 && Broken {
		t.Fatal("one")
	}
}

const Broken = true
"""


def _new_test(body: str, *, name: str = "TestBug", imports: str = "") -> str:
    return (
        f'package calc\n\nimport (\n\t"testing"\n{imports})\n\n'
        f"func {name}(t *testing.T) {{\n{body}\n}}\n"
    )


ASSERT_SUM = '\tif Add(2, 3) != 5 {\n\t\tt.Fatal("sum")\n\t}'


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    write_files(repo, files)
    return commit(repo, "change")


@pytest.fixture(scope="session")
def go_repo_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "bugfix-go-repos")


@pytest.fixture(scope="module", autouse=True)
def _replay_environment(go_repo_cache: Path) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        # The per-test home would otherwise rebuild the Go standard library.
        patch.setenv("GOCACHE", str(go_repo_cache / "go-build"))
        # The synthetic Python tests use only the replay's explicitly loaded plugin.
        patch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        if sys.platform == "darwin" and shutil.which("git") == "/usr/bin/git":
            # Resolve Apple's launcher once, not for each Git read and worktree.
            tools = subprocess.check_output(["git", "--exec-path"], text=True).strip()
            if Path(tools).is_absolute() and (Path(tools) / "git").is_file():
                patch.setenv("PATH", tools, prepend=os.pathsep)
        yield


def _repo(
    cache_dir: Path,
    tmp_path: Path,
    files: Mapping[str, str],
    *,
    head_files: Mapping[str, str | None] | None = None,
) -> tuple[Path, str, str]:
    return copy_fixture_repo(
        cache_dir,
        tmp_path / "repo",
        {
            "daemon/go.mod": "module example.invalid/daemon\n\ngo 1.21\n",
            f"{CALC}/calc.go": BUG,
            f"{CALC}/calc_test.go": OLD_TEST,
            **files,
        },
        head_files=head_files,
    )


@pytest.fixture(scope="module")
def go_only_change(
    go_repo_cache: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, str, str]:
    """Preflight and fallback only read this history; replay tests get private copies."""
    return _repo(
        go_repo_cache,
        tmp_path_factory.mktemp("go-only"),
        {},
        head_files={f"{CALC}/bug_test.go": _new_test(ASSERT_SUM)},
    )


def test_3047_go_test_that_reproduces_the_bug_is_red_green(
    tmp_path: Path, go_repo_cache: Path
) -> None:
    repo, base, _ = _repo(go_repo_cache, tmp_path, {})
    head = _commit(
        repo,
        {
            f"{CALC}/calc.go": FIX,
            f"{CALC}/calc_test.go": OLD_TEST.replace(
                "Add(5, 0) != 5", "Add(5, 1) != 6"
            ),
            f"{CALC}/bug_test.go": _new_test(
                '\tt.Run("same", func(t *testing.T) { _ = Add(1, 0) })\n'
                '\tt.Run("two parts", func(t *testing.T) {\n'
                f"{ASSERT_SUM}\n\t}})"
            ),
            # Neither a package that can't build on the parent nor a Python test
            # that passes there hides the real reds.
            f"{OTHER}/other.go": "package other\n\nconst New = 1\n",
            f"{OTHER}/other_test.go": (
                'package other\n\nimport "testing"\n\n'
                "func TestNew(t *testing.T) { _ = New }\n"
            ),
            "tests/test_new.py": "def test_new():\n    assert True\n",
        },
    )

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert (verdict.classification, verdict.passed) == ("red-green", True), verdict
    assert verdict.red_tests == (
        "internal/calc::TestBug :: two_parts",
        "internal/calc::TestZero",
    )
    listed = subprocess.check_output(["git", "worktree", "list"], cwd=repo, text=True)
    assert len(listed.splitlines()) == 1


@pytest.mark.parametrize(
    ("files", "classification", "detail"),
    [
        pytest.param(
            {
                f"{CALC}/bug_test.go": _new_test("\t_ = Add(2, 3)"),
                # New test data and test-only packages are replayed too, so a
                # difference in them can't pass for the fix.
                f"{CALC}/testdata/want.txt": "ok",
                f"{CALC}/data_test.go": _new_test(
                    '\tif _, err := os.ReadFile("testdata/want.txt"); err != nil {\n'
                    "\t\tt.Fatal(err)\n\t}",
                    name="TestData",
                    imports='\t"os"\n',
                ),
                f"{SUPPORT}/home.go": "package testhome\n\nconst Ready = true\n",
                f"{CALC}/support_test.go": _new_test(
                    '\tif !testhome.Ready {\n\t\tt.Fatal("harness")\n\t}',
                    name="TestSupport",
                    imports='\t"example.invalid/daemon/internal/testhome"\n',
                ),
            },
            "green-green",
            "all 3 changed test(s) that passed on HEAD also passed on the parent",
            id="does-not-reproduce",
        ),
        pytest.param(
            {
                f"{CALC}/calc.go": FIX + "\nconst Added = 1\n",
                f"{CALC}/bug_test.go": _new_test(f"\t_ = Added\n{ASSERT_SUM}"),
            },
            "red-green-collection",
            "undefined: Added",
            id="needs-a-new-name",
        ),
        pytest.param(
            {
                # The only subtest that fails on the parent never runs on head.
                f"{CALC}/bug_test.go": _new_test(
                    '\tt.Run("case", func(t *testing.T) {\n'
                    '\t\tif Add(2, 3) == 5 {\n\t\t\tt.Skip("head")\n\t\t}\n'
                    '\t\tt.Fatal("parent")\n\t})'
                )
            },
            "green-green-skipped",
            "skipped",
            id="failing-subtest-skipped-on-head",
        ),
        pytest.param(
            {
                # Already failed on the parent; only its name and layout changed.
                f"{CALC}/calc_test.go": OLD_TEST.replace(
                    "func TestKnownBroken(t *testing.T) {\n",
                    "// Renamed.\nfunc TestRenamed(t *testing.T) {\n\n\t// Comment.\n",
                )
            },
            "no-tests",
            "no Go test function was added or edited",
            id="renamed-and-reformatted",
        ),
        pytest.param(
            {f"{CALC}/bug_test.go": "//go:build never\n\n" + _new_test(ASSERT_SUM)},
            "no-tests",
            "don't build on this runner",
            id="other-platform",
        ),
        pytest.param(
            {f"{CALC}/bug_test.go": _new_test('\tt.Fatal("always")')},
            "head-failed",
            "TestBug",
            id="fails-on-head",
        ),
        pytest.param(
            {
                f"{CALC}/bug_test.go": _new_test(ASSERT_SUM),
                "tests/test_new.py": "def test_new():\n    assert False\n",
            },
            "head-failed",
            "test_new",
            id="go-red-does-not-excuse-python-head-failure",
        ),
    ],
)
def test_3047_go_change_without_a_reproducing_failure_is_rejected(
    tmp_path: Path,
    go_repo_cache: Path,
    files: dict[str, str | None],
    classification: str,
    detail: str,
) -> None:
    repo, base, _ = _repo(
        go_repo_cache,
        tmp_path,
        {f"{SUPPORT}/home.go": "package testhome\n\nconst Ready = false\n"},
    )
    head = _commit(repo, {f"{CALC}/calc.go": FIX, **files})

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert (verdict.classification, verdict.passed) == (classification, False), verdict
    assert detail in verdict.summary


def test_3047_go_test_without_its_own_failure_supplies_no_red(tmp_path: Path) -> None:
    bodies = {
        "panic": ('\tgo func() { panic("background") }()\n\tselect {}', ""),
        "exit": ("\tos.Exit(1)", '\t"os"\n'),
        "own_panic": ('\tpanic("own")', ""),
        # Go reports the subtest and its parent as failed before the panic.
        "subtest_panic": (
            '\tt.Run("case", func(t *testing.T) { panic("nested") })',
            "",
        ),
        # Parallel tests can print between a failure and its panic, so nothing
        # that failed in a crashed binary counts.
        "failure_then_panic": (
            '\tt.Run("first", func(t *testing.T) { t.Error("real") })\n'
            '\tt.Run("second", func(t *testing.T) { panic("later") })',
            "",
        ),
        "skip": ('\tt.Skip("here")', ""),
        "hang": ("\ttime.Sleep(time.Hour)", '\t"time"\n'),
    }
    # Build one package, but launch each case alone so a crash can't hide another.
    package = tmp_path / "daemon" / "crashes"
    package.mkdir(parents=True)
    (tmp_path / "daemon/go.mod").write_text("module example.invalid/daemon\n")
    for name, (body, imports) in bodies.items():
        (package / f"{name}_test.go").write_text(
            _new_test(body, name=f"Test_{name}", imports=imports)
        )
    prepare_go(tmp_path, GoCases({"crashes": tuple(f"Test_{name}" for name in bodies)}))

    runs = {
        name: run_go_tests(
            tmp_path,
            "parent",
            GoCases({"crashes": (f"Test_{name}",)}),
            # Go's alarm starts inside the binary; the replay grants separate
            # startup grace. The panic below proves that Go reported the timeout.
            timeout=0.2 if name == "hang" else 60,
        )[0]
        for name in bodies
    }

    assert not any(run.failed or run.passed for run in runs.values())
    assert runs["hang"].timed_out
    assert "panic: test timed out after " in runs["hang"].stdout
    assert runs["skip"].skipped == {("crashes", "Test_skip")}
    for name in runs.keys() - {"skip", "hang"}:
        case = ("crashes", f"Test_{name}")
        subtests = ("case", "first", "second")
        verdict = evaluate_red_green(
            replace(
                runs[name],
                passed=frozenset(
                    {
                        case,
                        *((*case, "", subtest) for subtest in subtests),
                    }
                ),
                collection_errors=(),
                exit_code=0,
            ),
            runs[name],
            targets=["crashes"],
            parent_sha="0" * 40,
        )
        assert (verdict.classification, verdict.passed) == ("parent-error", False)
    assert "panic: background" in runs["panic"].collection_errors[0][2]
    assert "panic: nested" in runs["subtest_panic"].collection_errors[0][2]


def test_3047_go_red_never_excuses_a_crashed_python_parent_run(
    tmp_path: Path, go_repo_cache: Path
) -> None:
    demo = "src/demo.py"
    repo, base, _ = _repo(go_repo_cache, tmp_path, {demo: "CRASH = True\n"})
    head = _commit(
        repo,
        {
            demo: "CRASH = False\n",
            f"{CALC}/calc.go": FIX,
            f"{CALC}/bug_test.go": _new_test(ASSERT_SUM),
            "tests/test_new.py": (
                "import os\n\nimport demo\n\n\n"
                "def test_new():\n    if demo.CRASH:\n        os._exit(3)\n"
            ),
        },
    )

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert (verdict.classification, verdict.passed) == ("parent-error", False), verdict


@pytest.mark.parametrize(
    ("classification", "go_runs"),
    [
        ("no-tests", True),
        ("green-green", True),
        ("green-green-skipped", True),
        ("no-head-passes", True),
        ("parent-skipped", True),
        ("red-green-collection", True),
        ("parent-timeout", False),
        ("parent-error", False),
        ("head-failed", False),
    ],
)
def test_3047_go_fallback_needs_an_ordinary_unproven_result(
    go_only_change: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    classification: VerdictClass,
    go_runs: bool,
) -> None:
    repo, base, head = go_only_change
    unproven = RedGreenVerdict("fail", classification, "first", targets=("tests/x",))
    proven = RedGreenVerdict("pass", "red-green", "go")
    monkeypatch.setattr(
        bugfix_mod, "_run_python_and_gui_verification", lambda **_: unproven
    )
    monkeypatch.setattr(bugfix_mod, "_run_go_verification", lambda **_: proven)

    verdict = verify_red_green(repo=repo, base=base, head=head, bug_issues=[1])

    assert verdict.passed is go_runs
    assert verdict.classification == ("red-green" if go_runs else classification)


def test_3047_go_cases_follow_changed_shared_declarations(tmp_path: Path) -> None:
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon/go.mod").write_text("module example.invalid/daemon\n")
    moved = "func TestZero" + OLD_TEST.split("func TestZero")[1].split("\n}\n")[0]
    remaining = OLD_TEST.replace(moved + "\n}\n", "")
    target = f'package calc\n\nimport "testing"\n\n{moved}\n}}\n'
    # Independent packages share the real selector invocation without sharing
    # declarations. The moved test stays within its own package.
    packages = "/".join(("daemon", "internal"))
    cases = changed_go_cases(
        tmp_path,
        [
            {
                "file": f"{packages}/constant/calc_test.go",
                "before": OLD_TEST,
                "after": OLD_TEST.replace("Broken = true", "Broken = false"),
            },
            {
                "file": f"{packages}/hook/calc_test.go",
                "before": OLD_TEST,
                "after": OLD_TEST + "\nfunc init() { panic(1) }\n",
            },
            {
                "file": f"{packages}/helper/calc_test.go",
                "before": OLD_TEST,
                "after": OLD_TEST
                + "\nfunc helper() {}\n"
                + "\nfunc TestAdded(t *testing.T) {}\n",
            },
            {
                "file": f"{packages}/moved/calc_test.go",
                "before": OLD_TEST,
                "after": remaining,
            },
            {"file": f"{packages}/moved/moved_test.go", "before": "", "after": target},
        ],
    )
    assert {package: set(tests) for package, tests in cases.packages.items()} == {
        "internal/constant": {"TestZero", "TestKnownBroken"},
        "internal/hook": {"TestZero", "TestKnownBroken"},
        "internal/helper": {"TestAdded"},
    }


def test_3047_preflight_selects_go_tests_and_requests_go(
    tmp_path: Path,
    go_only_change: tuple[Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base, head = go_only_change
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    command = ["preflight", "--repo", str(repo), "--base", base, "--head", head]

    assert bugfix_main([*command, "--bug-issues", "[1]"]) == 0

    assert f"  - {CALC}/bug_test.go\n" in capsys.readouterr().out
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "python": "false",
        "gui": "false",
        "app": "false",
        "browser": "false",
        "go": "true",
    }


@pytest.mark.parametrize(
    ("path", "test_file", "replayed"),
    [
        (f"{CALC}/calc_test.go", True, True),
        (f"{CALC}/testdata/case/x_test.go", False, True),
        (f"{CALC}/testdata/want.json", False, True),
        (f"{SUPPORT}/home.go", False, True),
        (f"{CALC}/calc.go", False, False),
        (f"{CALC}/_calc_test.go", False, False),
        ("daemon/../x_test.go", False, False),
        ("elsewhere/testdata/x_test.go", False, False),
    ],
)
def test_3047_only_go_test_code_and_data_is_replayed(
    path: str, test_file: bool, replayed: bool
) -> None:
    assert (is_go_test_file(path), is_go_test_entry(path)) == (test_file, replayed)


def test_testmain_with_testing_t_is_selected(tmp_path):
    import json

    source = _new_test(ASSERT_SUM, name="TestMain")
    result = subprocess.run(
        [
            "go",
            "run",
            str(Path(bugfix_mod.__file__).with_name("ci_bugfix_go_cases.go")),
        ],
        input=json.dumps(
            [{"file": "daemon/main_test.go", "before": "", "after": source}]
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout)["daemon/main_test.go"]["tests"] == ["TestMain"]
