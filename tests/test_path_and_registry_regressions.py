import csv
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psutil
import pytest

from tests.fake_tool_launchers import python_tool

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from wgsextract_cli.api import CancelToken
from wgsextract_cli.api.benchmark import BenchmarkParams, benchmark
from wgsextract_cli.core import execution_context, process_registry
from wgsextract_cli.core._windows_job import WindowsJob
from wgsextract_cli.core.dependencies import get_jar_dir
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import popen
from wgsextract_cli.core.variant_files import verify_paths_exist


class TestPathNormalizationAndProcessRegistry(unittest.TestCase):
    def tearDown(self):
        proc_registry.processes.clear()

    def test_verify_paths_exist_expands_tilde_paths(self):
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp_dir:
            target = Path(tmp_dir) / "sample.fa"
            target.write_text(">chr1\nACGT\n", encoding="utf-8")

            tilde_path = str(target).replace(str(Path.home()), "~", 1)

            verify_paths_exist({"--input": tilde_path})

    def test_reference_library_expands_tilde_root(self):
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp_dir:
            ref_dir = Path(tmp_dir)
            fasta_path = ref_dir / "hg38.fa"
            fasta_path.write_text(">chr1\nACGT\n", encoding="utf-8")

            tilde_root = str(ref_dir).replace(str(Path.home()), "~", 1)

            lib = ReferenceLibrary(tilde_root)

            self.assertEqual(lib.fasta, str(fasta_path))

    def test_get_jar_dir_expands_configured_tilde_path(self):
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp_dir:
            tilde_path = str(Path(tmp_dir)).replace(str(Path.home()), "~", 1)

            with patch(
                "wgsextract_cli.core.config.settings", {"jar_directory": tilde_path}
            ):
                self.assertEqual(get_jar_dir(), tmp_dir)

    def test_popen_unregisters_finished_processes_for_same_command(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(0.1)"]
        cmd_key = " ".join(cmd)

        proc1 = popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc2 = popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        self.assertEqual(len(proc_registry.processes[cmd_key]), 2)

        proc1.wait()
        proc2.wait()
        # Registry cleanup happens on a watcher thread; poll with a deadline.
        deadline = time.monotonic() + 10
        while cmd_key in proc_registry.processes and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertNotIn(cmd_key, proc_registry.processes)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process-tree regression")
def test_1643_windows_cleanup_kills_break_ignoring_descendants_in_both_trees(tmp_path):
    start = tmp_path / "start"

    def launch(index):
        child_pid = tmp_path / f"child-{index}.pid"
        grandchild_pid = tmp_path / f"grandchild-{index}.pid"
        grandchild = (
            "import os, signal, time; from pathlib import Path; "
            "signal.signal(signal.SIGBREAK, signal.SIG_IGN); "
            f"Path({str(grandchild_pid)!r}).write_text(str(os.getpid())); "
            "time.sleep(60)"
        )
        child = (
            "import os, signal, subprocess, sys, time; from pathlib import Path; "
            "signal.signal(signal.SIGBREAK, signal.SIG_IGN); "
            f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
            f"Path({str(child_pid)!r}).write_text(str(os.getpid())); "
            "time.sleep(60)"
        )
        parent = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess, sys, time\n"
                "from pathlib import Path\n"
                f"start = Path({str(start)!r})\n"
                "deadline = time.monotonic() + 10\n"
                "while not start.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.01)\n"
                "assert start.exists()\n"
                f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(60)",
            ],
            **process_registry.process_group_kwargs(),
        )
        return parent, (child_pid, grandchild_pid)

    registry = process_registry.ProcessRegistry()
    parents = []
    pid_files = []
    descendants = []
    try:
        for index in range(2):
            parent, files = launch(index)
            parents.append(parent)
            pid_files.extend(files)
            registry.register_process("launcher", parent)
        start.touch()
        deadline = time.monotonic() + 15
        while not all(path.exists() and path.stat().st_size > 0 for path in pid_files):
            assert all(parent.poll() is None for parent in parents)
            assert time.monotonic() < deadline, "descendants did not initialize"
            time.sleep(0.05)
        descendants = [int(path.read_text()) for path in pid_files]
        registry.cleanup()
        for parent in parents:
            parent.wait(timeout=5)
        for pid in descendants:
            listing = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            assert not any(
                len(row) > 1 and row[1] == str(pid)
                for row in csv.reader(listing.stdout.splitlines())
            ), f"descendant {pid} survived cleanup"
        descendants.clear()
    finally:
        remaining = descendants + [
            parent.pid for parent in parents if parent.poll() is None
        ]
        for pid in remaining:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                check=False,
                timeout=10,
            )
        for parent in parents:
            parent.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process-tree regression")
