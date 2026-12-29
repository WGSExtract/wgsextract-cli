import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import psutil
import pytest

from tests.fake_tool_launchers import python_tool

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from wgsextract_cli.api import CancelToken
from wgsextract_cli.api.dev import DevBenchmarkParams, benchmark
from wgsextract_cli.core import execution_context, process_registry
from wgsextract_cli.core._windows_job import WindowsJob
from wgsextract_cli.core.dependencies import get_jar_dir
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import popen
from wgsextract_cli.core.variant_files import verify_paths_exist


def _process_live(pid: int) -> bool:
    with suppress(psutil.NoSuchProcess):
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    return False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX double fork and setsid")
@pytest.mark.parametrize(
    "shutdown",
    ["interrupt", "normal-exit", "pool-cancel", "parent-loss", "late-launch-cancel"],
)
def test_1766_cli_stops_detached_tool_after_launcher_exits(
    tmp_path: Path, shutdown: str
) -> None:
    pids = tmp_path / "pids"
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    cancelled = tmp_path / "cancelled"
    registered = tmp_path / "registered"
    launcher = textwrap.dedent(
        """
        import os, signal, sys, time

        launcher_pid = os.getpid()
        if os.fork():
            os._exit(0)
        os.setsid()
        if os.fork():
            os._exit(0)
        if sys.argv[2] != "pool-cancel":
            with open(os.devnull, "wb") as null:
                os.dup2(null.fileno(), 1)
                os.dup2(null.fileno(), 2)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pids = sys.argv[1]
        pending = pids + ".new"
        with open(pending, "w", encoding="utf-8") as fh:
            fh.write(f"{launcher_pid} {os.getpid()}")
        os.replace(pending, pids)
        time.sleep(60)
        """
    )
    script = textwrap.dedent(
        f"""
        import argparse, logging, subprocess, sys, time
        from pathlib import Path
        from wgsextract_cli.cli import bootstrap
        from wgsextract_cli.cli.bootstrap import signal_handlers, start_parent_monitor
        from wgsextract_cli.cli.dispatch import dispatch_command
        from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor, current
        from wgsextract_cli.core.process_registry import proc_registry
        from wgsextract_cli.core.stop import checkpoint
        from wgsextract_cli.core.utils import run_command

        pids = Path({str(pids)!r})
        ready = Path({str(ready)!r})
        release = Path({str(release)!r})
        cancelled = Path({str(cancelled)!r})
        registered = Path({str(registered)!r})
        command = [sys.executable, "-S", "-c", {launcher!r}, str(pids), {shutdown!r}]

        def tool():
            run_command(command, env={{}})

        def delayed_launch(command, **kwargs):
            ready.touch()
            while not release.exists():
                time.sleep(0.01)
            process = subprocess.Popen(command, **kwargs)
            while not pids.exists():
                time.sleep(0.01)
            return process

        def step(args):
            if {shutdown == "late-launch-cancel"}:
                scope = current().process_scope
                with ContextThreadPoolExecutor(1) as pool:
                    launch = pool.submit(
                        proc_registry.spawn, "tool", command, factory=delayed_launch
                    )
                    while not ready.exists():
                        time.sleep(0.01)
                    proc_registry.cancel(scope)
                    cancelled.touch()
                    launch.result(timeout=5).wait(timeout=2)
                    registered.touch()
                while cancelled.exists():
                    time.sleep(0.01)
                return
            if {shutdown == "parent-loss"}:
                # The monitored parent disappears while a launch is in flight.
                proc_registry.spawn("tool", command, factory=delayed_launch)
                while True:
                    time.sleep(0.01)
            if {shutdown == "pool-cancel"}:
                with ContextThreadPoolExecutor(1) as pool:
                    pool.submit(tool)
                    ready.touch()
                return
            tool()
            ready.touch()
            while not release.exists():
                checkpoint()
                time.sleep(0.01)

        with signal_handlers():
            if {shutdown == "parent-loss"}:
                logging.basicConfig(level=logging.WARNING, force=True)
                bootstrap.PARENT_MONITOR_INTERVAL_SECONDS = 0.05
                start_parent_monitor(int(sys.argv[1]))
            dispatch_command(argparse.Namespace(func=step, command="test", json=True,
                outdir={str(tmp_path)!r}), set())
        """
    )
    orphan = None
    parent: subprocess.Popen[bytes] | None = (
        subprocess.Popen([sys.executable, "-S", "-c", "import time; time.sleep(60)"])
        if shutdown == "parent-loss"
        else None
    )
    parent_arg = str(parent.pid) if parent is not None else "0"
    with subprocess.Popen(
        [sys.executable, "-c", script, parent_arg],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as cli:
        try:
            deadline = time.monotonic() + 15
            if shutdown == "late-launch-cancel":
                while not cancelled.exists():
                    assert time.monotonic() < deadline and cli.poll() is None
                    time.sleep(0.01)
                release.touch()
                while not registered.exists():
                    assert time.monotonic() < deadline and cli.poll() is None
                    time.sleep(0.01)
                _, pid = map(int, pids.read_text(encoding="utf-8").split())
                # The refusing registration must stop it, not final CLI cleanup.
                assert not _process_live(pid)
                cancelled.unlink()
                assert cli.wait(timeout=6) == 0
                return
            if shutdown == "parent-loss":
                import select

                assert parent is not None
                while not ready.exists():
                    assert time.monotonic() < deadline and cli.poll() is None
                    time.sleep(0.01)
                parent.terminate()
                parent.wait(timeout=2)
                assert cli.stderr is not None
                assert select.select([cli.stderr], [], [], 4)[0]
                assert "disappeared" in cli.stderr.readline()
                release.touch()
                assert cli.wait(timeout=6) == 1
                _, pid = map(int, pids.read_text(encoding="utf-8").split())
                assert not _process_live(pid)
                return
            while not (pids.exists() and ready.exists()):
                assert time.monotonic() < deadline and cli.poll() is None
                time.sleep(0.01)
            launcher_pid, child_pid = map(int, pids.read_text(encoding="utf-8").split())
            orphan = psutil.Process(child_pid)
            while _process_live(launcher_pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not _process_live(launcher_pid)
            assert _process_live(child_pid)
            assert os.getsid(child_pid) != launcher_pid

            if shutdown == "normal-exit":
                release.touch()
            else:
                cli.send_signal(signal.SIGINT)
            stdout, stderr = cli.communicate(timeout=6)
            assert cli.returncode == (0 if shutdown == "normal-exit" else 130), stderr
            if shutdown != "normal-exit":
                assert json.loads(stdout)["status"] == "cancelled"
            assert not (orphan.is_running() and _process_live(child_pid))
        finally:
            if parent is not None:
                if parent.poll() is None:
                    parent.terminate()
                with suppress(subprocess.TimeoutExpired):
                    parent.wait(timeout=2)
            if cli.poll() is None:
                cli.kill()
            if orphan is None and pids.exists():
                _, pid = map(int, pids.read_text(encoding="utf-8").split())
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    candidate = psutil.Process(pid)
                    if str(pids) in candidate.cmdline():
                        orphan = candidate
            if orphan is not None:
                with suppress(psutil.NoSuchProcess):
                    orphan.kill()


def _read_pid_pair(path: Path, deadline: float) -> tuple[int, int]:
    """Read ``"<launcher_pid> <child_pid>"`` while tolerating transient Windows
    sharing/antivirus ``PermissionError`` locks right after the writer closes
    the file."""
    while True:
        try:
            parts = path.read_text(encoding="utf-8").split()
            if len(parts) == 2:
                return int(parts[0]), int(parts[1])
        except (FileNotFoundError, PermissionError, ValueError):
            if time.monotonic() >= deadline:
                raise
        else:
            if time.monotonic() >= deadline:
                raise AssertionError(f"Expected two PIDs in {path}, got {parts!r}")
        time.sleep(0.01)


@pytest.mark.parametrize(
    ("detached", "stream", "pool_wait"),
    [
        (False, False, "none"),
        pytest.param(
            True,
            False,
            "none",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions"),
        ),
        (False, True, "none"),
        (False, True, "future"),
        (False, True, "shutdown"),
    ],
    ids=[
        "exited-launcher",
        "nested-session",
        "blocked-stream",
        "worker-future",
        "pool-exit",
    ],
)
def test_1746_interrupt_reaps_step_with_a_surviving_descendant(
    tmp_path: Path, detached: bool, stream: bool, pool_wait: str
) -> None:
    pids = tmp_path / "pids"
    ready = tmp_path / "ready"
    stop = tmp_path / "stop"
    interrupt = tmp_path / "interrupt"
    closing_pool = tmp_path / "closing-pool"
    # Write and close the PID file before touching a separate readiness marker
    # (without MoveFileExW/replace on ``pids``) so Windows never observes a
    # DELETE-access rename handle when the parent opens ``pids`` for reading.
    child = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with open(sys.argv[2], 'w', encoding='utf-8') as fh:\n"
        "    fh.write(sys.argv[1] + ' ' + str(os.getpid()))\n"
        "with open(sys.argv[3], 'w', encoding='utf-8') as fh:\n"
        "    fh.write('1')\n"
        "stop = sys.argv[4]\n"
        "end = time.monotonic() + 60\n"
        "while not os.path.exists(stop) and time.monotonic() < end:\n"
        "    time.sleep(0.05)\n"
    )
    launcher = (
        "import os, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-S', '-c', {child!r}, str(os.getpid()), "
        "sys.argv[1], sys.argv[2], sys.argv[3]], "
        f"start_new_session={detached})\n"
        f"if {detached}:\n"
        "    stop = sys.argv[3]\n"
        "    end = time.monotonic() + 60\n"
        "    while not os.path.exists(stop) and time.monotonic() < end:\n"
        "        time.sleep(0.05)\n"
    )
    script = textwrap.dedent(
        f"""
        import argparse, signal, subprocess, sys, threading, time
        from contextlib import contextmanager
        from pathlib import Path
        from wgsextract_cli.cli.bootstrap import install_signal_handlers
        from wgsextract_cli.cli.dispatch import dispatch_command
        from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
        from wgsextract_cli.core.utils import popen, run_command

        def run_tool():
            command = [
                sys.executable,
                "-S",
                "-c",
                {launcher!r},
                {str(pids)!r},
                {str(ready)!r},
                {str(stop)!r},
            ]
            if {stream}:
                tool = popen(command, stdout=subprocess.PIPE)
                try:
                    for line in tool.stdout:
                        pass
                finally:
                    tool.stdout.close()
            else:
                run_command(command)

        def step(args):
            if {pool_wait!r} == "none":
                run_tool()
                return

            @contextmanager
            def body():
                yield
                Path({str(closing_pool)!r}).touch()

            with ContextThreadPoolExecutor(1) as pool, body():
                future = pool.submit(run_tool)
                if {pool_wait!r} == "future":
                    future.result()

        def console_interrupt():
            path = Path({str(interrupt)!r})
            while not path.exists():
                time.sleep(0.01)
            signal.raise_signal(signal.SIGINT)

        install_signal_handlers()
        if sys.platform == "win32":
            threading.Thread(target=console_interrupt, daemon=True).start()
        dispatch_command(argparse.Namespace(func=step, command="test", json=True,
            outdir={str(tmp_path)!r}), set())
        """
    )
    with subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as cli:
        try:
            deadline = time.monotonic() + 15
            while (
                (
                    not ready.exists()
                    or (pool_wait == "shutdown" and not closing_pool.exists())
                )
                and time.monotonic() < deadline
                and cli.poll() is None
            ):
                time.sleep(0.01)
            if not ready.exists():
                stderr = cli.communicate(timeout=2)[1] if cli.poll() is not None else ""
                pytest.fail(
                    f"descendant did not publish PIDs (cli poll={cli.poll()}): {stderr}"
                )
            launcher_pid, child_pid = _read_pid_pair(pids, deadline)
            if pool_wait == "shutdown":
                assert closing_pool.exists()
            while (
                not detached
                and _process_live(launcher_pid)
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert _process_live(launcher_pid) == detached
            assert _process_live(child_pid)
            assert cli.poll() is None

            if sys.platform == "win32":
                interrupt.touch()
            else:
                cli.send_signal(signal.SIGINT)
            stdout, stderr = cli.communicate(timeout=6)
            assert cli.returncode == 130, stderr
            assert json.loads(stdout)["status"] == "cancelled"
            deadline = time.monotonic() + 2
            while _process_live(child_pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not _process_live(child_pid)
            assert not _process_live(launcher_pid)
        finally:
            with suppress(OSError):
                stop.write_text("1", encoding="utf-8")
            if cli.poll() is None:
                cli.kill()
            with suppress(subprocess.TimeoutExpired):
                cli.wait(timeout=5)


def test_1746_read_pid_pair_retries_transient_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    pids.write_text("4242 4343", encoding="utf-8")
    real_read_text = Path.read_text
    attempts = 0

    def flaky_read_text(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal attempts
        if self == pids and attempts < 2:
            attempts += 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    assert _read_pid_pair(pids, time.monotonic() + 2) == (4242, 4343)
    assert attempts == 2

    def always_locked(self: Path, *args: object, **kwargs: object) -> str:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "read_text", always_locked)
    with pytest.raises(PermissionError):
        _read_pid_pair(pids, time.monotonic() + 0.03)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
def test_1746_acmg_site_build_stops_worker_during_first_exception_wait(tmp_path):
    ready = tmp_path / "source.pid"
    script = """
import argparse, sys
from pathlib import Path
from wgsextract_cli.cli.bootstrap import signal_handlers
from wgsextract_cli.cli.dispatch import dispatch_command
from wgsextract_cli.core import acmg_sites
from wgsextract_cli.core.utils import run_command

root = Path(sys.argv[1])

def source(*args):
    if args[0] == "gnomad":
        run_command([sys.executable, "-S", "-c",
            "import os,sys,time; "
            "p=sys.argv[1]; q=p+'.new'; "
            "open(q,'w',encoding='utf-8').write(str(os.getpid())); "
            "os.replace(q,p); time.sleep(60)",
            str(root / "source.pid")])
    return []

def command(args):
    # Stand in for a source with a hung bgzip process; exercise the real
    # database build's concurrent wait and process-scope cleanup.
    acmg_sites.acmg_data.fastvep_version = lambda: "test"
    acmg_sites._source_databases = source
    acmg_sites.build_databases({}, {}, None, root / "cache", 1)

with signal_handlers():
    dispatch_command(argparse.Namespace(func=command, command="test", outdir=str(root)), set())
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as cli:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists():
                assert time.monotonic() < deadline and cli.poll() is None
                time.sleep(0.01)
            pid = int(ready.read_text(encoding="utf-8"))
            cli.send_signal(signal.SIGINT)
            assert cli.wait(timeout=6) == 130
            assert not _process_live(pid)
        finally:
            if cli.poll() is None:
                cli.kill()
            if ready.exists() and _process_live(
                pid := int(ready.read_text(encoding="utf-8"))
            ):
                with suppress(psutil.NoSuchProcess):
                    psutil.Process(pid).kill()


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
        cmd = [sys.executable, "-c", "import sys; sys.stdin.read()"]
        cmd_key = " ".join(cmd)
        children = []
        try:
            for _ in range(2):
                children.append(
                    popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                )
            self.assertEqual(len(proc_registry.processes[cmd_key]), 2)
        finally:
            for proc in children:
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
        # Registry cleanup happens on a watcher thread; poll with a deadline.
        deadline = time.monotonic() + 10
        while cmd_key in proc_registry.processes and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertNotIn(cmd_key, proc_registry.processes)


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree regression")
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
            assert registry.has_live_windows_job(parent)
        start.touch()
        deadline = time.monotonic() + 15
        while not all(path.exists() and path.stat().st_size > 0 for path in pid_files):
            assert all(parent.poll() is None for parent in parents)
            assert time.monotonic() < deadline, "descendants did not initialize"
            time.sleep(0.05)
        descendants = [
            psutil.Process(int(path.read_text(encoding="utf-8"))) for path in pid_files
        ]
        registry.cleanup()
        for parent in parents:
            parent.wait(timeout=5)
        # taskkill returns before the descendants finish exiting. Then compare the
        # processes, since a PID alone can already belong to a new one (#3055).
        psutil.wait_procs(descendants, timeout=5)
        for descendant in descendants:
            assert not descendant.is_running(), (
                f"descendant {descendant.pid} survived cleanup"
            )
        descendants.clear()
    finally:
        registry.cleanup()
        remaining = [child.pid for child in descendants if child.is_running()] + [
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


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree regression")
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
        child = psutil.Process(int(child_pid.read_text(encoding="utf-8")))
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
                child = psutil.Process(int(child_pid.read_text(encoding="utf-8")))
            if child is not None:
                child.kill()
        reader.join(timeout=5)
        if not reader.is_alive():
            parent.stderr.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree regression")
def test_797_windows_benchmark_launcher_cannot_spawn_before_job_assignment(
    tmp_path, monkeypatch
):
    from wgsextract_cli.commands.dev.benchmark._subprocess import _run_cli_subprocess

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
    launcher_code = f"""
import subprocess, sys
subprocess.Popen(
    [{sys.executable!r}, "-c", {descendant!r}], stdout=sys.stdout, stderr=sys.stderr
)
"""
    real_spawn = process_registry.ProcessRegistry.spawn
    leader: subprocess.Popen[bytes] | None = None

    def spawn(
        registry: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        nonlocal leader
        if list(command[:3]) == [sys.executable, "-m", "wgsextract_cli.main"]:
            leader = real_spawn(
                registry, key, [sys.executable, "-c", launcher_code], **kwargs
            )
            return leader
        return real_spawn(registry, key, command, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)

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
            assert leader is not None
            assert leader.wait(timeout=5) == 0
            child = psutil.Process(int(ready.read_text(encoding="utf-8")))
            assert child.is_running()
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
            DevBenchmarkParams(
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


def test_2656_windows_job_struct_layouts_match_win64_abi() -> None:
    import ctypes

    from wgsextract_cli.core import _windows_job as job

    assert job._JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION == 1
    assert job._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION == 9
    assert job._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
    assert ctypes.sizeof(job._BasicLimits) == 64
    assert job._BasicLimits.LimitFlags.offset == 16
    assert job._BasicLimits.MinimumWorkingSetSize.offset == 24
    assert job._BasicLimits.ActiveProcessLimit.offset == 40
    assert job._BasicLimits.Affinity.offset == 48
    assert job._BasicLimits.PriorityClass.offset == 56
    assert job._BasicLimits.SchedulingClass.offset == 60
    assert ctypes.sizeof(job._ExtendedLimits) == 144
    assert job._ExtendedLimits.IoInfo.offset == 64
    assert job._ExtendedLimits.ProcessMemoryLimit.offset == 112
    assert ctypes.sizeof(job._BasicAccounting) == 48
    assert job._BasicAccounting.TotalPageFaultCount.offset == 32
    assert job._BasicAccounting.ActiveProcesses.offset == 40


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group signalling")
def test_2711_process_registry_never_calls_killpg_for_mock_or_invalid_pgid() -> None:
    """Invalid/mock PIDs must raise ValueError and never reach os.killpg for issue #2711.

    Patching os.killpg, os.kill, and psutil.Process before importing
    process_registry guarantees that even replaying this test against an
    unfixed checkout cannot emit a real kill(-1, SIGTERM).
    """
    script = textwrap.dedent(
        """
        import json, os, signal
        from unittest.mock import MagicMock
        import psutil

        killpg_calls = []
        kill_calls = []
        bad_psutil_pids = []

        def fake_killpg(pgid, sig):
            killpg_calls.append([repr(pgid), int(pgid), int(sig)])

        def fake_kill(pid, sig):
            kill_calls.append([repr(pid), int(pid), int(sig)])

        real_psutil_process = psutil.Process

        def guarded_psutil_process(pid=None):
            if type(pid) is not int or pid <= 1:
                bad_psutil_pids.append(repr(pid))
                raise psutil.NoSuchProcess(1)
            return real_psutil_process(pid)

        os.killpg = fake_killpg
        os.kill = fake_kill
        psutil.Process = guarded_psutil_process
        psutil.pids = lambda: []

        from wgsextract_cli.core import process_registry

        class FakeLiveProc:
            def __init__(self, pid):
                self.pid = pid
                self.returncode = None

            def poll(self):
                return self.returncode

            def _internal_poll(self, *_args, **_kwargs):
                return self.returncode

            def wait(self, timeout=None):
                del timeout
                return 0

            def terminate(self):
                self.returncode = -15

            def kill(self):
                self.returncode = -9

        class FakeCompletedProc:
            def __init__(self, pid=0, returncode=0):
                self.pid = pid
                self.returncode = returncode

            def poll(self):
                return self.returncode

            def _internal_poll(self, *_args, **_kwargs):
                return self.returncode

            def wait(self, timeout=None):
                del timeout
                return self.returncode

        registry = process_registry.ProcessRegistry()
        bad_handles = [
            MagicMock(),
            FakeLiveProc(1),
            FakeLiveProc(0),
            FakeLiveProc(-1),
            FakeLiveProc(-42),
            FakeLiveProc(True),
            FakeLiveProc(None),
            FakeLiveProc(0x80000000),
            FakeLiveProc(0xFFFFFFFF),
            FakeLiveProc(0x100000001),
        ]

        remember_errors = []
        for proc in bad_handles:
            try:
                process_registry.remember_process_group(proc)
            except ValueError as exc:
                remember_errors.append(str(exc))

        cleanup_errors = []
        unexpected_errors = []
        for proc in bad_handles:
            registry.register_process("bad", proc)
            try:
                registry.cleanup()
            except ValueError as exc:
                cleanup_errors.append(str(exc))
            except Exception as exc:
                unexpected_errors.append(repr(exc))

        # A completed in-process stand-in (pid=0, returncode=0) with no owned
        # process group must be skipped cleanly without raising or signalling.
        completed = FakeCompletedProc(pid=0, returncode=0)
        process_registry.terminate_trees([completed])

        safe_killpg_errors = []
        valid_forwarded = False
        if hasattr(process_registry, "safe_killpg"):
            for bad_pgid in (
                MagicMock(),
                1,
                0,
                -1,
                -42,
                True,
                False,
                None,
                "123",
                0x80000000,
                0xFFFFFFFF,
                0x100000001,
            ):
                try:
                    process_registry.safe_killpg(bad_pgid, signal.SIGTERM)
                except ValueError as exc:
                    safe_killpg_errors.append(str(exc))
            before = len(killpg_calls)
            assert process_registry.safe_killpg(424242, signal.SIGTERM) is True
            valid_forwarded = killpg_calls[before:] == [
                ["424242", 424242, int(signal.SIGTERM)]
            ]
            del killpg_calls[before:]

        print(
            json.dumps(
                {
                    "killpg_calls": killpg_calls,
                    "kill_calls": kill_calls,
                    "bad_psutil_pids": bad_psutil_pids,
                    "remember_error_count": len(remember_errors),
                    "cleanup_error_count": len(cleanup_errors),
                    "unexpected_errors": unexpected_errors,
                    "safe_killpg_error_count": len(safe_killpg_errors),
                    "expected_handles": len(bad_handles),
                    "valid_forwarded": valid_forwarded,
                }
            )
        )
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["killpg_calls"] == [], (
        f"Unexpected os.killpg calls: {data['killpg_calls']}"
    )
    assert data["kill_calls"] == [], f"Unexpected os.kill calls: {data['kill_calls']}"
    assert data["bad_psutil_pids"] == [], (
        f"Unexpected psutil.Process calls on invalid PIDs: {data['bad_psutil_pids']}"
    )
    assert data["unexpected_errors"] == []
    assert data["remember_error_count"] == data["expected_handles"]
    assert data["cleanup_error_count"] == data["expected_handles"]
    assert data["safe_killpg_error_count"] == 12
    assert data["valid_forwarded"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group signalling")
def test_2711_mixed_batch_terminates_valid_children_before_raising_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid handles and detached tools must still be cleaned up if a batch also
    contains an invalid PID/mock handle (#2711)."""
    from unittest.mock import MagicMock, Mock

    registry = process_registry.ProcessRegistry()
    scope = object()
    cleaned_scopes: list[object | None] = []

    class _StubPosixRun:
        def cleanup(
            self, target_scope: object | None = None, *, rescan: bool = False
        ) -> None:
            del rescan
            cleaned_scopes.append(target_scope)

    registry._posix_run = _StubPosixRun()  # type: ignore[assignment]
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        **process_registry.process_group_kwargs(),
    )
    try:
        process_registry.remember_process_group(child)
        bad_mock = MagicMock()
        with execution_context.bound(process_scope=scope):
            registry.register_process("bad", bad_mock)
            registry.register_process("good", child)
        with pytest.raises(ValueError, match="Refusing to signal invalid"):
            registry.cleanup(scope)
        assert cleaned_scopes == [scope], (
            "detached POSIX run.cleanup(scope) must run before ValueError propagates"
        )
        assert child.poll() is not None, (
            "valid POSIX child must be terminated and reaped before raising"
        )
        assert not _process_live(child.pid)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)

    # Also verify Windows unowned mixed batch terminates & reaps valid handles first.
    win_registry = process_registry.ProcessRegistry()
    good_win = Mock(pid=1234)
    good_win.poll.side_effect = [None, 0, 0]
    bad_win = Mock(pid=1)
    bad_win.poll.return_value = None
    win_registry.register_process("bad", bad_win)
    win_registry.register_process("good", good_win)
    run_mock = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(process_registry, "uses_windows_processes", lambda: True)
    monkeypatch.setattr(process_registry.subprocess, "run", run_mock)
    monkeypatch.setattr(process_registry.time, "sleep", lambda _: None)

    with pytest.raises(ValueError, match="Refusing to signal invalid"):
        win_registry.cleanup()

    run_mock.assert_called_once_with(
        ["taskkill", "/F", "/T", "/PID", "1234"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        check=False,
    )
    good_win.wait.assert_called_once()
    bad_win.kill.assert_not_called()
    bad_win.wait.assert_not_called()


def test_2711_mixed_batch_keeps_valid_survivor_owned_and_drops_invalid_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cleanup() raises on an invalid handle, detached cleanup runs, a valid
    surviving process stays owned, and the invalid handle stays removed."""
    from unittest.mock import MagicMock, Mock

    registry = process_registry.ProcessRegistry()
    scope = object()
    cleaned_scopes: list[object | None] = []

    class _StubPosixRun:
        def cleanup(
            self, target_scope: object | None = None, *, rescan: bool = False
        ) -> None:
            del rescan
            cleaned_scopes.append(target_scope)

    registry._posix_run = _StubPosixRun()  # type: ignore[assignment]
    survivor = Mock(pid=4242)
    survivor.poll.return_value = None
    bad_mock = MagicMock()
    bad_mock.poll.return_value = None
    with execution_context.bound(process_scope=scope):
        registry.register_process("bad", bad_mock)
        registry.register_process("good", survivor)

    def _stub_terminate(processes: list[object]) -> None:
        assert survivor in processes
        assert bad_mock in processes
        raise ValueError("Refusing to signal invalid POSIX process group id")

    monkeypatch.setattr(process_registry, "terminate_trees", _stub_terminate)

    with pytest.raises(ValueError, match="Refusing to signal invalid"):
        registry.cleanup(scope)

    assert cleaned_scopes == [scope]
    assert registry.processes == {"good": {survivor}}
    assert registry._scopes == {survivor: scope}
    assert "bad" not in registry.processes
    assert bad_mock not in registry._scopes


def test_2711_refused_non_reconcilable_handles_are_removed_from_registry() -> None:
    """Refusing a non-reconcilable handle after cancel() must drop it from both
    registry maps, both for completed pid=0 stand-ins and live invalid PIDs."""
    from unittest.mock import MagicMock, Mock

    registry = process_registry.ProcessRegistry()
    scope = object()
    registry.cancel(scope)

    completed_standin = Mock(pid=0, returncode=0)
    completed_standin.poll.return_value = 0
    with execution_context.bound(process_scope=scope):
        assert registry.register_process("completed", completed_standin) is False
    assert "completed" not in registry.processes
    assert completed_standin not in registry._scopes

    invalid_live = MagicMock()
    invalid_live.poll.return_value = None
    with (
        execution_context.bound(process_scope=scope),
        pytest.raises(ValueError, match="Refusing to signal invalid"),
    ):
        registry.register_process("bad", invalid_live)
    assert "bad" not in registry.processes
    assert invalid_live not in registry._scopes


if __name__ == "__main__":
    unittest.main()
