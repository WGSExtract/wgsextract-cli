"""Loopback HTTP fixtures and MCP clients backed by the native ``wgsextractd`` daemon."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import pytest

from tests.cli_helpers import get_cli_command
from tests.server_preflight_client import TOKEN as TOKEN
from tests.server_preflight_client import _WorkerHarnessClient as _WorkerHarnessClient
from tests.server_preflight_client import serve_preflight as serve_preflight
from tests.server_preflight_helpers import (
    DAEMON_DIR as DAEMON_DIR,
)
from tests.server_preflight_helpers import (
    ROOT as ROOT,
)
from tests.server_preflight_helpers import (
    ensure_wgsextractd_binary as ensure_wgsextractd_binary,
)
from tests.server_preflight_helpers import (
    estimate_adapter as estimate_adapter,
)
from tests.server_preflight_helpers import (
    review_download_plan as review_download_plan,
)
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.config import explicit_config_path
from wgsextract_cli.core.users_workspace import users_workspace
from wgsextract_cli.server import (
    job_origin as job_origin,
)
from wgsextract_cli.server import (
    job_paths as job_paths,
)
from wgsextract_cli.server import (
    online_only_approval as online_only_approval,
)
from wgsextract_cli.server import (
    path_guard as path_guard,
)
from wgsextract_cli.server import (
    plan_helper as plan_helper,
)

FAKE_DIR = ROOT / "out" / "fake_30x"
# ``wgsextractd`` spawns ``python -m wgsextract_cli.server.worker`` for native-daemon
# jobs (daemon/cmd/wgsextractd/main.go); keep this literal reference so static test
# selection runs native-daemon tests when ``server/worker.py`` changes.
_DAEMON_WORKER_MODULE = "wgsextract_cli.server.worker"


class Client:
    def __init__(self, url: str) -> None:
        self.url = url + "/v1"

    def request(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        token: str | None = TOKEN,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.status, _decode(response)
        except urllib.error.HTTPError as e:
            return e.code, _decode(e)

    def events(self, job_id: str) -> list[dict[str, Any]]:
        """A job's server-sent events, read until the stream ends."""
        request = urllib.request.Request(f"{self.url}/jobs/{job_id}/events")
        request.add_header("Authorization", f"Bearer {TOKEN}")
        with urllib.request.urlopen(request, timeout=300) as response:
            assert response.headers["Content-Type"].startswith("text/event-stream")
            text = response.read().decode()
        return [
            json.loads(line.removeprefix("data: "))
            for line in text.splitlines()
            if line.startswith("data: ")
        ]


def _decode(response: Any) -> Any:
    text = response.read().decode()
    content_type = response.headers.get("Content-Type") or ""
    if content_type.startswith("application/json"):
        return json.loads(text)
    return text


@pytest.fixture
def work(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    return work


@contextlib.contextmanager
def _serve(
    tmp_path: Path,
    roots: Sequence[Path],
    max_jobs: int = 1,
    *,
    max_downloads: int = 3,
    history_min_jobs: int | None = None,
    history_max_bytes: int | None = None,
    worker_command: Sequence[str] | None = None,
    in_process: bool = False,
    network: str | None = None,
    allow_large_download: bool = False,
    allow_destructive: bool = False,
    allow_reference_removal: bool = False,
    browse_roots: Sequence[Path] | None = None,
    mygenomes_root: Path | None = None,
    viewer_files: bool = False,
    card: bool | None = None,
    stderr_path: Path | None = None,
) -> Iterator[Any]:
    if worker_command is not None or in_process:
        with serve_preflight(
            tmp_path,
            roots,
            worker_command=worker_command,
            in_process=in_process,
            network=network,
            allow_large_download=allow_large_download,
            allow_destructive=allow_destructive,
            mygenomes_root=mygenomes_root,
        ) as harness:
            yield harness
        return
    del allow_large_download
    assert _DAEMON_WORKER_MODULE
    binary = ensure_wgsextractd_binary()
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    port_file = state / "backend.port"
    if port_file.exists():
        port_file.unlink()

    cmd = serve_cmd.build_go_daemon_command(
        binary,
        host="127.0.0.1",
        port=0,
        jobs_dir=state / "jobs",
        library_registry=state / "library.json",
        config_path=explicit_config_path(),
        allowed_roots=list(roots),
        browse_roots=list(browse_roots or ()),
        python_executable=sys.executable,
        mygenomes_root=mygenomes_root,
        workspace_dir=users_workspace(),
        max_jobs=max_jobs,
        max_downloads=max_downloads,
        history_min_jobs=history_min_jobs,
        history_max_bytes=history_max_bytes,
        allow_destructive=allow_destructive,
        allow_reference_removal=allow_reference_removal,
        network=network,
        viewer_files=viewer_files,
        card=card,
    )
    with (
        tempfile.TemporaryFile() if stderr_path is None else stderr_path.open("w+b")
    ) as stderr_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
            env={
                **os.environ,
                "GFC_API_TOKEN": TOKEN,
                "GFC_PORT_FILE": str(port_file),
            },
        )
        try:
            deadline = time.monotonic() + 15.0
            bound_port: int | None = None
            while time.monotonic() < deadline:
                rc = proc.poll()
                if rc is not None:
                    stderr_file.seek(0)
                    stderr = stderr_file.read().decode("utf-8", "replace")
                    raise RuntimeError(
                        f"wgsextractd exited during startup (status {rc}): {stderr}"
                    )
                with contextlib.suppress(OSError, ValueError):
                    parsed = int(port_file.read_text(encoding="utf-8").strip())
                    if 0 < parsed <= 65535:
                        bound_port = parsed
                        break
                time.sleep(0.015)
            if bound_port is None:
                raise TimeoutError("Timed out waiting for wgsextractd port file.")
            yield Client(f"http://127.0.0.1:{bound_port}")
        finally:
            serve_cmd._terminate_process(proc)


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work, FAKE_DIR]) as client:
        yield client