def test_1699_windows_cleanup_drains_stderr_after_launcher_exits(tmp_path):
    start = tmp_path / "start"
    child_pid = tmp_path / "child.pid"
    script = """
import subprocess, sys, time
from pathlib import Path

deadline = time.monotonic() + 10
while not Path(sys.argv[1]).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
assert Path(sys.argv[1]).exists()
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=sys.stderr,
)
Path(sys.argv[2]).write_text(str(child.pid))
"""
    scope = object()
    registry = process_registry.proc_registry
    with execution_context.bound(process_scope=scope):
        parent = popen(
            [sys.executable, "-c", script, str(start), str(child_pid)],
            stderr=subprocess.PIPE,
        )
    assert parent.stderr is not None
    drained = threading.Event()

    def drain():
        parent.stderr.read()
        drained.set()

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    child = None
    try:
        # Start the descendant only after the registry has assigned the job.
        start.touch()
        assert parent.wait(timeout=10) == 0
        child = psutil.Process(int(child_pid.read_text()))
        assert not drained.wait(0.25), "child must still hold stderr open"

        registry.cleanup(scope)

        assert drained.wait(5), "the child kept stderr open after cleanup"
        child.wait(timeout=5)
    finally:
        registry.cleanup(scope)
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        with suppress(psutil.NoSuchProcess):
            if child is None and child_pid.exists():
                child = psutil.Process(int(child_pid.read_text()))
            if child is not None:
                child.kill()
        reader.join(timeout=5)
        if not reader.is_alive():
            parent.stderr.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process-tree regression")
def test_797_windows_benchmark_launcher_cannot_spawn_before_job_assignment(
    tmp_path, monkeypatch
):
    from wgsextract_cli.commands.benchmark.execution import _run_cli_subprocess

    marker = tmp_path / "started"
    launcher = python_tool(
        tmp_path, "launcher", f"from pathlib import Path; Path({str(marker)!r}).touch()"
    )
    create_job = process_registry.WindowsJob

    def assign_after_delay(handle):
        # Widen the OS scheduling window before the real job assignment.
        deadline = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not marker.exists(), "benchmark child started before job assignment"
        return create_job(handle)

    monkeypatch.setattr(process_registry, "WindowsJob", assign_after_delay)
    result = _run_cli_subprocess([str(launcher)], tmp_path / "stderr.log")
    assert result.returncode == 0
    assert marker.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires a Windows Job Object")
@pytest.mark.parametrize("drains", [True, False], ids=["job-exits", "job-times-out"])
def test_1704_windows_cancel_keeps_logs_until_descendants_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drains: bool
) -> None:
    ready = tmp_path / "descendant.pid"
    release = tmp_path / "release"
    runs = tmp_path / "o" / "runs"
    descendant = f"""
import os, time
from pathlib import Path

print("descendant owns this log", flush=True)
ready = Path({str(ready)!r})
pending = ready.with_suffix(".pending")
pending.write_text(str(os.getpid()))
pending.replace(ready)
deadline = time.monotonic() + 15
while not Path({str(release)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
"""
    launcher = python_tool(
        tmp_path / "bin",
        "python",
        f"""
import os, subprocess, sys
if sys.argv[1:3] != ["-m", "wgsextract_cli.main"]:
    os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
subprocess.Popen(
    [{sys.executable!r}, "-c", {descendant!r}], stdout=sys.stdout, stderr=sys.stderr
)
""",
    )
    monkeypatch.setattr(sys, "executable", str(launcher))

    token = CancelToken()
    child: psutil.Process | None = None
    run_while_draining: tuple[str, bool] | None = None
    cancelled_at = 0.0
    elapsed = 0.0
    benchmark_thread = threading.current_thread()

    def run_contents() -> tuple[str, bool]:
        (log,) = runs.glob("*/logs/00-generate-bam.stdout.log")
        # A sharing violation protects the open log but not the dataset directory.
        return log.read_text(encoding="utf-8"), (log.parent.parent / "dataset").is_dir()

    def sleep(seconds: float) -> None:
        nonlocal cancelled_at, child, elapsed, run_while_draining
        if threading.current_thread() is not benchmark_thread or not ready.exists():
            time.sleep(seconds)
            return
        if child is None:
            child = psutil.Process(int(ready.read_text()))
            cancelled_at = time.monotonic()
            token.cancel()
            return
        elapsed += seconds
        # Beyond the short termination waits, but within the cleanup deadline.
        if drains and elapsed >= 8 and run_while_draining is None:
            run_while_draining = run_contents()
            release.touch()
            child.wait(timeout=5)
        if elapsed >= 35:
            pytest.fail("benchmark exceeded the cancellation cleanup deadline")

    # Simulate asynchronous OS termination without faking job membership.
    monkeypatch.setattr(WindowsJob, "terminate", lambda self: None)
    monkeypatch.setattr(
        process_registry,
        "time",
        SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep),
    )
    try:
        result = benchmark(
            BenchmarkParams(
                outdir=runs.parent, profile="smoke", suite="core", threads=2
            ),
            cancel=token,
            check=False,
        )
        assert child is not None, "benchmark never waited for the live descendant"
        assert (result.status, result.exit_code) == ("cancelled", 130)
        assert time.monotonic() - cancelled_at < 10
        warnings = {warning.code: warning.message for warning in result.warnings}
        cleanup_code = "benchmark_cancel_cleanup_incomplete"
        if drains:
            assert run_while_draining == ("descendant owns this log\n", True)
            assert not list(runs.iterdir())
            assert cleanup_code not in warnings
        else:
            assert child.is_running()
            assert run_contents() == ("descendant owns this log\n", True)
            assert "tools are still exiting" in warnings[cleanup_code]
    finally:
        release.touch()
        if child is not None:
            child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
