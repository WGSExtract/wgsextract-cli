"""Persistent PowerShell session helper for script tests.

Amortizes .NET / PowerShell process startup across invocations while executing
each ``.ps1`` script in a fresh runspace with a custom ``PSHost`` (preserving
``pwsh -File`` exit-status semantics), synchronized process environment and
home directory, concurrent OS stdout/stderr draining, per-request framing, and
bounded tree-killing timeout/shutdown cleanup.
"""

from __future__ import annotations

import atexit
import codecs
import json
import os
import queue
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import IO, Any

import psutil

from wgsextract_cli.core._windows_job import WindowsJob
from wgsextract_cli.core.tool_commands import _tool_command_parts

_HOST_SCRIPT = Path(__file__).resolve().parent / "powershell" / "persistent_host.ps1"
_FRAME_BEGIN_PREFIX = "__WGSE_PS_FRAME_BEGIN_"
_FRAME_END_PREFIX = "__WGSE_PS_FRAME_END_"
_STDERR_END_PREFIX = "__WGSE_PS_STDERR_END_"
_FRAME_SUFFIX = "__"
_READ_CHUNK_SIZE = 65536
_CREATE_SUSPENDED = 0x4

_getpgid: Callable[[int], int] | None = getattr(os, "getpgid", None)
_killpg: Callable[[int, int], None] | None = getattr(os, "killpg", None)
_sigkill: int | None = getattr(signal, "SIGKILL", None)


def _normalize_shell_command(shell: str | os.PathLike[str]) -> tuple[str, ...]:
    """Normalize a PowerShell executable path or wrapper command into argv."""
    if isinstance(shell, os.PathLike):
        return (os.fspath(shell),)
    parts = _tool_command_parts(shell)
    if not parts:
        raise ValueError(f"Empty PowerShell command: {shell!r}")
    return tuple(parts)


def _effective_env(overrides: Mapping[str, str] | None) -> dict[str, str]:
    """Return the full process environment overlaid with explicit overrides."""
    merged = dict(os.environ)
    merged["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
    if not overrides:
        return merged
    if os.name == "nt":
        by_upper = {key.upper(): key for key in merged}
        for key, value in overrides.items():
            existing = by_upper.get(key.upper())
            if existing is not None and existing != key:
                del merged[existing]
            merged[key] = value
            by_upper[key.upper()] = key
    else:
        merged.update(overrides)
    return merged


def _strip_single_newline(text: str) -> str:
    if text.startswith("\r\n"):
        return text[2:]
    if text.startswith("\n"):
        return text[1:]
    return text


def _pump_stream(stream: IO[bytes], out_queue: queue.Queue[str | None]) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while True:
            chunk = stream.read(_READ_CHUNK_SIZE)
            if not chunk:
                break
            decoded = decoder.decode(chunk, final=False)
            if decoded:
                out_queue.put(decoded)
        tail = decoder.decode(b"", final=True)
        if tail:
            out_queue.put(tail)
    except OSError:
        pass
    finally:
        out_queue.put(None)


def _terminate_process_tree(
    proc: subprocess.Popen[bytes], job: WindowsJob | None
) -> None:
    """Terminate the worker process and all of its descendants with bounded wait."""
    if os.name == "nt":
        if job is not None:
            with suppress(OSError):
                job.terminate()
            with suppress(OSError):
                job.close()
        with suppress(psutil.Error):
            for child in psutil.Process(proc.pid).children(recursive=True):
                with suppress(psutil.Error):
                    child.kill()
        if proc.poll() is None:
            with suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
        if proc.poll() is None:
            with suppress(OSError):
                proc.kill()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)
        return

    descendants: list[psutil.Process] = []
    with suppress(psutil.Error):
        descendants = psutil.Process(proc.pid).children(recursive=True)

    if _killpg is not None and _sigkill is not None:
        with suppress(ProcessLookupError, PermissionError, OSError):
            _killpg(proc.pid, _sigkill)

    for child in descendants:
        with suppress(psutil.Error):
            child.kill()

    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()

    if _getpgid is not None:
        for pid in psutil.pids():
            with suppress(ProcessLookupError, PermissionError, psutil.Error):
                if (
                    _getpgid(pid) == proc.pid
                    and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
                ):
                    psutil.Process(pid).kill()

    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2.0)


