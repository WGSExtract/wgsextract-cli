"""Collect a local supervisor timeline only for the disconnect integration test."""

import os
import subprocess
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


def _snapshot(pid: int) -> str:
    lines = [f"{time.monotonic():.6f} supervisor {pid}"]
    try:
        lines.append(f"load {os.getloadavg()}")
        rows = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,stat=,etime=,time=,comm="],
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=1,
        ).splitlines()
    except (OSError, subprocess.SubprocessError) as error:
        lines.append(f"snapshot failed: {type(error).__name__}")
    else:
        lines.append(f"{len(rows)} processes; pid ppid stat elapsed cpu command")
        for row in rows:
            fields = row.split(maxsplit=5)
            if len(fields) == 6 and str(pid) in fields[:2]:
                lines.append(" ".join([*fields[:5], Path(fields[5]).name]))
    return "\n".join(lines)


@contextmanager
def supervisor_diagnostics(
    process: subprocess.Popen[str], folder: Path
) -> Iterator[None]:
    try:
        yield
    except subprocess.TimeoutExpired as error:
        if os.name != "nt":
            # Capture the live state before Popen.__exit__ closes the pipes.
            snapshot = _snapshot(process.pid)
            try:
                timeline = (folder / "events").read_text(encoding="utf-8")
            except OSError:
                timeline = "No supervisor events recorded.\n"
            error.cmd = "remote supervisor"  # Omit the inline program and local paths.
            error.add_note(timeline + snapshot)
        raise
