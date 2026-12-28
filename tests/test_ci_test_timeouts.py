from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci_changes import routes
from scripts.ci_select_tests import select_tests

CI_POLICY = True

REPO_ROOT = Path(__file__).resolve().parents[1]
GUI_NEXT_PACKAGE = REPO_ROOT / "gui" / "next" / "package.json"
GUI_CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gui-ci.yml"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"

MAX_NODE_TEST_TIMEOUT_MS = 300_000
MAX_FAULTHANDLER_TIMEOUT_S = 600

_TEST_TIMEOUT_FLAG_RE = re.compile(r"--test-timeout(?:=|\s+)(\d+)\b")


def _extract_node_test_timeout_ms(command: str) -> int | None:
    match = _TEST_TIMEOUT_FLAG_RE.search(command)
    return int(match.group(1)) if match is not None else None


def _run_pytest_with_conftest(
    test_file: Path, *extra_args: str, timeout: float = 20.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "-c",
            str(PYPROJECT_TOML),
            # Keep the repository config without collecting shared temp ancestors.
            f"--rootdir={test_file.parent}",
            f"--confcutdir={test_file.parent}",
            "-p",
            "tests.conftest",
            "-o",
            "addopts=",
            *extra_args,
            str(test_file),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


def test_2819_run_pytest_with_conftest_does_not_collect_shared_temp_ancestors(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tmp_path / "bugfix-red-green-sibling").mkdir()
    (tree / "conftest.py").write_text(
        "from pathlib import Path\n"
        "\n"
        "class CollectionBoundary:\n"
        "    def pytest_collect_directory(self, path, parent):\n"
        "        assert path.is_relative_to(Path(__file__).parent), "
        "f'collection escaped replay tree: {path}'\n"
        "\n"
        "def pytest_configure(config):\n"
        "    config.pluginmanager.register(CollectionBoundary())\n",
        encoding="utf-8",
    )
    test_file = tree / "test_sample.py"
    test_file.write_text(
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(0)\n"
        "def test_config(request):\n"
        f"    assert str(request.config.inipath) == {str(PYPROJECT_TOML)!r}\n"
        "    assert any(m.startswith('timeout:') "
        "for m in request.config.getini('markers'))\n",
        encoding="utf-8",
    )

    result = _run_pytest_with_conftest(test_file, "--strict-markers")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_2762_gui_next_package_scripts_bound_node_test_timeout() -> None:
    package = json.loads(GUI_NEXT_PACKAGE.read_text(encoding="utf-8"))
    scripts: dict[str, str] = package["scripts"]
    expected_scripts = {
        "test",
        "test:browser",
        "test:browser:fast",
        "test:browser:webkit",
    }
    assert expected_scripts.issubset(scripts)

    node_test_scripts = {
        name: cmd
        for name, cmd in scripts.items()
        if "node " in cmd and re.search(r"(?:^|\s)--test(?:\s|$)", cmd)
    }
    assert expected_scripts.issubset(node_test_scripts)

    for name, cmd in sorted(node_test_scripts.items()):
        timeout_ms = _extract_node_test_timeout_ms(cmd)
        assert timeout_ms is not None, (
            f"New UI package.json script {name!r} runs `node --test` without "
            f"--test-timeout: {cmd!r}"
        )
        assert 0 < timeout_ms <= MAX_NODE_TEST_TIMEOUT_MS, (
            f"New UI package.json script {name!r} timeout {timeout_ms}ms must be "
            f"within (0, {MAX_NODE_TEST_TIMEOUT_MS}]"
        )


def test_2762_gui_ci_workflow_bounds_next_browser_test_timeout() -> None:
    workflow = yaml.safe_load(GUI_CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs: dict[str, dict[str, object]] = workflow["jobs"]
    assert "next-browser" in jobs
    assert "next-browser-daemon" in jobs

    invocations: list[tuple[str, str, str]] = []
    for job_name, job in jobs.items():
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            run_script = step.get("run")
            if not isinstance(run_script, str):
                continue
            step_name = str(step.get("name", "<unnamed>"))
            for line in run_script.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if "node " in stripped and re.search(
                    r"(?:^|\s)--test(?:\s|$)", stripped
                ):
                    invocations.append((job_name, step_name, stripped))

    seen_jobs = {job_name for job_name, _, _ in invocations}
    assert {"next-browser", "next-browser-daemon"}.issubset(seen_jobs)

    for job_name, step_name, command in invocations:
        timeout_ms = _extract_node_test_timeout_ms(command)
        assert timeout_ms is not None, (
            f".github/workflows/gui-ci.yml {job_name}/{step_name} runs `node --test` "
            f"without --test-timeout: {command!r}"
        )
        assert 0 < timeout_ms <= MAX_NODE_TEST_TIMEOUT_MS, (
            f".github/workflows/gui-ci.yml {job_name}/{step_name} timeout "
            f"{timeout_ms}ms must be within (0, {MAX_NODE_TEST_TIMEOUT_MS}]"
        )


def test_2762_gui_next_package_json_selects_timeout_policy_test() -> None:
    selected = select_tests(["gui/next/package.json"])
    assert isinstance(selected, list)
    assert "tests/test_ci_test_timeouts.py" in selected
    assert routes(["gui/next/package.json"])["cli"] is True


def test_2762_pyproject_configures_pytest_faulthandler_timeout() -> None:
    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    ini = pyproject["tool"]["pytest"]["ini_options"]
    faulthandler_timeout = ini.get("faulthandler_timeout")
    assert isinstance(faulthandler_timeout, int | float), (
        "pyproject.toml [tool.pytest.ini_options] must set faulthandler_timeout"
    )
    assert 0 < faulthandler_timeout <= MAX_FAULTHANDLER_TIMEOUT_S

    markers = ini.get("markers", [])
    assert any(
        isinstance(marker, str) and marker.startswith("timeout:") for marker in markers
    ), "pyproject.toml [tool.pytest.ini_options].markers must declare 'timeout:'"


def test_2762_pytest_cli_timeout_terminates_hung_test(tmp_path: Path) -> None:
    test_file = tmp_path / "test_hung_cli_timeout.py"
    test_file.write_text(
        "import time\n"
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "def test_hangs() -> None:\n"
        "    while True:\n"
        "        time.sleep(0.05)\n"
        "\n"
        "def test_after_hang_still_runs() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    result = _run_pytest_with_conftest(test_file, "--test-timeout=0.5")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 2 passed" in result.stdout, combined
    assert "Current thread" in result.stderr or "Thread 0x" in result.stderr, (
        f"expected faulthandler traceback on stderr, got:\n{result.stderr}"
    )


def test_2762_pytest_timeout_marker_and_disable(tmp_path: Path) -> None:
    marker_file = tmp_path / "test_marker_timeout.py"
    marker_file.write_text(
        "import time\n"
        "import pytest\n"
        "from tests.timeout_guard import active_timeout_count\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "@pytest.mark.timeout(0.4)\n"
        "def test_marker_hangs() -> None:\n"
        "    while True:\n"
        "        time.sleep(0.05)\n"
        "\n"
        "@pytest.mark.timeout(0)\n"
        "def test_marker_disables_short_cli_timeout() -> None:\n"
        "    assert active_timeout_count() == 0\n"
        "    time.sleep(0.45)\n",
        encoding="utf-8",
    )
    result = _run_pytest_with_conftest(marker_file, "--test-timeout=0.3")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 2 passed" in result.stdout, combined

    cli_disable_file = tmp_path / "test_disable_cli_timeout.py"
    cli_disable_file.write_text(
        "import time\n"
        "import pytest\n"
        "from tests.timeout_guard import active_timeout_count\n"
        "\n"
        "@pytest.mark.timeout(0.2)\n"
        "def test_cli_zero_disables_marker_timeout() -> None:\n"
        "    assert active_timeout_count() == 0\n"
        "    time.sleep(0.45)\n",
        encoding="utf-8",
    )
    disabled_result = _run_pytest_with_conftest(cli_disable_file, "--test-timeout=0")
    assert disabled_result.returncode == 0, (
        disabled_result.stdout + disabled_result.stderr
    )
    assert "1 passed" in disabled_result.stdout


def test_2762_shared_monotonic_deadline_spans_setup_and_call(tmp_path: Path) -> None:
    teardown_marker = tmp_path / "teardown_ran.txt"
    test_file = tmp_path / "test_shared_budget.py"
    test_file.write_text(
        "from pathlib import Path\n"
        "import time\n"
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "@pytest.fixture\n"
        "def slow_setup():\n"
        "    setup_end = time.monotonic() + 0.6\n"
        "    while (rem := setup_end - time.monotonic()) > 0:\n"
        "        time.sleep(min(0.05, rem))\n"
        "    yield\n"
        f"    Path({str(teardown_marker)!r}).write_text('cleaned', encoding='utf-8')\n"
        "\n"
        "def test_sum_exceeds_single_deadline(slow_setup) -> None:\n"
        "    while True:\n"
        "        time.sleep(0.02)\n",
        encoding="utf-8",
    )
    # Setup sleeps against a single 0.6s monotonic deadline (>3x headroom below
    # the 2.0s budget so timer coalescing cannot time out inside setup), and
    # call must inherit only the remaining share of that same 2.0s deadline.
    result = _run_pytest_with_conftest(test_file, "--test-timeout=2.0")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 1 passed" in result.stdout, combined
    assert teardown_marker.read_text(encoding="utf-8") == "cleaned"
    remaining_match = re.search(r"\((\d+\.\d+)s remaining in call\)", combined)
    assert remaining_match is not None, combined
    remaining_in_call = float(remaining_match.group(1))
    assert 0.0 < remaining_in_call <= 1.6, combined


def test_2762_committed_timeout_fails_even_if_test_swallows_base_exception(
    tmp_path: Path,
) -> None:
    test_file = tmp_path / "test_swallowed_timeout.py"
    test_file.write_text(
        "import time\n"
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "def test_catches_base_exception_and_returns() -> None:\n"
        "    try:\n"
        "        while True:\n"
        "            time.sleep(0.02)\n"
        "    except BaseException:\n"
        "        return\n"
        "\n"
        "def test_following_passes() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    result = _run_pytest_with_conftest(test_file, "--test-timeout=0.4")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 2 passed" in result.stdout, combined


def test_2762_timer_callback_paused_during_dump_never_injects_into_next_phase() -> None:
    from tests.timeout_guard import (
        TestTimeoutError,
        active_timeout_count,
        enforce_test_timeout,
    )

    baseline = active_timeout_count()
    dump_started = threading.Event()
    release_dump = threading.Event()
    dump_finished = threading.Event()

    def paused_dump(_message: str) -> None:
        dump_started.set()
        release_dump.wait(timeout=5.0)
        dump_finished.set()

    with pytest.raises(TestTimeoutError, match="timed out"):
        with enforce_test_timeout(
            0.05,
            phase="call",
            nodeid="tests/test_ci_test_timeouts.py::paused_dump",
            hard_exit_grace=0.5,
            dump_fn=paused_dump,
        ):
            assert active_timeout_count() == baseline + 1
            assert dump_started.wait(timeout=5.0)
            # Phase finishes cleanly while the timer callback is paused in dump_fn:
            # committed timeout fails THIS phase synchronously, and the callback
            # must never inject into the next phase once released.

    release_dump.set()
    assert dump_finished.wait(timeout=5.0)
    time.sleep(0.2)
    assert active_timeout_count() == baseline


def test_2762_final_escalation_log_paused_while_phase_exits_never_kills_worker() -> (
    None
):
    from tests.timeout_guard import (
        TestTimeoutError,
        active_timeout_count,
        enforce_test_timeout,
    )

    baseline = active_timeout_count()
    escalation_started = threading.Event()
    release_escalation = threading.Event()
    escalation_finished = threading.Event()

    def paused_escalation_log(_message: str) -> None:
        escalation_started.set()
        release_escalation.wait(timeout=5.0)
        escalation_finished.set()

    with pytest.raises(TestTimeoutError, match="timed out"):
        with enforce_test_timeout(
            0.05,
            phase="call",
            nodeid="tests/test_ci_test_timeouts.py::paused_final_log",
            hard_exit_grace=0.05,
            dump_fn=lambda _msg: None,
            escalation_log_fn=paused_escalation_log,
        ):
            while not escalation_started.is_set():
                try:
                    escalation_started.wait(timeout=0.02)
                except TestTimeoutError:
                    pass
            # Phase exits while the timer thread is paused inside
            # escalation_log_fn. Because escalation_log_fn runs outside the
            # guard lock, guard.exit() completes immediately without blocking
            # and os._exit(1) is never called after escalation_log_fn resumes.

    release_escalation.set()
    assert escalation_finished.wait(timeout=5.0)
    time.sleep(0.1)
    assert active_timeout_count() == baseline


@pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="SIGALRM is POSIX-only")
def test_2762_preserves_caller_sigalrm_and_fixture_sigalrm_handler(
    tmp_path: Path,
) -> None:
    from tests.timeout_guard import enforce_test_timeout

    fired = threading.Event()
    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.getitimer(signal.ITIMER_REAL)

    def caller_handler(_signum: int, _frame: object) -> None:
        fired.set()

    signal.signal(signal.SIGALRM, caller_handler)
    signal.setitimer(signal.ITIMER_REAL, 0.15)
    try:
        with enforce_test_timeout(
            5.0,
            phase="call",
            nodeid="tests/test_ci_test_timeouts.py::caller_alarm",
            hard_exit_grace=0.0,
        ):
            assert fired.wait(timeout=2.0), "caller SIGALRM alarm was clobbered"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer != (0.0, 0.0):
            signal.setitimer(signal.ITIMER_REAL, *prev_timer)

    test_file = tmp_path / "test_fixture_sigalrm.py"
    test_file.write_text(
        "import signal\n"
        "import threading\n"
        "import pytest\n"
        "\n"
        "@pytest.fixture\n"
        "def fixture_alarm():\n"
        "    fired = threading.Event()\n"
        "    prev_handler = signal.getsignal(signal.SIGALRM)\n"
        "    prev_timer = signal.getitimer(signal.ITIMER_REAL)\n"
        "    def handler(_signum, _frame):\n"
        "        fired.set()\n"
        "    signal.signal(signal.SIGALRM, handler)\n"
        "    yield handler, fired\n"
        "    signal.setitimer(signal.ITIMER_REAL, 0)\n"
        "    signal.signal(signal.SIGALRM, prev_handler)\n"
        "    if prev_timer != (0.0, 0.0):\n"
        "        signal.setitimer(signal.ITIMER_REAL, *prev_timer)\n"
        "\n"
        "def test_fixture_handler_survives_into_call(fixture_alarm) -> None:\n"
        "    handler, fired = fixture_alarm\n"
        "    assert signal.getsignal(signal.SIGALRM) is handler\n"
        "    signal.setitimer(signal.ITIMER_REAL, 0.1)\n"
        "    assert fired.wait(timeout=2.0)\n",
        encoding="utf-8",
    )
    result = _run_pytest_with_conftest(test_file, "--test-timeout=5")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


@pytest.mark.skipif(
    not hasattr(signal, "pthread_sigmask"),
    reason="pthread_sigmask is POSIX-only",
)
def test_2762_blocked_sigint_unblocked_in_teardown_never_leaks_interrupt(
    tmp_path: Path,
) -> None:
    teardown_marker = tmp_path / "sigint_teardown_ok.txt"
    test_file = tmp_path / "test_blocked_sigint.py"
    test_file.write_text(
        "from pathlib import Path\n"
        "import signal\n"
        "import time\n"
        "import pytest\n"
        "from tests.timeout_guard import TestTimeoutError\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "@pytest.fixture\n"
        "def block_sigint():\n"
        "    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})\n"
        "    yield\n"
        "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})\n"
        "    time.sleep(0.05)\n"
        f"    Path({str(teardown_marker)!r}).write_text('clean', encoding='utf-8')\n"
        "\n"
        "def test_times_out_while_sigint_blocked(block_sigint) -> None:\n"
        "    try:\n"
        "        while True:\n"
        "            time.sleep(0.02)\n"
        "    except TestTimeoutError:\n"
        "        deadline = time.monotonic() + 0.15\n"
        "        while time.monotonic() < deadline:\n"
        "            try:\n"
        "                time.sleep(0.02)\n"
        "            except TestTimeoutError:\n"
        "                pass\n"
        "        raise\n"
        "\n"
        "def test_next_still_passes() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    result = _run_pytest_with_conftest(test_file, "--test-timeout=0.4")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 1, combined
    assert "timed out" in combined.lower(), combined
    assert "1 failed, 2 passed" in result.stdout, combined
    assert teardown_marker.read_text(encoding="utf-8") == "clean"


def test_2762_hung_unwind_escalates_and_terminates_cleanly(tmp_path: Path) -> None:
    pool_file = tmp_path / "test_hung_executor_escalation.py"
    pool_file.write_text(
        "from concurrent.futures import ThreadPoolExecutor\n"
        "import threading\n"
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "def test_executor_blocked_in_c_wait() -> None:\n"
        "    stop = threading.Event()\n"
        "    with ThreadPoolExecutor(max_workers=1) as pool:\n"
        "        future = pool.submit(stop.wait, 30.0)\n"
        "        future.result()\n",
        encoding="utf-8",
    )
    pool_result = _run_pytest_with_conftest(pool_file, "--test-timeout=0.5")
    pool_combined = pool_result.stdout + "\n" + pool_result.stderr
    assert pool_result.returncode == 1, pool_combined
    assert "; exiting worker)" in pool_result.stderr, pool_combined
    assert (
        "Current thread" in pool_result.stderr or "Thread 0x" in pool_result.stderr
    ), pool_combined

    finally_file = tmp_path / "test_hung_finally_escalation.py"
    finally_file.write_text(
        "import time\n"
        "import pytest\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "def test_swallows_base_exception_in_finally() -> None:\n"
        "    try:\n"
        "        while True:\n"
        "            time.sleep(0.02)\n"
        "    finally:\n"
        "        while True:\n"
        "            try:\n"
        "                time.sleep(0.05)\n"
        "            except BaseException:\n"
        "                pass\n",
        encoding="utf-8",
    )
    escalated_result = _run_pytest_with_conftest(finally_file, "--test-timeout=0.5")
    escalated_combined = escalated_result.stdout + "\n" + escalated_result.stderr
    assert escalated_result.returncode == 1, escalated_combined
    assert "; exiting worker)" in escalated_result.stderr, escalated_combined
    assert "uninterruptible after " in escalated_result.stderr, escalated_combined
    assert (
        "Current thread" in escalated_result.stderr
        or "Thread 0x" in escalated_result.stderr
    ), escalated_combined


@pytest.mark.parametrize("user_config_delay", [0.0, 0.6], ids=["normal", "slow-config"])
def test_2762_late_debugger_attach_and_detach_disables_item_teardown_timeout(
    tmp_path: Path,
    user_config_delay: float,
) -> None:
    # contract: 0.6s exceeds the unchanged 0.4s item budget, reproducing #2856
    # if the guard-only module accidentally uses per-test config isolation.
    # The warmup's 30s budget still allows session fixtures to initialize.
    (tmp_path / "conftest.py").write_text(
        "import time\n"
        "from tests import conftest as shared\n"
        "\n"
        "def pytest_fixture_setup(fixturedef, request):\n"
        "    if (fixturedef.argname == '_isolate_user_config'\n"
        "            and fixturedef.func.__module__ == shared.__name__):\n"
        f"        time.sleep({user_config_delay!r})\n",
        encoding="utf-8",
    )
    teardown_marker = tmp_path / "debugger_teardown_ok.txt"
    test_file = tmp_path / "test_debugger_attach_detach.py"
    test_file.write_text(
        "import bdb\n"
        "from pathlib import Path\n"
        "import sys\n"
        "import time\n"
        "import pytest\n"
        "from tests.timeout_guard import active_timeout_count\n"
        "\n"
        "# Reuse the session-isolated home: these tests only exercise guards.\n"
        "# Creating another config directory can exhaust the short budget.\n"
        "@pytest.fixture(scope='module', autouse=True)\n"
        "def _isolate_user_config(_isolate_session_config):\n"
        "    yield\n"
        "\n"
        "@pytest.mark.timeout(30)\n"
        "def test_warmup_session_fixtures() -> None:\n"
        "    assert True\n"
        "\n"
        "class _NoOpDebugger(bdb.Bdb):\n"
        "    def user_line(self, frame) -> None:\n"
        "        pass\n"
        "\n"
        "@pytest.fixture\n"
        "def cleanup_after_debug():\n"
        "    yield\n"
        "    time.sleep(0.1)\n"
        f"    Path({str(teardown_marker)!r}).write_text('ok', encoding='utf-8')\n"
        "\n"
        "def test_attach_sleep_detach_then_teardown(cleanup_after_debug) -> None:\n"
        "    assert active_timeout_count() >= 1\n"
        "    dbg = _NoOpDebugger()\n"
        "    dbg.reset()\n"
        "    sys.settrace(dbg.trace_dispatch)\n"
        "    try:\n"
        "        assert active_timeout_count() == 0\n"
        "        time.sleep(0.55)\n"
        "    finally:\n"
        "        sys.settrace(None)\n",
        encoding="utf-8",
    )
    result = _run_pytest_with_conftest(test_file, "--test-timeout=0.4")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 0, combined
    assert "2 passed" in result.stdout, combined
    assert teardown_marker.read_text(encoding="utf-8") == "ok"


@pytest.mark.timeout(0)
def test_2762_cached_settrace_reference_works_after_guard_exit() -> None:
    from tests.timeout_guard import active_timeout_count, enforce_test_timeout

    def noop_trace(_frame: Any, _event: str, _arg: Any) -> Any:
        return noop_trace

    assert active_timeout_count() == 0
    original_settrace = sys.settrace

    with enforce_test_timeout(
        5.0,
        phase="call",
        nodeid="tests/test_ci_test_timeouts.py::cache_settrace",
        hard_exit_grace=0.0,
    ):
        assert active_timeout_count() == 1
        cached_settrace = sys.settrace
        assert cached_settrace is not original_settrace

    assert active_timeout_count() == 0
    assert sys.settrace is original_settrace

    # Even after the guard exits and restores sys.settrace, the cached wrapper
    # keeps working because it closes over the wrapped setter.
    previous = sys.gettrace()
    try:
        cached_settrace(noop_trace)
        assert sys.gettrace() is noop_trace
        cached_settrace(None)
        assert sys.gettrace() is None
    finally:
        sys.settrace(previous)


def test_2762_parse_test_timeout_validation_and_worker_thread_timeout() -> None:
    from tests.timeout_guard import (
        TestTimeoutError,
        enforce_test_timeout,
        parse_test_timeout,
    )

    assert parse_test_timeout("0") == 0.0
    assert parse_test_timeout("420") == 420.0
    assert parse_test_timeout("1.5") == 1.5
    for bad in ("-1", "nan", "inf", "-inf", "abc"):
        with pytest.raises(ValueError):
            parse_test_timeout(bad)

    outcome: list[BaseException] = []
    stop = threading.Event()

    def worker() -> None:
        try:
            with enforce_test_timeout(
                0.2,
                phase="call",
                nodeid="tests/test_ci_test_timeouts.py::worker_thread",
                hard_exit_grace=0.0,
            ):
                while not stop.wait(0.01):
                    pass
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert len(outcome) == 1
        assert isinstance(outcome[0], TestTimeoutError)
        assert "timed out" in str(outcome[0]).lower()
    finally:
        stop.set()
        thread.join()


@pytest.mark.timeout(0)
def test_3157_timeout_guard_unregisters_when_timer_start_is_interrupted():
    from tests.timeout_guard import (
        TestTimeoutError,
        active_timeout_count,
        cancel_active_timeouts,
        enforce_test_timeout,
    )

    baseline = active_timeout_count()
    original_settrace = sys.settrace
    timers = []

    def interrupted_start(timer):
        timers.append(timer)
        raise TestTimeoutError("interrupted startup")

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(threading.Timer, "start", interrupted_start)
            with pytest.raises(TestTimeoutError, match="interrupted startup"):
                with enforce_test_timeout(5, phase="call", nodeid="startup"):
                    pytest.fail("interrupted startup reached the guarded body")
        assert active_timeout_count() == baseline
        assert sys.settrace is original_settrace
        assert len(timers) == 1 and timers[0].finished.is_set()
    finally:
        cancel_active_timeouts()
