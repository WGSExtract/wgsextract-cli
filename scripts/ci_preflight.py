"""Run one branch's likely hosted failures locally before it goes ready.

Every hosted failure after `ready` reruns the whole routed matrix (#2292). This
runs the routed static checks, CI-policy tests, repository guards, app checks,
bug-fix replay and selected tests for the current commit against its base,
using only the dev and lint environments. It needs no pushed branch and publishes nothing:
`just certify` and hosted CI stay the only evidence for a head.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_bugfix_policy import (  # noqa: E402
    find_bug_issues,
    gh_json,
    parse_closing_issues,
)
from scripts.ci_certify import (  # noqa: E402
    HeadSelection,
    generic_steps,
    git,
    head_selection,
    layer_command_env,
    pytest_basetemp,
    pytest_worker_options,
)
from scripts.ci_certify_inputs import (  # noqa: E402
    digest,
    run_host_probe,
    validate_environments,
    validate_npm_dependencies,
)
from scripts.ci_changes import gui_ci_routes  # noqa: E402
from scripts.ci_github import read_many  # noqa: E402
from scripts.ci_preflight_attempt import (  # noqa: E402
    attempt_directory,
    recover,
    report_receipt,
    run_attempt,
)
from scripts.ci_select_tests import ready_test_selection  # noqa: E402
from scripts.ci_test_dependencies import repository_guard_targets  # noqa: E402
from scripts.ci_workflow_paths import pull_request_triggers  # noqa: E402

REPOSITORY = "WGSExtract/wgsextract-cli"
STAGES = {
    "static": "routing, lint, types, wording, contracts and the site build",
    "policy": "routed CI-policy and documentation tests, and repository guards",
    "gui": "daemon test compilation, read-set fixtures, app tool schema, lint and unit tests",
    "browser": "the New UI browser suite, or only its live-daemon test",
    "bugfix": "red-green replay for the bugs this branch closes",
    "tests": "the other tests CI selects for this diff",
}
DEV = ["pixi", "run", "--no-install", "-e", "dev"]
# CI lints without the test tools, so pytest's types are missing there. Pixi may
# install this small environment: with --no-install it would silently use the
# system's Python instead.
LINT = ["pixi", "run", "--locked", "-e", "lint"]
LINT_STEPS = {
    "ruff",
    "actionlint",
    "actions",
    "site-sources",
    "python-lint",
    "python-format",
    "gui-python-compile",
    "gui-python-lint",
}
STATIC_JOBS = 3
BROWSER_JOBS = 4
SHOWN_FAILURES = 20


@dataclass(frozen=True)
class Step:
    stage: str
    name: str
    command: list[str]
    cwd: str = "."
    # Raises with the remedy when this host cannot run the step.
    ready: Callable[[], None] | None = None
    # The app is developed and tested with the host's Node, not a Pixi one.
    host_node: bool = False
    env: dict[str, str] | None = None


@dataclass(frozen=True)
class Outcome:
    step: Step
    status: str
    seconds: float
    detail: tuple[str, ...] = ()
    log: Path | None = None


def router_steps(base: str, sha: str) -> list[Step]:
    """The routing job's own gates, plus its test-smell check."""
    commands = {
        "routing": ["scripts/ci_changes.py", "--ready", "--base", base, "--head", sha],
        "env-settings": ["scripts/check_env_settings.py"],
        "machine-paths": ["scripts/check_machine_paths.py"],
        "terminology": [
            "scripts/check_terminology.py",
            "--check-shrink-from",
            f"git:{base}",
        ],
        "output-contracts": ["scripts/output_contracts.py", "check", "--base", base],
        "release-notes": ["scripts/release_notes.py", "check", "--base", base],
        "test-smells": ["scripts/test_smells.py", "--base", base, "--check"],
    }
    return [
        Step("static", name, [*DEV, "python", *command])
        for name, command in commands.items()
    ] + [Step("static", "zizmor", [*LINT, "zizmor"])]


