"""Persistent PowerShell session helper for script tests.

Amortizes .NET / PowerShell process startup across invocations while executing
each ``.ps1`` script inside a fresh ``[PowerShell]::Create()`` invocation with
synchronized process environment variables, isolated console writers, and
per-request framed JSON responses.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_HOST_SCRIPT = Path(__file__).resolve().parent / "powershell" / "persistent_host.ps1"
_FRAME_BEGIN_PREFIX = "__WGSE_PS_FRAME_BEGIN_"
_FRAME_END_PREFIX = "__WGSE_PS_FRAME_END_"
_FRAME_SUFFIX = "__"


def _effective_env(overrides: dict[str, str] | None) -> dict[str, str]:
    """Return the full process environment overlaid with explicit overrides."""
    merged = dict(os.environ)
    merged["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
    if not overrides:
        return merged
    if os.name == "nt":
        by_upper = {k.upper(): k for k in merged}
        for key, value in overrides.items():
            existing = by_upper.get(key.upper())
            if existing is not None and existing != key:
                del merged[existing]
            merged[key] = value
            by_upper[key.upper()] = key
    else:
        merged.update(overrides)
    return merged


class _PersistentPowerShell:
    def __init__(self, shell: str) -> None:
        self._shell = shell
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._spawn_env_keys: tuple[str, ...] = ()
        self._spawn_psmodulepath: str | None = None
        self._needs_spawn_env = False

    def _start(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_unlocked()
        spawn_env = _effective_env(None)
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
            env=spawn_env,
        )
        self._proc = proc
        self._spawn_env_keys = tuple(spawn_env.keys())
        ps_mod_path = spawn_env.get("PSModulePath")
        if ps_mod_path is None and os.name == "nt":
            for key, value in spawn_env.items():
                if key.upper() == "PSMODULEPATH":
                    ps_mod_path = value
                    break
        self._spawn_psmodulepath = ps_mod_path
        self._needs_spawn_env = True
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
        self._needs_spawn_env = False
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

    def _build_payload(
        self,
        req_id: str,
        script: Path,
        args: tuple[str, ...],
        effective_env: dict[str, str],
        cwd: Path | None,
    ) -> str:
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
        return json.dumps(request)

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
        effective_env = _effective_env(env)
        req_id = uuid.uuid4().hex
        frame_begin = f"{_FRAME_BEGIN_PREFIX}{req_id}{_FRAME_SUFFIX}"
        frame_end = f"{_FRAME_END_PREFIX}{req_id}{_FRAME_SUFFIX}"

        with self._lock:
            proc = self._start()
            assert proc.stdin is not None
            payload = self._build_payload(req_id, script, args, effective_env, cwd)
            try:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
            except OSError:
                # Worker exited between calls; restart once and retry.
                self._close_unlocked()
                proc = self._start()
                assert proc.stdin is not None
                payload = self._build_payload(req_id, script, args, effective_env, cwd)
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()

            deadline = time.monotonic() + timeout
            stray_chunks: list[str] = []
            data: dict[str, Any] | None = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._close_unlocked()
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    line = self._responses.get(timeout=remaining)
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
                    rc = (
                        proc.wait(timeout=5) if proc.poll() is None else proc.returncode
                    )
                    self._close_unlocked()
                    return subprocess.CompletedProcess(
                        cmd,
                        rc if rc else 1,
                        stdout="".join(stray_chunks),
                        stderr=stderr,
                    )

                begin_idx = line.find(frame_begin)
                if begin_idx == -1:
                    stray_chunks.append(line)
                    continue
                end_idx = line.find(frame_end, begin_idx + len(frame_begin))
                if end_idx == -1:
                    self._close_unlocked()
                    raise RuntimeError(f"Malformed PowerShell host frame: {line!r}")
                if begin_idx > 0:
                    stray_chunks.append(line[:begin_idx])
                trailing = line[end_idx + len(frame_end) :]
                if trailing not in ("", "\n", "\r\n"):
                    stray_chunks.append(trailing)
                raw_json = line[begin_idx + len(frame_begin) : end_idx]
                try:
                    parsed: Any = json.loads(raw_json)
                except json.JSONDecodeError as exc:
                    self._close_unlocked()
                    raise RuntimeError(
                        f"Corrupted PowerShell host JSON frame: {raw_json!r}"
                    ) from exc
                if not isinstance(parsed, dict) or parsed.get("id") != req_id:
                    self._close_unlocked()
                    raise RuntimeError(
                        f"Mismatched PowerShell host response id: expected {req_id!r}"
                    )
                self._needs_spawn_env = False
                data = parsed
                break

        assert data is not None
        return subprocess.CompletedProcess(
            cmd,
            int(data["returncode"]),
            stdout="".join(stray_chunks) + str(data.get("stdout", "")),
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
