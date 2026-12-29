"""Batch preflight selection and verdicts (#2292)."""

from __future__ import annotations

import shlex
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from scripts import ci_preflight
from scripts.ci_certify import HeadSelection
from scripts.ci_preflight import Outcome, Step

CI_POLICY = True

ROOT = Path(__file__).resolve().parents[1]


def selection(*paths: str, targets: list[str] | str = "all") -> HeadSelection:
    return HeadSelection(
        repository=ROOT,
        paths=list(paths),
        removed_ci_tests=frozenset(),
        affected=targets,
        optional_tests=(),
        cli=True,
        platform_targets=targets,
    )


def pytest_files(step: Step) -> set[str]:
    return set(step.command[step.command.index("pytest") + 1 :])


def test_cli_change_runs_import_guards_tool_schema_and_uncovered_tests() -> None:
    # Paths are joined so the selector does not record them as this test's inputs.
    guard = "/".join(("tests", "test_phase8_core_scc_guard.py"))
    selected = "/".join(("tests", "test_alignment_memory.py"))
    steps = ci_preflight.plan(
        selection(
            "/".join(("src", "wgsextract_cli", "core", "resource_policy.py")),
            targets=[guard, selected],
        ),
        "base",
        "head",
        (),
    )
    by_name = {step.name: step for step in steps}

    assert guard in pytest_files(by_name["policy"])
    # GUI CI does not start for this diff, but its schema test reads the CLI.
    assert "tool-schema" in by_name
    assert "app-test" not in by_name
    # Tests an earlier stage runs are not repeated in the longest one.
    assert f'["{selected}"]' in by_name["selected"].command
    assert steps[-1].stage == "tests"
    assert "red-green" not in by_name


def test_static_checks_run_every_ci_lint_command_in_its_environment() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ubuntu_ci.yml").read_text(encoding="utf-8")
    )
    [script] = [
        step["run"]
        for step in workflow["jobs"]["lint"]["steps"]
        if "typecheck" in step.get("run", "")
    ]

    def essential(command: list[str]) -> list[str]:
        return [word for word in command if word not in {"--locked", "-x"}]

    source = "/".join(("src", "wgsextract_cli", "core", "resource_policy.py"))
    steps = ci_preflight.plan(selection(source, targets=[]), "base", "head", ())
    planned = [essential(step.command) for step in steps if step.stage == "static"]
    hosted = [essential(shlex.split(line)) for line in script.splitlines()]
    assert ["pixi", "run", "-e", "lint", "typecheck-platforms"] in hosted
    assert [command for command in hosted if command not in planned] == []


def test_app_change_runs_the_app_checks_and_browser_suite() -> None:
    app = "/".join(("gui", "next", "src", "App.svelte"))
    steps = ci_preflight.gui_steps(selection(app, targets=[]))
    assert [step.name for step in steps] == [
        "tool-schema",
        "daemon-compile",
        "app-lint",
        "app-test",
        "next-ui",
    ]


def test_daemon_change_runs_the_hosted_daemon_browser_test() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/gui-ci.yml").read_text(encoding="utf-8")
    )
    [hosted] = [
        shlex.split(step["run"])
        for step in workflow["jobs"]["next-browser-daemon"]["steps"]
        if step.get("run", "").startswith("node --test")
    ]
    module = "/".join(("daemon", "go.mod"))
    steps = ci_preflight.gui_steps(selection(module, targets=[]))
    assert [step.command for step in steps if step.stage == "browser"] == [hosted]


@pytest.mark.skipif(not shutil.which("go"), reason="requires Go")
@pytest.mark.parametrize(
    ("body", "status"),
    [("Add(1)", "failed"), ('t.Fatal("preflight ran a Go test")', "passed")],
    ids=["broken-test-package", "test-body-not-run"],
)
def test_daemon_check_compiles_test_packages_without_running_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, status: str
) -> None:
    daemon = tmp_path / "daemon"
    package = daemon / "internal" / "sample"
    package.mkdir(parents=True)
    (daemon / "go.mod").write_text(
        "module example.com/daemon\n\ngo 1.22\n", encoding="utf-8"
    )
    (package / "sample.go").write_text(
        "package sample\nfunc Add(a, b int) int { return a + b }\n", encoding="utf-8"
    )
    source = package / "sample_test.go"
    source.write_text(
        'package sample\nimport "testing"\n'
        f"func TestSample(t *testing.T) {{ {body} }}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    steps = ci_preflight.gui_steps(
        selection(source.relative_to(tmp_path).as_posix(), targets=[])
    )
    daemon_steps = [step for step in steps if step.cwd == "daemon"]
    assert daemon_steps, "the GUI stage must plan a daemon check"
    outcomes = ci_preflight.run_plan(daemon_steps, tmp_path, None)
    assert [outcome.status for outcome in outcomes] == [status]
    if status == "failed":
        assert any(
            "sample_test.go" in line and "not enough arguments" in line
            for line in outcomes[0].detail
        )