def in_ci_environment(name: str, command: list[str]) -> list[str]:
    """Run a certifier step in the environment that its CI job uses."""
    if name == "typecheck":
        return [*LINT, "typecheck-platforms"]
    arguments = command[command.index("--no-install") + 1 :]
    if arguments[:2] == ["-e", "dev"]:
        arguments = arguments[2:]
    return [*LINT, "-x", *arguments] if name in LINT_STEPS else [*DEV, *arguments]


def _tools_check(command: list[str]) -> Callable[[], None]:
    def ready() -> None:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode:
            lines = result.stderr.strip().splitlines() or ["the check gave no reason"]
            raise ValueError(lines[-1])

    return ready


def certified_steps(head: HeadSelection) -> list[Step]:
    """The certifier's generic checks, with one pytest run for all policy tests."""
    steps: list[Step] = []
    policy = set(repository_guard_targets(head.paths, repository=head.repository))
    ready: Callable[[], None] | None = None
    for name, certified in generic_steps(head):
        command = in_ci_environment(name, certified)
        if name.endswith("-tools"):
            ready = _tools_check(command)
            continue
        if name in {"policy", "docs"}:
            policy.update(command[command.index("pytest") + 1 :])
        else:
            stage = "policy" if "pytest" in command else "static"
            steps.append(Step(stage, name, command, ready=ready))
        ready = None
    if policy:
        steps.append(Step("policy", "policy", [*DEV, "pytest", *sorted(policy)]))
    return steps


def host_path() -> str:
    """PATH without the Pixi environment this script runs in."""
    folders = os.environ.get("PATH", "").split(os.pathsep)
    return os.pathsep.join(
        folder for folder in folders if ".pixi/envs/" not in Path(folder).as_posix()
    )


def _node_ready() -> None:
    node = shutil.which("node", path=host_path())
    version = (
        subprocess.check_output([node, "--version"], text=True).strip() if node else ""
    )
    if not version or int(version.removeprefix("v").split(".")[0]) < 22:
        raise ValueError("The app checks need Node 22 or later")
    validate_npm_dependencies(Path("gui/next"), "vite/dist/node/index.js")


def _app_ready() -> None:
    _node_ready()
    if shutil.which("uv") is None:
        raise ValueError("The app lint needs uv")
    validate_npm_dependencies(Path("gui/app"), "typescript/package.json")


def _browser_ready() -> None:
    _node_ready()
    script = (
        "process.exit(require('fs').existsSync("
        "require('playwright').chromium.executablePath()) ? 0 : 1)"
    )
    node = shutil.which("node", path=host_path()) or "node"
    if subprocess.run([node, "-e", script], cwd="gui/next").returncode:
        raise ValueError(
            "Missing Chromium; run npx playwright install chromium in gui/next"
        )


def gui_steps(head: HeadSelection) -> list[Step]:
    routed = pull_request_triggers(
        head.repository / ".github/workflows/gui-ci.yml", head.paths
    )
    steps = []
    # A CLI-only diff does not start GUI CI, so an option without app wording
    # would otherwise fail this test only in the nightly run.
    if routed or any(
        path.startswith("src/wgsextract_cli/") and path.endswith(".py")
        for path in head.paths
    ):
        npm = ["npm", "run", "test:tools", "--", sys.executable]
        steps.append(Step("gui", "tool-schema", npm, "gui/next", _node_ready, True))
    if not routed:
        return steps
    # Match the hosted daemon test's build flags and package scope, but select no tests.
    steps.append(
        Step(
            "gui",
            "daemon-compile",
            ["go", "test", "-trimpath", "-run", "^$", "./..."],
            "daemon",
            env={"CGO_ENABLED": "0"},
        )
    )
    routes = gui_ci_routes(head.paths)
    if routes["read_set_only"]:
        steps.append(
            Step(
                "gui",
                "read-set-go",
                ["go", "test", "-trimpath", "-count=1", "./internal/library"],
                "daemon",
                env={"CGO_ENABLED": "0"},
            )
        )
    # The app tests already execute both Next read-set fixture consumers.
    # Keep the existing compilation, schema, lint and unit checks as well.
    # The app's lint tools are in its uv environment; its tests parse the bundled
    # commands with the CLI, so they need this environment's Python.
    for action, python in (
        ("lint", ["uv", "run", "--locked", "python"]),
        ("test", [sys.executable]),
    ):
        command = [*python, "tools/tasks.py", action]
        steps.append(Step("gui", f"app-{action}", command, "gui", _app_ready, True))
    # The two browser jobs in gui-ci.yml; at most one is routed.
    for route, name, jobs, tests in (
        ("next_browser", "next-ui", BROWSER_JOBS, "tests/*.browser.mjs"),
        (
            "next_browser_daemon_only",
            "next-ui-daemon",
            1,
            "tests/web-path-picker.browser.mjs",
        ),
    ):
        if routes[route]:
            node = ["node", "--test", "--test-timeout=120000"]
            node += [f"--test-concurrency={jobs}", tests]
            steps.append(Step("browser", name, node, "gui/next", _browser_ready, True))
    return steps


