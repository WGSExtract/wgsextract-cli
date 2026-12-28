"""Collect a local supervisor timeline only for the disconnect integration test."""

import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Use the same monotonic clock and append one short record per event in both
# processes. Don't compete with the protocol on stdout or add a watcher process.
_TRACE = r"""
import os, time
_trace_fd = os.open(os.path.join(os.environ['HOME'], 'events'),
                    os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
def trace(*parts):
    line = ' '.join(map(str, parts))
    os.write(_trace_fd, f'{time.monotonic():.6f} {os.getpid()} {line}\n'.encode())
"""

_SUPERVISOR_TRACE = (
    _TRACE
    + r"""
import queue, shutil, subprocess
trace('supervisor start')

class TracedProcess(subprocess.Popen):
    def __init__(self, args, *a, **kw):
        self._logged = False
        self.label = 'ps' if args[0] == 'ps' else 'child'
        trace(self.label, 'start')
        super().__init__(args, *a, **kw)
        trace(self.label, self.pid, 'spawned')

    def poll(self):
        code = super().poll()
        if self.label == 'child':
            trace(self.label, self.pid, 'poll', code)
        return code

    def wait(self, *a, **kw):
        code = super().wait(*a, **kw)
        if not self._logged:
            trace(self.label, self.pid, 'exit', code)
            self._logged = True
        return code

subprocess.Popen = TracedProcess

def timed(label, fn):
    def call(*a, **kw):
        trace(label, 'start')
        try:
            return fn(*a, **kw)
        finally:
            trace(label, 'end')
    return call

queue.Queue.get = timed('heartbeat', queue.Queue.get)
shutil.disk_usage = timed('disk_usage', shutil.disk_usage)
_exit = os._exit
def traced_exit(code):
    trace('supervisor exit', code)
    _exit(code)
os._exit = traced_exit
"""
)


def traced_supervisor(script: str) -> str:
    return script if os.name == "nt" else _SUPERVISOR_TRACE + script


def traced_child(script: str) -> str:
    if os.name == "nt":
        return script
    return (
        _TRACE
        + "import atexit\ntrace('child start')\natexit.register(trace, 'child atexit')\n"
        + script
        + "\ntrace('child last statement')\n"
    )


def _snapshot(pid: int, folder: Path) -> str:
    start = time.monotonic()
    deadline = start + 1
    lines = [f"{start:.6f} supervisor {pid}"]

    def collect() -> None:
        # Never use a pipe, communicate(), or Popen.__exit__: after a timeout
        # those can still wait for a stuck ps. Launch itself can also stall.
        try:
            lines.append(f"load {os.getloadavg()}")
            with tempfile.TemporaryFile(dir=folder) as output:
                proc = subprocess.Popen(
                    ["ps", "-axo", "pid=,ppid=,stat=,etime=,time=,comm="],
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                )
                while proc.poll() is None:
                    if time.monotonic() >= deadline:
                        proc.kill()
                        proc.wait()
                        return
                    time.sleep(0.01)
                if proc.returncode:
                    lines.append(f"snapshot ps exited {proc.returncode}")
                    return
                output.seek(0)
                rows = output.read().decode(errors="replace").splitlines()
        except OSError as error:
            lines.append(f"snapshot failed: {type(error).__name__}")
            return
        lines.append(f"{len(rows)} processes; pid ppid stat elapsed cpu command")
        for row in rows:
            fields = row.split(maxsplit=5)
            if len(fields) == 6 and str(pid) in fields[:2]:
                lines.append(" ".join([*fields[:5], Path(fields[5]).name]))

    worker = threading.Thread(target=collect, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    if time.monotonic() >= deadline:
        lines.append("snapshot timed out")
    lines.append(f"snapshot duration {time.monotonic() - start:.6f}s")
    return "\n".join(lines)


@contextmanager
def supervisor_diagnostics(
    process: subprocess.Popen[str], folder: Path
) -> Iterator[None]:
    if os.name == "nt":
        yield
        return
    stop = threading.Event()
    events = folder / "events"

    def record(event: str) -> None:
        with events.open("a", encoding="utf-8") as stream:
            stream.write(f"{time.monotonic():.6f} test {event} {process.pid}\n")

    def tick() -> None:
        while not stop.wait(1):
            record("tick")

    record("wait start")
    threading.Thread(target=tick, daemon=True).start()
    try:
        yield
    except subprocess.TimeoutExpired as error:
        # Capture the live state before Popen.__exit__ closes the pipes.
        snapshot = _snapshot(process.pid, folder)
        try:
            timeline = events.read_text(encoding="utf-8")
        except OSError:
            timeline = "Supervisor timeline unavailable.\n"
        error.cmd = "remote supervisor"  # Omit the inline program and local paths.
        error.add_note(timeline + snapshot)
        raise
    finally:
        stop.set()
