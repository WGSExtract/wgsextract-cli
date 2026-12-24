"""Select and replay changed GUI tests for the bugfix red-green gate."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict

from scripts.ci_bugfix_verdict import CaseKey, ReplayRunResult
from scripts.safe_kill import (
    require_valid_posix_pgid,
    safe_kill_pid,
    safe_killpg,
)

GUI_ROOT = PurePosixPath("gui/next")
GUI_TEST_ROOT = GUI_ROOT / "tests"
APP_ROOT = PurePosixPath("gui/app")
APP_TEST_ROOT = APP_ROOT / "tests"
GUI_TEST_ROOTS = (GUI_TEST_ROOT, APP_TEST_ROOT)
APP_TEST_SUFFIX = ".test.mjs"
PRODUCTION_PICKER = str(GUI_TEST_ROOT / "web-path-picker.browser.mjs")
SCRIPTS = Path(__file__).resolve().parent
NODE_TEST_RUNTIME = APP_ROOT / "scripts/node-test-runtime.json"
SETUP_TIMEOUT_SECONDS = 180


@dataclass(frozen=True)
class NodeTestRuntime:
    app_node_options: tuple[str, ...] = ()
    next_unit_args: tuple[str, ...] = ()


class GuiTestDiff(TypedDict):
    file: str
    before: str
    after: str | None


class GuiTestCase(TypedDict):
    name: str
    line: int
    column: int


def _is_unit_test(path: str) -> bool:
    return PurePosixPath(path).match("*.test.*")


def is_next_test_file(path: str) -> bool:
    return PurePosixPath(path).parent == GUI_TEST_ROOT and (
        _is_unit_test(path) or path.endswith(".browser.mjs")
    )


def is_app_test_file(path: str) -> bool:
    return PurePosixPath(path).parent == APP_TEST_ROOT and PurePosixPath(
        path
    ).name.endswith(APP_TEST_SUFFIX)


def is_gui_test_file(path: str) -> bool:
    return is_next_test_file(path) or is_app_test_file(path)


def select_gui_test_files(entries: Sequence[tuple[str, str]]) -> list[str]:
    return [
        path for status, path in entries if status != "D" and is_gui_test_file(path)
    ]


def _setup(
    command: list[str],
    cwd: Path,
    *,
    input_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        input=input_text,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=SETUP_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"{' '.join(command)} failed in {cwd} (exit {result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout


def _has_npm_script(root: Path, script: str) -> bool:
    package_json = root / "package.json"
    if not package_json.is_file():
        return False
    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    scripts = data.get("scripts")
    return isinstance(scripts, dict) and isinstance(scripts.get(script), str)


def _npm_executable() -> str:
    return shutil.which("npm") or shutil.which("npm.cmd") or "npm"


def _app_build_env() -> dict[str, str]:
    env = dict(os.environ)
    # Preserve POSIX virtualenv symlinks: never .resolve() sys.executable.
    env["WGSE_PYTHON"] = sys.executable
    python_dir = str(Path(sys.executable).parent)
    existing_path = env.get("PATH", "")
    env["PATH"] = (
        f"{python_dir}{os.pathsep}{existing_path}" if existing_path else python_dir
    )
    return env


def prepare_gui_parser(tree: Path) -> None:
    """Install the locked TypeScript 5 AST parser in `tree / GUI_ROOT` when needed."""
    parser_root = tree / GUI_ROOT
    # gui/app pins TypeScript 7 (native binary without the JS compiler AST API),
    # so AST case diffing always uses the trusted base's gui/next TypeScript 5 parser.
    if (
        not (parser_root / "node_modules" / "typescript").exists()
        and (parser_root / "package-lock.json").is_file()
    ):
        _setup([_npm_executable(), "ci", "--ignore-scripts"], parser_root)


def prepare_gui(tree: Path, targets: Sequence[str]) -> None:
    npm = _npm_executable()
    needs_next = any(is_next_test_file(path) for path in targets)
    needs_app = any(is_app_test_file(path) for path in targets)
    next_root = tree / GUI_ROOT
    if needs_next:
        _setup([npm, "ci", "--ignore-scripts"], next_root)
    if needs_app or PRODUCTION_PICKER in targets:
        app_root = tree / APP_ROOT
        _setup([npm, "ci", "--ignore-scripts"], app_root)
        if needs_app and _has_npm_script(app_root, "build"):
            _setup([npm, "run", "build"], app_root, env=_app_build_env())
    if any(path.endswith(".browser.mjs") for path in targets):
        _setup(
            ["node", "node_modules/playwright/cli.js", "install", "chromium"],
            next_root,
        )


def changed_gui_cases(
    tree: Path, changes: Sequence[GuiTestDiff]
) -> dict[str, list[GuiTestCase]]:
    if not changes:
        return {}
    prepare_gui_parser(tree)
    cases: dict[str, list[GuiTestCase]] = json.loads(
        _setup(
            ["node", str(SCRIPTS / "ci_bugfix_node_cases.mjs")],
            tree / GUI_ROOT,
            input_text=json.dumps(changes),
        )
    )
    return cases


def _record_keys(
    record: Mapping[str, Any], *, file_prefix: str = ""
) -> tuple[str, tuple[str, str], CaseKey]:
    raw_file = str(record["file"])
    file = f"{file_prefix}{raw_file}"
    ancestry = record.get("ancestry")
    if isinstance(ancestry, list) and ancestry:
        root = ancestry[0]
        root_file = f"{file_prefix}{root.get('file') or raw_file}"
        outer_loc = f"{root_file}.{root['line']}:{root['column']}"
        outer_name = str(root["name"])
        parts: list[str] = [outer_loc, outer_name]
        for frame in ancestry[1:]:
            frame_file = f"{file_prefix}{frame.get('file') or raw_file}"
            parts.append(f"{frame_file}.{frame['line']}:{frame['column']}")
            parts.append(str(frame["name"]))
        return root_file, (outer_loc, outer_name), tuple(parts)
    name = str(record["name"])
    outer_name = str(record.get("outer_name", name))
    outer_line = record.get("outer_line", record["line"])
    outer_column = record.get("outer_column", record["column"])
    outer_loc = f"{file}.{outer_line}:{outer_column}"
    return file, (outer_loc, outer_name), (outer_loc, name)


def parse_node_report(
    stdout: str,
    stderr: str,
    exit_code: int,
    timed_out: bool,
    *,
    eligible: set[tuple[str, str]] | None = None,
    file_prefix: str = "",
) -> ReplayRunResult:
    passed: set[CaseKey] = set()
    failed: set[CaseKey] = set()
    skipped: set[CaseKey] = set()
    seen: set[CaseKey] = set()
    ambiguous: set[CaseKey] = set()
    errors: list[tuple[str, str, str]] = []
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            if timed_out:  # A killed reporter may leave a partial final line.
                break
            raise
        status = record["status"]
        outer_file, outer_key, case_key = _record_keys(record, file_prefix=file_prefix)
        file_level = bool(record.get("file_level"))
        is_eligible = eligible is None or outer_key in eligible
        if is_eligible and not file_level:
            if case_key in seen:
                ambiguous.add(case_key)
            else:
                seen.add(case_key)
        if status == "timeout":
            if is_eligible or file_level:
                timed_out = True
        elif status == "error":
            if is_eligible or file_level:
                # Correlate load/setup failures with any eligible test in this file.
                errors.append(("", outer_file, record["message"]))
        elif is_eligible:
            # Identity-only "container" records (subtestsFailed / suite) are
            # tracked above for duplicate-invocation ambiguity without adding
            # assertion pass/fail evidence.
            if status == "pass":
                passed.add(case_key)
            elif status == "fail":
                failed.add(case_key)
            elif status == "skip":
                skipped.add(case_key)
    return ReplayRunResult(
        passed=frozenset(passed),
        failed=frozenset(failed),
        skipped=frozenset(skipped),
        collection_errors=tuple(errors),
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        ambiguous=frozenset(ambiguous),
    )


def _decode_partial(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _spawn_node(
    command: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> subprocess.Popen[str]:
    if sys.platform == "win32":
        return subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )


def _posix_tree_targets(root_pid: int) -> tuple[set[int], set[int]]:
    """Snapshot owned PGIDs and descendant PIDs before signalling the leader."""
    pgids = {root_pid}
    if sys.platform == "win32":
        return pgids, set()
    children_by_ppid: dict[int, list[int]] = {}
    pgid_by_pid: dict[int, int] = {}
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,pgid="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return pgids, set()
    if result.returncode:
        return pgids, set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        children_by_ppid.setdefault(ppid, []).append(pid)
        pgid_by_pid[pid] = pgid
    owned_pids: set[int] = {root_pid}
    owned_pids.update(pid for pid, pgid in pgid_by_pid.items() if pgid == root_pid)
    queue = list(owned_pids)
    while queue:
        parent = queue.pop()
        for child in children_by_ppid.get(parent, ()):
            if child not in owned_pids:
                owned_pids.add(child)
                queue.append(child)
    # Only signal a descendant's separate PGID if its group leader is itself an
    # owned descendant (for example, a detached Vite preview server).
    for pid in owned_pids:
        member_pgid = pgid_by_pid.get(pid)
        if member_pgid is not None and member_pgid in owned_pids:
            pgids.add(member_pgid)
    stragglers = {
        pid
        for pid in owned_pids
        if pid != root_pid and pgid_by_pid.get(pid) not in pgids
    }
    return pgids, stragglers


def _posix_group_alive(pgid: int) -> bool:
    if sys.platform == "win32":
        return False
    try:
        safe_killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _posix_pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        return False
    try:
        safe_kill_pid(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_process_group(
    process: subprocess.Popen[str],
    *,
    grace_seconds: float = 0.5,
    wait_seconds: float = 5.0,
) -> None:
    """Terminate the replay process group/tree and wait for cleanup."""
    if sys.platform == "win32":
        if process.poll() is None:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
        if process.poll() is None:
            with suppress(OSError):
                process.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=wait_seconds)
        return

    pgids, stragglers = _posix_tree_targets(
        require_valid_posix_pgid(process.pid, label="POSIX process id")
    )

    def _signal_all(sig: int) -> None:
        for pgid in pgids:
            with suppress(ProcessLookupError, PermissionError):
                safe_killpg(pgid, sig)
        for pid in stragglers:
            with suppress(ProcessLookupError, PermissionError):
                safe_kill_pid(pid, sig)

    def _any_alive() -> bool:
        return (
            process.poll() is None
            or any(_posix_group_alive(pgid) for pgid in pgids)
            or any(_posix_pid_alive(pid) for pid in stragglers)
        )

    _signal_all(signal.SIGTERM)
    grace_deadline = time.monotonic() + grace_seconds
    while time.monotonic() < grace_deadline:
        if not _any_alive():
            return
        time.sleep(0.02)

    if process.poll() is None:
        extra_pgids, extra_stragglers = _posix_tree_targets(process.pid)
        pgids |= extra_pgids
        stragglers |= extra_stragglers
    _signal_all(signal.SIGKILL)
    if process.poll() is None:
        with suppress(OSError):
            process.kill()
    with suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=wait_seconds)
    kill_deadline = time.monotonic() + wait_seconds
    while time.monotonic() < kill_deadline:
        if not _any_alive():
            break
        time.sleep(0.02)


def _package_root(path: str) -> PurePosixPath:
    if is_next_test_file(path):
        return GUI_ROOT
    if is_app_test_file(path):
        return APP_ROOT
    raise ValueError(f"Unsupported GUI test path: {path}")


def _test_name_pattern_option(cases: Sequence[GuiTestCase]) -> str:
    names = dict.fromkeys(case["name"] for case in cases)
    pattern = "|".join(
        re.sub(r"([\\^$.*+?()\[\]{}|])", r"\\\1", name) for name in names
    )
    return f"--test-name-pattern=^(?:{pattern})$"


def load_node_test_runtime(head_tree: Path, targets: Sequence[str]) -> NodeTestRuntime:
    if not any(
        is_app_test_file(path) or (is_next_test_file(path) and _is_unit_test(path))
        for path in targets
    ):
        return NodeTestRuntime()
    try:
        contents = (head_tree / NODE_TEST_RUNTIME).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Missing Node test runtime configuration in the head checkout: {NODE_TEST_RUNTIME}"
        ) from exc
    config = json.loads(contents)

    def flags(key: str) -> tuple[str, ...]:
        value = config.get(key) if isinstance(config, dict) else None
        if not isinstance(value, list) or not all(
            isinstance(arg, str) for arg in value
        ):
            raise ValueError(f"{NODE_TEST_RUNTIME}: {key} must be a list of Node flags")
        return tuple(value)

    return NodeTestRuntime(flags("appNodeOptions"), flags("nextUnitArgs"))


def _run_node(
    tree: Path,
    side: str,
    targets: Mapping[str, Sequence[GuiTestCase]],
    options: Sequence[str],
    timeout: float,
    *,
    node_options: Sequence[str] = (),
) -> ReplayRunResult:
    roots = {_package_root(path) for path in targets}
    if len(roots) != 1:
        raise ValueError(
            f"Expected targets from one GUI package root, got {sorted(targets)}"
        )
    package_root = next(iter(roots))
    file_prefix = "" if package_root == GUI_ROOT else f"{package_root}/"
    label = "New UI" if package_root == GUI_ROOT else "Desktop app"
    relative_targets = {
        str(PurePosixPath(path).relative_to(package_root)): cases
        for path, cases in targets.items()
    }
    # Both trees run the head's declarations. Match the exact call site so a
    # same-named context test cannot supply evidence for a skipped/absent test.
    eligible = {
        (f"{file_prefix}{path}.{case['line']}:{case['column']}", case["name"])
        for path, cases in relative_targets.items()
        for case in cases
    }
    command = [
        "node",
        *options,
        "--test",
        "--test-concurrency=1",
        f"--test-reporter={(SCRIPTS / 'ci_bugfix_node_reporter.mjs').as_uri()}",
        "--",
        *relative_targets,
    ]
    isolated_dir: tempfile.TemporaryDirectory[str] | None = None
    env: dict[str, str] | None = None
    if package_root == APP_ROOT:
        # Match gui/app/scripts/run-node-tests.mjs: isolate app data folders so
        # setup/uninstall tests never touch a developer's installed runtime.
        isolated_dir = tempfile.TemporaryDirectory(
            prefix="wgsextract-gui-app-replay-", ignore_cleanup_errors=True
        )
        isolated_root = Path(isolated_dir.name)
        env = {
            **os.environ,
            "NODE_OPTIONS": " ".join(
                (os.environ.get("NODE_OPTIONS", ""), *node_options)
            ).strip(),
            "LOCALAPPDATA": str(isolated_root / "LocalAppData"),
            "XDG_DATA_HOME": str(isolated_root / "data"),
        }
    try:
        process = _spawn_node(command, tree / package_root, env=env)
        try:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
                returncode = (
                    process.returncode if process.returncode is not None else -1
                )
                run = parse_node_report(
                    stdout,
                    stderr,
                    returncode,
                    False,
                    eligible=eligible,
                    file_prefix=file_prefix,
                )
            except subprocess.TimeoutExpired as exc:
                _terminate_process_group(process)
                try:
                    stdout, stderr = process.communicate(timeout=1.0)
                except subprocess.TimeoutExpired as drain_exc:
                    stdout = _decode_partial(drain_exc.stdout or exc.stdout)
                    stderr = _decode_partial(drain_exc.stderr or exc.stderr)
                run = parse_node_report(
                    stdout,
                    stderr,
                    -1,
                    True,
                    eligible=eligible,
                    file_prefix=file_prefix,
                )
        except BaseException:
            if process.poll() is None:
                _terminate_process_group(process)
            raise
        finally:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()
    finally:
        if isolated_dir is not None:
            isolated_dir.cleanup()
    print(
        f"{label} {side}: {', '.join(targets)}: {len(run.passed)} passed, "
        f"{len(run.failed)} failed, {len(run.skipped)} skipped, "
        f"{len(run.collection_errors)} setup/load errors "
        f"(exit {run.exit_code}{', timeout' if run.timed_out else ''})"
    )
    if run.exit_code:
        for line in run.stdout.splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record["status"] in {"fail", "error", "timeout"}:
                print(f"  [{record['status']}] {record['name']}: {record['message']}")
        if run.stderr:
            print(run.stderr.rstrip())
    return run


def run_gui_tests(
    tree: Path,
    side: str,
    cases_by_file: Mapping[str, list[GuiTestCase]],
    timeout: float,
    *,
    runtime: NodeTestRuntime,
    deadline: float | None = None,
) -> list[ReplayRunResult]:
    side_deadline = time.monotonic() + timeout if deadline is None else deadline
    runs: list[ReplayRunResult] = []

    def remaining_budget() -> float:
        return side_deadline - time.monotonic()

    def budget_exhausted(paths: Sequence[str]) -> ReplayRunResult:
        print(
            f"GUI {side}: {', '.join(paths)}: skipped after shared {timeout:g}s "
            "side budget was exhausted (timeout)"
        )
        return ReplayRunResult(
            passed=frozenset(),
            failed=frozenset(),
            skipped=frozenset(),
            collection_errors=(),
            exit_code=-1,
            timed_out=True,
            stderr=(
                f"Shared {timeout:g}s per-side test budget exhausted before "
                f"running {', '.join(paths)}.\n"
            ),
        )

    unit_files = {
        path: cases
        for path, cases in cases_by_file.items()
        if is_next_test_file(path) and _is_unit_test(path) and cases
    }
    if unit_files:
        budget = remaining_budget()
        if budget <= 0:
            runs.append(budget_exhausted(list(unit_files)))
            return runs
        runs.append(_run_node(tree, side, unit_files, runtime.next_unit_args, budget))
    app_items = [
        (path, cases)
        for path, cases in cases_by_file.items()
        if is_app_test_file(path) and cases
    ]
    browser_items = [
        (path, cases)
        for path, cases in cases_by_file.items()
        if is_next_test_file(path) and path.endswith(".browser.mjs") and cases
    ]
    for index, (path, cases) in enumerate(app_items):
        budget = remaining_budget()
        if budget <= 0:
            runs.append(
                budget_exhausted(
                    [item_path for item_path, _ in app_items[index:]]
                    + [item_path for item_path, _ in browser_items]
                )
            )
            return runs
        runs.append(
            _run_node(
                tree,
                side,
                {path: cases},
                (_test_name_pattern_option(cases),),
                budget,
                node_options=runtime.app_node_options,
            )
        )
    # Browser suites use their existing Vite dev preview, with one dependency
    # seed per tree. Different files can require different node:test filters.
    for index, (path, cases) in enumerate(browser_items):
        budget = remaining_budget()
        if budget <= 0:
            runs.append(
                budget_exhausted([item_path for item_path, _ in browser_items[index:]])
            )
            break
        runs.append(
            _run_node(
                tree, side, {path: cases}, (_test_name_pattern_option(cases),), budget
            )
        )
    return runs