def plan(head: HeadSelection, base: str, sha: str, bugs: tuple[int, ...]) -> list[Step]:
    steps = [*router_steps(base, sha), *certified_steps(head), *gui_steps(head)]
    if bugs:
        verify = ["scripts/ci_bugfix_red_green.py", "verify", "--base", base]
        verify += ["--head", sha, "--bug-issues", json.dumps(bugs)]
        steps.append(Step("bugfix", "red-green", [*DEV, "python", *verify]))
    covered = {
        target.split("::")[0]
        for step in steps
        if "pytest" in step.command
        for target in step.command[step.command.index("pytest") + 1 :]
    }
    selected = ready_test_selection(
        head.paths,
        head.platform_targets,
        repository=head.repository,
        removed_ci_tests=head.removed_ci_tests,
    )
    if rest := sorted(set(selected) - covered):
        run = ["scripts/ci_run_tests.py", "--selection", json.dumps(rest), "--"]
        steps.append(Step("tests", "selected", [*DEV, "python", *run]))
    order = list(STAGES)
    return sorted(steps, key=lambda step: order.index(step.stage))


def failure_lines(log: Path, junit: Path) -> tuple[str, ...]:
    """Name failed pytest cases, else the log's error lines, else its tail."""
    if junit.is_file():
        try:
            cases = [
                f"{case.get('classname')}::{case.get('name')}"
                for case in ET.parse(junit).iter("testcase")
                if case.find("failure") is not None or case.find("error") is not None
            ]
        except ET.ParseError:
            cases = []
        if cases:
            return tuple(cases)
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    go_errors = [line for line in lines if re.match(r"^\S+\.go:\d+(?::\d+)?:", line)]
    go_failures = [
        line for line in lines if re.match(r"^FAIL\s+\S+\s+\[build failed\]$", line)
    ]
    go_headers = (
        [line for line in lines if re.match(r"^# \S+(?: \[\S+\.test\])?$", line)]
        if go_errors or go_failures
        else []
    )
    marked = [
        line.strip()
        for line in lines
        if line.startswith(("::error::", "✖ ")) and line.strip() != "✖ failing tests:"
    ]
    named = dict.fromkeys([*go_errors, *go_headers, *go_failures, *marked])
    return tuple(named or [line for line in lines if line.strip()][-5:])


def step_executable(step: Step, env: dict[str, str]) -> str | None:
    """Resolve host Node tools while retaining the launching environment's uv."""
    path = (
        host_path() if step.host_node and step.command[0] != "uv" else env.get("PATH")
    )
    return shutil.which(step.command[0], path=path)