def _inventory(client: Client, *, including_unlisted: bool = False) -> dict[str, Any]:
    suffix = "?include_unlisted=1" if including_unlisted else ""
    status, body = client.request("GET", f"/library{suffix}")
    assert status == 200, body
    return body


def _choice(client: Client, root: str, name: str) -> dict[str, str]:
    status, listing = client.request("GET", f"/browse?root={quote(root, safe='')}")
    assert status == 200, listing
    entry = next(item for item in listing["entries"] if item["name"] == name)
    return {
        "root": root,
        "path": entry["path"],
        "file_version": entry["file_version"],
    }


class Mcp:
    """A ``wgsextract serve --mcp`` subprocess over streamable HTTP."""

    def __init__(self, *args: str) -> None:
        binary = ensure_wgsextractd_binary()
        path_entries = [str(binary.parent)]
        if existing_path := os.environ.get("PATH"):
            path_entries.append(existing_path)
        env = {**os.environ, "PATH": os.pathsep.join(path_entries)}
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if sys.platform == "win32"
            else 0
        )
        self.proc = subprocess.Popen(
            [
                *get_cli_command(),
                "serve",
                "--mcp",
                "--port",
                "0",
                "--ready-json",
                *args,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            creationflags=creationflags,
        )
        try:
            assert self.proc.stdout is not None
            ready_line = self.proc.stdout.readline()
            if not ready_line:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(
                    f"wgsextract serve --mcp exited early (rc={self.proc.poll()}): {stderr}"
                )
            info = json.loads(ready_line)
            self.url: str = info["url"]
            self.token: str = info["token"]
            self.session_id: str | None = None
            self.next_id = 0
            reply = self.request(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            )
            assert "result" in reply
            self.send({"method": "notifications/initialized"})
        except BaseException:
            try:
                serve_cmd._terminate_process(self.proc)
            finally:
                for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                    if stream is not None:
                        stream.close()
            raise

    def _post(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        parsed = urlsplit(self.url)
        conn = http.client.HTTPConnection(
            parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=300
        )
        try:
            raw = json.dumps({"jsonrpc": "2.0", **payload}).encode("utf-8")
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Content-Length": str(len(raw)),
            }
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            conn.request("POST", parsed.path or "/mcp", body=raw, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            sid = resp.getheader("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            decoded = json.loads(body.decode("utf-8")) if body else {}
            return resp.status, decoded
        finally:
            conn.close()

    def send(self, message: dict[str, Any]) -> None:
        self._post(message)

    def request(self, method: str, params: Any = None) -> dict[str, Any]:
        self.next_id += 1
        payload: dict[str, Any] = {"id": self.next_id, "method": method}
        if params is not None:
            payload["params"] = params
        _status, reply = self._post(payload)
        return reply

    def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        return reply.get("result") or reply

    def close(self) -> int:
        if self.session_id:
            with contextlib.suppress(OSError):
                parsed = urlsplit(self.url)
                conn = http.client.HTTPConnection(
                    parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5
                )
                try:
                    conn.request(
                        "DELETE",
                        parsed.path or "/mcp",
                        headers={
                            "Authorization": f"Bearer {self.token}",
                            "Mcp-Session-Id": self.session_id,
                        },
                    )
                    conn.getresponse().read()
                finally:
                    conn.close()
        if self.proc.poll() is None:
            if sys.platform == "win32":
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                self.proc.send_signal(signal.SIGTERM)
        rc = self.proc.wait(timeout=15)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()
        return rc
