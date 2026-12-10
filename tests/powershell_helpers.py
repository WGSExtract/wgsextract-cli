"""Persistent PowerShell session helper for script tests.

Amortizes .NET / PowerShell process startup across invocations while executing
each ``.ps1`` script inside a fresh ``[PowerShell]::Create()`` runspace with
saved/restored process environment variables and working directory.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import threading
from pathlib import Path

_HOST_SCRIPT = Path(__file__).resolve().parent / "powershell" / "persistent_host.ps1"


class _PersistentPowerShell:
    def __init__(self, shell: str) -> None:
        self._shell = shell
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None

    def _start(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_unlocked()
        proc = subprocess.Popen(
            [
                self._shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_HOST_SCRIPT),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env={**os.environ, "POWERSHELL_TELEMETRY_OPTOUT": "1"},
        )
        self._proc = proc
        responses: queue.Queue[str | None] = queue.Queue()
        self._responses = responses

        def _pump() -> None:
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    responses.put(raw)
            finally:
                responses.put(None)

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()
        self._reader = reader
        return proc

    def _close_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def run_file(
        self,
        script: Path,
        *args: str,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            self._shell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ]
        payload = json.dumps(
            {
                "script": str(script),
                "args": list(args),
                "env": env or {},
                "cwd": str(cwd) if cwd is not None else "",
            }
        )
        with self._lock:
            proc = self._start()
            assert proc.stdin is not None
            try:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
            except OSError:
                # Worker exited between calls; restart once and retry.
                proc = self._start()
                assert proc.stdin is not None
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()

            try:
                line = self._responses.get(timeout=timeout)
            except queue.Empty as exc:
                self._close_unlocked()
                raise subprocess.TimeoutExpired(cmd, timeout) from exc

            if line is None:
                stderr = ""
                if proc.stderr is not None:
                    try:
                        stderr = proc.stderr.read()
                    except OSError:
                        pass
                rc = proc.wait(timeout=5) if proc.poll() is None else proc.returncode
                self._close_unlocked()
                return subprocess.CompletedProcess(
                    cmd, rc if rc else 1, stdout="", stderr=stderr
                )

        data = json.loads(line)
        return subprocess.CompletedProcess(
            cmd,
            int(data["returncode"]),
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
        )


_SESSIONS: dict[str, _PersistentPowerShell] = {}
_SESSIONS_LOCK = threading.Lock()


def _close_all() -> None:
    with _SESSIONS_LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for session in sessions:
        session.close()


atexit.register(_close_all)


def run_powershell_file(
    shell: str,
    script: Path,
    *args: str,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 30.0,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``script`` inside a reusable PowerShell worker for ``shell``."""
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(shell)
        if session is None:
            session = _PersistentPowerShell(shell)
            _SESSIONS[shell] = session
    result = session.run_file(script, *args, env=env, cwd=cwd, timeout=timeout)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            result.args,
            output=result.stdout,
            stderr=result.stderr,
        )
    return result