def run_step(step: Step, directory: Path, workers: int | None) -> Outcome:
    if step.ready is not None:
        try:
            step.ready()
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            return Outcome(step, "not run", 0, (str(error),))
    log = directory / f"{step.name}.log"
    junit = directory / f"{step.name}.xml"
    junit.unlink(missing_ok=True)
    command = step.command
    env = layer_command_env("generic", command, clean_pytest_env=True)
    if step.env is not None:
        env.update(step.env)
    if "pytest" in command or step.stage == "tests":
        basetemp = pytest_basetemp(directory, directory.name, step.name, 0)
        command = [
            *command,
            *pytest_worker_options(command, workers, env),
            "--dist",
            "loadgroup",
            f"--junitxml={junit}",
            f"--basetemp={basetemp}",
        ]
    # Resolved here for npm.cmd on Windows, and before PATH loses Pixi's uv.
    command = [step_executable(step, env) or command[0], *command[1:]]
    if step.host_node:
        env["PATH"] = host_path()
    started = time.monotonic()
    with log.open("w", encoding="utf-8") as stream:
        stream.write(f"$ {json.dumps(command)} (cwd={step.cwd})\n")
        stream.flush()
        try:
            returncode = subprocess.run(
                command,
                cwd=step.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
            ).returncode
        except OSError as error:
            stream.write(f"Launch failed: {error}\n")
            returncode = 1
    seconds = time.monotonic() - started
    if not returncode:
        return Outcome(step, "passed", seconds, log=log)
    return Outcome(step, "failed", seconds, failure_lines(log, junit), log)


def report(outcome: Outcome) -> str:
    step = outcome.step
    line = f"{outcome.status:8} {step.stage}/{step.name} {outcome.seconds:.0f}s"
    if outcome.status == "passed":
        return line
    shown = outcome.detail[:SHOWN_FAILURES]
    lines = [line, *(f"    {text[:300]}" for text in shown)]
    if hidden := len(outcome.detail) - len(shown):
        lines.append(f"    ... and {hidden} more")
    if outcome.log is not None:
        lines.append(f"    log: {outcome.log}")
    return "\n".join(lines)


def run_plan(steps: list[Step], directory: Path, workers: int | None) -> list[Outcome]:
    """Run every step even after a failure, so one push can fix all of them.

    Only the static checks overlap: app checks beside pytest took the memory it
    sizes its workers to, which made the whole run slower.
    """

    def run(step: Step) -> Outcome:
        outcome = run_step(step, directory, workers)
        print(report(outcome), flush=True)
        return outcome

    with ThreadPoolExecutor(STATIC_JOBS) as pool:
        static = list(pool.map(run, (s for s in steps if s.stage == "static")))
    return static + [run(step) for step in steps if step.stage != "static"]


def closed_bugs(body: Path | None, issues: list[int]) -> tuple[int, ...]:
    """Bugs named directly, or by the PR body's closing references."""
    found = set(issues)
    if body is not None:
        closing = parse_closing_issues(body.read_text(encoding="utf-8"), REPOSITORY)
        fetched = read_many(
            lambda query: gh_json("api", "graphql", "-f", f"query={query}"),
            REPOSITORY,
            "issueOrPullRequest",
            closing,
            "... on Issue { labels(first: 100) { nodes { name } } }"
            " ... on PullRequest { isDraft }",
        )
        # The shape find_bug_issues reads from the REST issue endpoint.
        rest = {
            number: {"labels": item["labels"]["nodes"]}
            if "labels" in item
            else {"pull_request": {}}
            for number, item in fetched.items()
        }
        found.update(find_bug_issues(closing, rest.__getitem__))
    return tuple(sorted(found))


def prepared_steps(steps: list[Step]) -> list[Step]:
    """Keep the usual plan, but do not install into a warm runner."""
    prepared = []
    for step in steps:
        command = list(step.command)
        if command[:2] == ["pixi", "run"] and "--no-install" not in command:
            command.insert(2, "--no-install")
        if command[:2] == ["uv", "run"]:
            command.insert(2, "--no-sync")
        prepared.append(replace(step, command=command))
    return prepared