def test_closed_bugs_come_from_the_body_labels_and_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nodes: dict[str, dict[str, object]] = {
        "n11": {"labels": {"nodes": [{"name": "Bug"}]}},
        "n12": {"labels": {"nodes": [{"name": "efficiency"}]}},
        "n15": {"isDraft": False},  # A PR, not an issue.
    }
    queries = []

    def answer(*args: str) -> dict[str, object]:
        queries.append(args[-1])
        assert all(f"{alias}: issueOrPullRequest" in args[-1] for alias in nodes)
        return {"data": {"repository": nodes}}

    monkeypatch.setattr(ci_preflight, "gh_json", answer)
    body = tmp_path / "body.md"
    body.write_text(
        "(AI): Closes #11, Closes #12, Closes #15, Part of #13\n", encoding="utf-8"
    )
    assert ci_preflight.closed_bugs(body, [14]) == (11, 14)
    assert len(queries) == 1


def test_a_step_reports_pytest_cases_log_errors_or_the_missing_tool(
    tmp_path: Path,
) -> None:
    def missing() -> None:
        raise ValueError("run npm ci")

    unprepared = ci_preflight.run_step(
        Step("gui", "app", ["never-started"], ready=missing), tmp_path, None
    )
    assert (unprepared.status, unprepared.detail) == ("not run", ("run npm ci",))

    script = "print('setup'); print('::error::head failed'); print('x'); exit(1)"
    failed = ci_preflight.run_step(
        Step("bugfix", "replay", [sys.executable, "-c", script]), tmp_path, None
    )
    assert (failed.status, failed.detail) == ("failed", ("::error::head failed",))

    junit = tmp_path / "policy.xml"
    junit.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_a" name="test_ok"/>'
        '<testcase classname="tests.test_a" name="test_bad"><failure/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert ci_preflight.failure_lines(tmp_path / "replay.log", junit) == (
        "tests.test_a::test_bad",
    )


def test_failure_lines_prioritizes_go_compile_errors_over_package_results(
    tmp_path: Path,
) -> None:
    log = tmp_path / "daemon-compile.log"
    package = "example.com/daemon/internal/sample"
    header = f"# {package} [{package}.test]"
    diagnostic = (
        "internal/sample/sample_test.go:8:5: not enough arguments in call to Add"
    )
    failure = f"FAIL\t{package}\t[build failed]"
    log.write_text(
        "\n".join(
            [
                header,
                diagnostic,
                "\thave (number)",
                "\twant (int, int)",
                failure,
                "ok\texample.com/daemon/internal/server\t0.001s [no tests to run]",
                "ok\texample.com/daemon/internal/viewer\t0.002s [no tests to run]",
                "FAIL",
            ]
        ),
        encoding="utf-8",
    )

    assert ci_preflight.failure_lines(log, tmp_path / "unused.xml") == (
        diagnostic,
        header,
        failure,
    )


@pytest.mark.parametrize(
    ("statuses", "code"),
    [
        (("passed", "passed"), 0),
        (("passed", "not run"), 2),
        (("not run", "failed"), 1),
    ],
)
def test_a_check_that_could_not_run_is_not_a_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    statuses: tuple[str, ...],
    code: int,
) -> None:
    git = {"status": "", "rev-parse": "a" * 40, "merge-base": "b" * 40, "rev-list": "0"}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ci_preflight, "git", lambda *args: git[args[0]])
    monkeypatch.setattr(ci_preflight, "head_selection", lambda *_: selection("a.py"))
    steps = [Step("static", str(index), []) for index in range(len(statuses))]
    monkeypatch.setattr(ci_preflight, "plan", lambda *_: steps)
    monkeypatch.setattr(
        ci_preflight,
        "run_step",
        lambda step, *_: Outcome(step, statuses[int(step.name)], 1),
    )
    assert ci_preflight.main([]) == code


def test_uncommitted_changes_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_preflight, "git", lambda *_: " M scripts/regen.py")
    with pytest.raises(ValueError, match="CI tests commits"):
        ci_preflight.main([])


def test_launch_failure_is_reported_and_plan_continues(tmp_path):
    from scripts.ci_preflight import Step, run_plan

    outcomes = run_plan(
        [
            Step("static", "missing", ["missing-M02-executable"]),
            Step("static", "next", [sys.executable, "-c", "pass"]),
        ],
        tmp_path,
        None,
    )
    assert [o.status for o in outcomes] == ["failed", "passed"]
    assert "missing-M02-executable" in (tmp_path / "missing.log").read_text()