class _PersistentPowerShell:
    def __init__(self, shell_cmd: tuple[str, ...]) -> None:
        self._shell_cmd = shell_cmd
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._job: WindowsJob | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_queue: queue.Queue[str | None] = queue.Queue()
        self._stdout_reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._spawn_env_keys: tuple[str, ...] = ()
        self._spawn_psmodulepath: str | None = None
        self._needs_spawn_env = False

    def _start(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_unlocked(force=True)
        spawn_env = _effective_env(None)
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
            "env": spawn_env,
        }
        suspended = False
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _CREATE_SUSPENDED
            )
            suspended = True
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [
                *self._shell_cmd,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_HOST_SCRIPT),
            ],
            **popen_kwargs,
        )
        job: WindowsJob | None = None
        if suspended:
            try:
                handle = getattr(proc, "_handle", None)
                if isinstance(handle, int):
                    with suppress(OSError):
                        job = WindowsJob(handle)
            finally:
                with suppress(psutil.Error):
                    psutil.Process(proc.pid).resume()

        self._proc = proc
        self._job = job
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._spawn_env_keys = tuple(spawn_env.keys())
        ps_mod_path = spawn_env.get("PSModulePath")
        if ps_mod_path is None and os.name == "nt":
            for key, value in spawn_env.items():
                if key.upper() == "PSMODULEPATH":
                    ps_mod_path = value
                    break
        self._spawn_psmodulepath = ps_mod_path
        self._needs_spawn_env = True

        stdout_queue: queue.Queue[str | None] = queue.Queue()
        stderr_queue: queue.Queue[str | None] = queue.Queue()
        self._stdout_queue = stdout_queue
        self._stderr_queue = stderr_queue

        assert proc.stdout is not None and proc.stderr is not None
        stdout_reader = threading.Thread(
            target=_pump_stream,
            args=(proc.stdout, stdout_queue),
            daemon=True,
        )
        stderr_reader = threading.Thread(
            target=_pump_stream,
            args=(proc.stderr, stderr_queue),
            daemon=True,
        )
        stdout_reader.start()
        stderr_reader.start()
        self._stdout_reader = stdout_reader
        self._stderr_reader = stderr_reader
        return proc

    def _close_unlocked(self, *, force: bool = False) -> None:
        proc = self._proc
        job = self._job
        stdout_reader = self._stdout_reader
        stderr_reader = self._stderr_reader
        self._proc = None
        self._job = None
        self._stdout_reader = None
        self._stderr_reader = None
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._needs_spawn_env = False
        if proc is None:
            if job is not None:
                with suppress(OSError):
                    job.close()
            return

        if proc.stdin is not None:
            with suppress(OSError):
                proc.stdin.close()

        if not force and proc.poll() is None:
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)

        if not force and proc.poll() is not None:
            brief_deadline = time.monotonic() + 0.2
            for reader in (stdout_reader, stderr_reader):
                if reader is not None and reader.is_alive():
                    reader.join(timeout=max(0.0, brief_deadline - time.monotonic()))

        readers_stuck = any(
            reader is not None and reader.is_alive()
            for reader in (stdout_reader, stderr_reader)
        )
        if (
            force
            or proc.poll() is None
            or readers_stuck
            or (job is not None and job.has_processes())
        ):
            _terminate_process_tree(proc, job)
        elif job is not None:
            with suppress(OSError):
                job.close()

        join_deadline = time.monotonic() + 2.0
        for reader in (stdout_reader, stderr_reader):
            if reader is not None and reader.is_alive():
                remaining = max(0.0, join_deadline - time.monotonic())
                reader.join(timeout=remaining)

        for stream, reader in (
            (proc.stdout, stdout_reader),
            (proc.stderr, stderr_reader),
        ):
            if stream is not None and (reader is None or not reader.is_alive()):
                with suppress(OSError):
                    stream.close()

    def close(self) -> None:
        with self._lock:
            self._close_unlocked(force=False)

    def _build_payload(
        self,
        req_id: str,
        script: Path,
        args: tuple[str, ...],
        effective_env: dict[str, str],
        cwd: Path | None,
    ) -> bytes:
        request: dict[str, Any] = {
            "id": req_id,
            "script": str(script),
            "args": list(args),
            "env": list(effective_env.items()),
            "cwd": str(cwd) if cwd is not None else "",
        }
        if self._needs_spawn_env:
            request["spawn_env_keys"] = list(self._spawn_env_keys)
            request["spawn_psmodulepath"] = self._spawn_psmodulepath
        return (json.dumps(request) + "\n").encode("utf-8")

    def _drain_stderr_eof(self, timeout: float) -> str:
        chunks = [self._stderr_buf]
        self._stderr_buf = ""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                chunk = self._stderr_queue.get(timeout=remaining)
            except queue.Empty:
                break
            if chunk is None:
                break
            chunks.append(chunk)
        return "".join(chunks).replace("\r\n", "\n")

    def _read_stderr_until(
        self, marker: str, deadline: float, cmd: list[str], timeout: float
    ) -> str:
        while True:
            marker_idx = self._stderr_buf.find(marker)
            if marker_idx != -1:
                raw_stderr = self._stderr_buf[:marker_idx]
                self._stderr_buf = _strip_single_newline(
                    self._stderr_buf[marker_idx + len(marker) :]
                )
                return raw_stderr.replace("\r\n", "\n")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._close_unlocked(force=True)
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                chunk = self._stderr_queue.get(timeout=remaining)
            except queue.Empty as exc:
                self._close_unlocked(force=True)
                raise subprocess.TimeoutExpired(cmd, timeout) from exc
            if chunk is None:
                raw_stderr = self._stderr_buf
                self._stderr_buf = ""
                return raw_stderr.replace("\r\n", "\n")
            self._stderr_buf += chunk

    def run_file(
        self,
        script: Path,
        *args: str,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            *self._shell_cmd,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ]
        effective_env = _effective_env(env)
        req_id = uuid.uuid4().hex
        frame_begin = f"{_FRAME_BEGIN_PREFIX}{req_id}{_FRAME_SUFFIX}"
        frame_end = f"{_FRAME_END_PREFIX}{req_id}{_FRAME_SUFFIX}"
        stderr_end = f"{_STDERR_END_PREFIX}{req_id}{_FRAME_SUFFIX}"

        with self._lock:
            try:
                proc = self._start()
                assert proc.stdin is not None
                payload = self._build_payload(req_id, script, args, effective_env, cwd)
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except OSError:
                    # Worker exited between calls; restart once and retry.
                    self._close_unlocked(force=True)
                    proc = self._start()
                    assert proc.stdin is not None
                    payload = self._build_payload(
                        req_id, script, args, effective_env, cwd
                    )
                    proc.stdin.write(payload)
                    proc.stdin.flush()

                deadline = time.monotonic() + timeout
                data: dict[str, Any] | None = None
                raw_stdout = ""
                while True:
                    begin_idx = self._stdout_buf.find(frame_begin)
                    if begin_idx != -1:
                        payload_start = begin_idx + len(frame_begin)
                        end_idx = self._stdout_buf.find(frame_end, payload_start)
                        if end_idx != -1:
                            raw_stdout = self._stdout_buf[:begin_idx].replace(
                                "\r\n", "\n"
                            )
                            raw_json = self._stdout_buf[payload_start:end_idx]
                            self._stdout_buf = _strip_single_newline(
                                self._stdout_buf[end_idx + len(frame_end) :]
                            )
                            try:
                                parsed: Any = json.loads(raw_json)
                            except json.JSONDecodeError as exc:
                                self._close_unlocked(force=True)
                                raise RuntimeError(
                                    f"Corrupted PowerShell host JSON frame: {raw_json!r}"
                                ) from exc
                            if (
                                not isinstance(parsed, dict)
                                or parsed.get("id") != req_id
                            ):
                                self._close_unlocked(force=True)
                                raise RuntimeError(
                                    f"Mismatched PowerShell host response id: expected {req_id!r}"
                                )
                            self._needs_spawn_env = False
                            data = parsed
                            break

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._close_unlocked(force=True)
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    try:
                        chunk = self._stdout_queue.get(timeout=remaining)
                    except queue.Empty as exc:
                        self._close_unlocked(force=True)
                        raise subprocess.TimeoutExpired(cmd, timeout) from exc

                    if chunk is None:
                        raw_stdout = self._stdout_buf.replace("\r\n", "\n")
                        self._stdout_buf = ""
                        raw_stderr = self._drain_stderr_eof(
                            min(2.0, max(0.2, deadline - time.monotonic()))
                        )
                        rc: int | None = proc.poll()
                        if rc is None:
                            with suppress(subprocess.TimeoutExpired):
                                rc = proc.wait(timeout=2.0)
                        self._close_unlocked(force=True)
                        return subprocess.CompletedProcess(
                            cmd,
                            1 if rc is None else rc,
                            stdout=raw_stdout,
                            stderr=raw_stderr,
                        )
                    self._stdout_buf += chunk

                raw_stderr = self._read_stderr_until(stderr_end, deadline, cmd, timeout)
            except BaseException:
                self._close_unlocked(force=True)
                raise

        assert data is not None
        return subprocess.CompletedProcess(
            cmd,
            int(data["returncode"]),
            stdout=raw_stdout + str(data.get("stdout", "")),
            stderr=raw_stderr + str(data.get("stderr", "")),
        )


_SESSIONS: dict[tuple[str, ...], _PersistentPowerShell] = {}
_SESSIONS_LOCK = threading.Lock()


def close_powershell_sessions() -> None:
    """Close all active persistent PowerShell worker sessions."""
    with _SESSIONS_LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for session in sessions:
        session.close()


atexit.register(close_powershell_sessions)


def run_powershell_file(
    shell: str | os.PathLike[str],
    script: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 30.0,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``script`` inside a reusable PowerShell worker for ``shell``."""
    shell_cmd = _normalize_shell_command(shell)
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(shell_cmd)
        if session is None:
            session = _PersistentPowerShell(shell_cmd)
            _SESSIONS[shell_cmd] = session
    result = session.run_file(script, *args, env=env, cwd=cwd, timeout=timeout)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            result.args,
            output=result.stdout,
            stderr=result.stderr,
        )
    return result