def check_ready(steps: list[Step]) -> list[str]:
    """Probe prepared inputs without running checks or installing dependencies."""
    gaps = []
    environments = sorted(
        {
            step.command[step.command.index("-e") + 1]
            for step in steps
            if step.command[:2] == ["pixi", "run"] and "-e" in step.command
        }
    )
    for environment in environments:
        try:
            validate_environments([environment])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            gaps.append(str(error))
    checked = set()
    for step in steps:
        env = layer_command_env("generic", step.command, clean_pytest_env=True)
        executable = step_executable(step, env)
        if executable is None:
            gaps.append(f"{step.stage}/{step.name}: missing {step.command[0]}")
        elif step.command[:2] == ["uv", "run"]:
            if step.host_node:
                env["PATH"] = host_path()
            try:
                # uv --check can succeed without creating an environment when
                # there are no packages to install; prepared runs still need it.
                if not (Path(step.cwd) / ".venv/pyvenv.cfg").is_file():
                    raise ValueError("missing .venv/pyvenv.cfg")
                run_host_probe(
                    [executable, "sync", "--locked", "--check", "--offline"],
                    cwd=Path(step.cwd),
                    env=env,
                    timeout=30,
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                detail = (
                    error.stderr
                    if isinstance(error, subprocess.CalledProcessError)
                    else str(error)
                )
                gaps.append(
                    f"{step.stage}/{step.name}: missing or stale uv environment; "
                    f"run uv sync --locked in {step.cwd}: {detail}"
                )
        if step.ready is not None and step.ready not in checked:
            checked.add(step.ready)
            try:
                step.ready()
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                gaps.append(f"{step.stage}/{step.name}: {error}")
    return gaps


def attempt_identity(
    base_ref: str,
    stages: list[str],
    bugs: tuple[int, ...],
    steps: list[Step],
    workers: int | None,
) -> dict[str, object]:
    """Bind commits, selection and tracked dependency pins, not mutable ref names."""
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("commit or remove local changes first; CI tests commits")
    sha = git("rev-parse", "HEAD")
    base_tip = git("rev-parse", f"{base_ref}^{{commit}}")
    locks = {
        path: digest(Path(path))
        for path in git("ls-files").splitlines()
        if Path(path).name.endswith((".lock", "-lock.json"))
        or Path(path).name in {"go.sum", "go.mod", "pixi.toml", "pyproject.toml"}
    }
    return {
        "version": 1,
        "sha": sha,
        "base_tip": base_tip,
        "base": git("merge-base", base_tip, sha),
        "stages": stages,
        "bugs": list(bugs),
        "workers": workers,
        "locks": locks,
        "steps": [
            {
                "stage": step.stage,
                "name": step.name,
                "command": step.command,
                "cwd": step.cwd,
                "host_node": step.host_node,
                "env": step.env,
            }
            for step in steps
        ],
    }


def execute_plan(
    steps: list[Step],
    directory: Path,
    workers: int | None,
    sha: str,
    stages: list[str],
    started: float,
) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    outcomes = run_plan(steps, directory, workers)
    failed = [outcome for outcome in outcomes if outcome.status == "failed"]
    not_run = [outcome for outcome in outcomes if outcome.status == "not run"]
    passed = len(outcomes) - len(failed) - len(not_run)
    summary = (
        f"Preflight {sha[:12]}: {passed} passed, {len(failed)} failed, "
        f"{len(not_run)} not run in {time.monotonic() - started:.0f}s"
    )
    if skipped := [stage for stage in STAGES if stage not in stages]:
        summary += f" (stages left out: {', '.join(skipped)})"
    (directory / "summary.txt").write_text(
        "\n".join([*map(report, outcomes), summary]) + "\n", encoding="utf-8"
    )
    if failed or not_run:
        print("\nTo fix:")
        print("\n".join(map(report, [*failed, *not_run])))
    print(summary)
    return 1 if failed else 2 if not_run else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="stages:\n"
        + "\n".join(f"  {name:7} {text}" for name, text in STAGES.items()),
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="Compare against this ref; fetch it first (default: %(default)s).",
    )
    parser.add_argument(
        "--pr-body",
        type=Path,
        help="PR body file; replays the bugs it closes (reads issue labels with gh).",
    )
    parser.add_argument(
        "--bug",
        type=int,
        action="append",
        default=[],
        metavar="ISSUE",
        help="Replay this bug's regression tests without a PR body; repeatable.",
    )
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument(
        "--only", choices=STAGES, action="append", help="Run only this stage."
    )
    choice.add_argument(
        "--skip",
        choices=STAGES,
        action="append",
        default=[],
        help="Leave out this stage; repeatable.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        help="pytest workers (default: up to four, or the resource lease's cores).",
    )
    parser.add_argument(
        "--list", action="store_true", help="Print the plan without running it."
    )
    parser.add_argument(
        "--check-ready",
        action="store_true",
        help="Check prepared tools and dependency locks without executing the plan.",
    )
    parser.add_argument(
        "--attempt",
        help="Claim a named, prepared-only one-shot run with a durable receipt.",
    )
    parser.add_argument(
        "--recover",
        action="store_true",
        help="Read --attempt's receipt with matching inputs; never start checks.",
    )
    args = parser.parse_args(argv)
    if args.recover and args.attempt is None:
        parser.error("--recover requires --attempt")
    if (args.check_ready and (args.attempt is not None or args.list)) or (
        args.attempt is not None and args.list
    ):
        parser.error("--check-ready, --attempt and --list are separate modes")
    try:
        return run_preflight(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if args.attempt is None and not args.check_ready:
            raise
        print(f"Preflight has no complete result: {error}", file=sys.stderr)
        return 2


def run_preflight(args: argparse.Namespace) -> int:
    attempt = attempt_directory(args.attempt) if args.attempt is not None else None
    started = time.monotonic()
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("commit or remove local changes first; CI tests commits")
    sha = git("rev-parse", "HEAD")
    base = git("merge-base", args.base, sha)
    stages = [stage for stage in args.only or STAGES if stage not in args.skip]
    bugs = closed_bugs(args.pr_body, args.bug) if "bugfix" in stages else ()
    # CI's Ubuntu lane has the widest Python selection, whatever this host is.
    head = head_selection(base, sha, "linux-x64")
    if not head.paths and not (args.check_ready or args.attempt is not None):
        print(f"Nothing changed since {args.base}.")
        return 0
    steps = [step for step in plan(head, base, sha, bugs) if step.stage in stages]
    print(f"Preflight {sha[:12]} against {base[:12]}: {len(head.paths)} changed files")
    if behind := int(git("rev-list", "--count", f"{sha}..{args.base}")):
        print(
            f"note: {args.base} has {behind} commits this branch lacks; "
            "CI tests the merge"
        )
    if "bugfix" in stages and not bugs:
        print("note: no bug replay; pass --pr-body or --bug if the PR closes a bug")
    if args.list:
        for step in steps:
            print(f"{step.stage}/{step.name}: {' '.join(step.command)[:200]}")
        return 0
    if args.check_ready or attempt is not None:
        steps = prepared_steps(steps)
    if args.check_ready:
        gaps = check_ready(steps)
        print("\n".join(gaps) if gaps else "Preflight inputs ready; no checks executed")
        return 2 if gaps else 0
    if attempt is not None:

        def identity() -> dict[str, object]:
            return attempt_identity(args.base, stages, bugs, steps, args.workers)

        expected = identity()
        if expected["sha"] != sha or expected["base"] != base:
            raise ValueError("Preflight inputs changed while planning")
        if args.recover:
            return report_receipt(attempt, recover(attempt, expected))

        def execute() -> int:
            if gaps := check_ready(steps):
                (attempt / "readiness.txt").write_text(
                    "\n".join(gaps) + "\n", encoding="utf-8"
                )
                print("\n".join(gaps))
                return 2
            return execute_plan(steps, attempt, args.workers, sha, stages, started)

        return report_receipt(
            attempt, run_attempt(attempt, expected, execute, identity)
        )
    directory = Path("out/preflight", sha[:12]).resolve()
    return execute_plan(steps, directory, args.workers, sha, stages, started)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Preflight could not start: {error}") from error
