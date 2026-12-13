"""Loopback HTTP fixtures and MCP clients backed by the native ``wgsextractd`` daemon."""

from __future__ import annotations

import atexit
import contextlib
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from tests.smoke_utils import get_cli_command
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.server import (
    analysis_downloads,
    job_origin,
    job_paths,
    job_rerun_plan,
    online_only_approval,
    operations,
    plan_helper,
    reference_resources,
)

ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = ROOT / "daemon"
FAKE_DIR = ROOT / "out" / "fake_30x"
# Must satisfy wgsextractd's >=32-char URL-safe GFC_API_TOKEN requirement.
TOKEN = "test-token-wgsextractd-0000000000000000"

_GO_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "XDG_CACHE_HOME",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
)
_HOST_GO_ENV: dict[str, str | None] = {key: os.environ.get(key) for key in _GO_ENV_KEYS}
_CACHED_DAEMON: Path | None = None
_TEMP_DAEMON_DIR: Path | None = None


def ensure_wgsextractd_binary() -> Path:
    """Return a usable ``wgsextractd`` binary, compiling once per test process if needed."""
    global _CACHED_DAEMON, _TEMP_DAEMON_DIR
    if _CACHED_DAEMON is not None and _CACHED_DAEMON.is_file():
        return _CACHED_DAEMON

    for env_key in ("WGSE_DAEMON_BIN", "WGSEXTRACTD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            candidate = Path(raw)
            if not candidate.is_file():
                pytest.fail(f"{env_key}={raw!r} is not a file")
            _CACHED_DAEMON = candidate
            return candidate

    found = serve_cmd.find_wgsextractd()
    if found is not None:
        _CACHED_DAEMON = found
        return found

    go_bin = shutil.which("go")
    if not go_bin or not (DAEMON_DIR / "go.mod").is_file():
        pytest.skip("Go toolchain unavailable and WGSE_DAEMON_BIN is not set")

    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    tmp_dir = Path(tempfile.mkdtemp(prefix="wgsextractd-test-bin-"))
    _TEMP_DAEMON_DIR = tmp_dir
    atexit.register(lambda d=tmp_dir: shutil.rmtree(d, ignore_errors=True))
    dest = tmp_dir / binary_name

    build_env = {**os.environ, "CGO_ENABLED": "0", "GOPROXY": "off"}
    for key, value in _HOST_GO_ENV.items():
        if value is None:
            build_env.pop(key, None)
        else:
            build_env[key] = value

    result = subprocess.run(
        [go_bin, "build", "-o", str(dest), "./cmd/wgsextractd"],
        cwd=DAEMON_DIR,
        env=build_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode == 0 and dest.is_file():
        _CACHED_DAEMON = dest
        return dest
    stderr = result.stderr.strip()
    if "disabled by GOPROXY=off" in stderr or "toolchain not available" in stderr:
        pytest.skip(f"Go toolchain or module cache is not prepared offline: {stderr}")
    pytest.fail(
        f"go build ./cmd/wgsextractd failed (exit {result.returncode}):\n{stderr}"
    )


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


class _WorkerHarnessClient:
    """In-process ``plan_helper`` + custom ``worker_command`` client for tests that
    monkeypatch ``os.stat`` (simulated cloud-offline files) in the pytest process."""

    def __init__(
        self,
        roots: Sequence[Path],
        worker_command: Sequence[str],
        *,
        state_dir: Path | None = None,
        network: str | None = None,
        allow_large_download: bool = False,
        allow_destructive: bool = False,
        mygenomes_root: Path | None = None,
    ) -> None:
        self.url = "http://127.0.0.1/v1"
        self._roots = [str(r) for r in roots]
        self._worker_command = list(worker_command)
        self._state_dir = state_dir
        self._network = network
        self._allow_large_download = allow_large_download
        self._allow_destructive = allow_destructive
        self._mygenomes_root = str(mygenomes_root) if mygenomes_root else None
        self._jobs: dict[str, dict[str, Any]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._done: dict[str, threading.Event] = {}
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._cancelled: set[str] = set()
        self._queue: deque[tuple[str, str]] = deque()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._closed = False
        self._running_id: str | None = None
        self._seq = 0
        self._dispatcher = threading.Thread(target=self._dispatch_loop, daemon=True)
        self._dispatcher.start()
        if state_dir is not None:
            jobs_dir = state_dir / "jobs"
            if jobs_dir.is_dir():
                for rec_file in sorted(jobs_dir.glob("*.json")):
                    with contextlib.suppress(OSError, ValueError):
                        data = json.loads(rec_file.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and isinstance(data.get("id"), str):
                            self._jobs[data["id"]] = data
                            done = threading.Event()
                            done.set()
                            self._done[data["id"]] = done

    def close(self) -> None:
        with self._cond:
            self._closed = True
            while self._queue:
                qid, _ = self._queue.popleft()
                self._cancelled.add(qid)
                self._jobs[qid]["status"] = "cancelled"
                self._done[qid].set()
            procs = list(self._procs.values())
            self._cond.notify_all()
        for proc in procs:
            # Terminate the child BEFORE touching stdin so a blocked writer on a full pipe
            # unblocks cleanly instead of hanging in proc.stdin.close().
            with contextlib.suppress(OSError):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
        self._dispatcher.join(timeout=10)

    def events(self, job_id: str) -> list[dict[str, Any]]:
        done = self._done.get(job_id)
        if done is not None:
            done.wait(timeout=120)
        with self._lock:
            return list(self._events.get(job_id, ()))

    def _dispatch_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait()
                if self._closed:
                    while self._queue:
                        qid, _ = self._queue.popleft()
                        self._cancelled.add(qid)
                        self._jobs[qid]["status"] = "cancelled"
                        self._done[qid].set()
                    return
                job_id, worker_req = self._queue.popleft()
                if job_id in self._cancelled:
                    self._jobs[job_id]["status"] = "cancelled"
                    self._done[job_id].set()
                    continue
                self._running_id = job_id
                self._jobs[job_id]["status"] = "running"
            try:
                self._run_worker(job_id, worker_req)
            finally:
                with self._cond:
                    self._running_id = None
                    self._cond.notify_all()

    def _run_worker(self, job_id: str, worker_req: str) -> None:
        proc: subprocess.Popen[str] | None = None
        result_doc: dict[str, Any] | None = None
        error_doc: dict[str, Any] | None = None
        malformed_terminal = False
        events: list[dict[str, Any]] = []
        returncode: int | None = None
        launch_error: Exception | None = None
        try:
            with self._lock:
                if self._closed or job_id in self._cancelled:
                    return
                proc = subprocess.Popen(
                    self._worker_command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                )
                self._procs[job_id] = proc
            assert proc.stdin is not None and proc.stdout is not None
            # Perform potentially blocking pipe I/O outside self._lock so DELETE / close() can never deadlock.
            with contextlib.suppress(OSError, ValueError):
                proc.stdin.write(worker_req + "\n")
                proc.stdin.flush()
            for line in proc.stdout:
                with contextlib.suppress(ValueError):
                    msg = json.loads(line)
                    if isinstance(msg, dict):
                        events.append(msg)
                        if msg.get("event") == "result":
                            raw_res = msg.get("result")
                            if isinstance(raw_res, dict):
                                result_doc = raw_res
                            else:
                                malformed_terminal = True
                        elif msg.get("event") == "error":
                            raw_err = msg.get("error")
                            if isinstance(raw_err, dict):
                                error_doc = raw_err
                            else:
                                malformed_terminal = True
            with contextlib.suppress(OSError, ValueError):
                if proc.stdin is not None:
                    proc.stdin.close()
            proc.wait(timeout=120)
            returncode = proc.returncode
        except Exception as exc:
            launch_error = exc
        finally:
            try:
                if proc is not None:
                    with contextlib.suppress(OSError):
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)
                    if returncode is None:
                        returncode = proc.returncode
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            with contextlib.suppress(OSError):
                                stream.close()
                with self._lock:
                    self._procs.pop(job_id, None)
                    cancelled = job_id in self._cancelled or self._closed
                    job = self._jobs[job_id]
                    result_ok = not malformed_terminal and (
                        not isinstance(result_doc, dict)
                        or result_doc.get("status") == "ok"
                    )
                    succeeded = (
                        not cancelled
                        and not malformed_terminal
                        and launch_error is None
                        and returncode == 0
                        and error_doc is None
                        and result_ok
                    )
                    job["status"] = (
                        "cancelled"
                        if cancelled
                        else ("succeeded" if succeeded else "failed")
                    )
                    if returncode is not None:
                        job["exit_code"] = returncode
                    if isinstance(result_doc, dict):
                        job["result"] = result_doc
                    if isinstance(error_doc, dict):
                        job["error"] = error_doc
                        if not isinstance(result_doc, dict):
                            job["result"] = {"status": "error", "error": error_doc}
                    elif malformed_terminal and not cancelled:
                        err_obj = {
                            "code": "internal",
                            "message": "Worker emitted malformed terminal payload.",
                        }
                        job["error"] = err_obj
                        job["result"] = {"status": "error", "error": err_obj}
                    elif launch_error is not None and not cancelled:
                        err_obj = {"code": "internal", "message": str(launch_error)}
                        job["error"] = err_obj
                        job["result"] = {"status": "error", "error": err_obj}
                    elif (
                        not succeeded
                        and isinstance(result_doc, dict)
                        and result_doc.get("error")
                    ):
                        job["error"] = result_doc["error"]
                    self._events[job_id] = events
            finally:
                with self._lock:
                    self._procs.pop(job_id, None)
                    if self._jobs[job_id].get("status") in {"queued", "running"}:
                        self._jobs[job_id]["status"] = "failed"
                self._done[job_id].set()

    def _ctx(self) -> dict[str, Any]:
        return {
            "allowed": self._roots,
            "allow_destructive": self._allow_destructive,
            "catalog_root": self._mygenomes_root,
            "network": self._network,
            "allow_large_download": self._allow_large_download,
        }

    @staticmethod
    def _error_reply(err: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        out: dict[str, Any] = {
            "error": {"code": err["code"], "message": err["message"]}
        }
        if "online_only" in err:
            out["online_only"] = err["online_only"]
        return int(err["status"]), out

    @staticmethod
    def _qflag(query: dict[str, list[str]], name: str) -> bool:
        return query.get(name, ["0"])[-1].lower() in ("1", "true", "yes")

    @staticmethod
    def _check_online_only(
        sub: dict[str, Any], *, allow_online: bool, digest: str | None
    ) -> tuple[int, dict[str, Any]] | None:
        online_keys = tuple(sub.get("online_only_keys") or ())
        ref_keys = tuple(sub.get("unconfirmed_reference_keys") or ())
        online_files = tuple(sub.get("online_only_files") or ())
        unconfirmed_refs = tuple(sub.get("unconfirmed_references") or ())
        unconfirmed_anns = set(sub.get("unconfirmed_annotations") or ())
        expected_digest = sub.get("online_only_digest") or ""
        if not (online_keys or ref_keys):
            return None
        if allow_online and digest == expected_digest:
            return None
        refused = online_only_approval.OnlineOnlyRefused(
            [Path(name) for name in online_files],
            [Path(name) for name in unconfirmed_refs],
            changed=allow_online and digest is not None,
            unconfirmed_annotations={Path(name) for name in unconfirmed_anns},
        )
        payload = dict(refused.to_dict())
        payload["online_only"] = {
            "files": list(online_files),
            "references": list(unconfirmed_refs),
            "digest": expected_digest,
        }
        return 409, payload

    def request(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        token: str | None = TOKEN,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        if token is None or token != TOKEN:
            return 401, {"error": {"code": "unauthorized", "message": "Unauthorized."}}
        parsed = urlsplit(path)
        route = parsed.path
        query = parse_qs(parsed.query)
        req_headers = {k.lower(): v for k, v in (headers or {}).items()}
        if method == "POST" and route == "/estimate":
            assert isinstance(body, dict)
            est_origin = None
            if req_headers.get("x-wgse-origin"):
                try:
                    est_origin = job_origin.submitted_origin(
                        req_headers.get("x-wgse-origin"),
                        local=True,
                        op=str(body.get("op") or ""),
                    )
                except operations.RequestError as err:
                    return err.status, {
                        "error": {"code": err.code, "message": str(err)}
                    }
            reply = plan_helper.handle_request(
                {
                    "action": "estimate",
                    "op": body.get("op"),
                    "params": body.get("params") or {},
                    "job_id": req_headers.get("x-wgse-job-id"),
                    "origin": est_origin,
                    "check_dependencies": self._qflag(query, "check_dependencies"),
                    "caller_checks": self._qflag(query, "caller_checks"),
                    "context": self._ctx(),
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            return 200, reply["data"]

        if method == "POST" and route.startswith("/ops/"):
            op_name = route.removeprefix("/ops/")
            allow_online = self._qflag(query, "allow_online_only")
            digest = query.get(online_only_approval.QUERY, [None])[-1]
            op_origin = None
            if req_headers.get("x-wgse-origin"):
                try:
                    op_origin = job_origin.submitted_origin(
                        req_headers.get("x-wgse-origin"),
                        local=True,
                        op=op_name,
                    )
                except operations.RequestError as err:
                    return err.status, {
                        "error": {"code": err.code, "message": str(err)}
                    }
            reply = plan_helper.handle_request(
                {
                    "action": "prepare",
                    "op": op_name,
                    "params": body if isinstance(body, dict) else {},
                    "job_id": req_headers.get("x-wgse-job-id"),
                    "origin": op_origin,
                    "allow_online_only": allow_online,
                    "context": self._ctx(),
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            return self._admit_and_run(
                op_name,
                reply["data"],
                allow_online=allow_online,
                digest=digest,
                wait="wait" in query,
                job_id=req_headers.get("x-wgse-job-id"),
                approved_download_plan=req_headers.get("x-wgse-download-plan"),
                origin=op_origin,
            )

        if method == "POST" and route == "/downloads":
            if parsed.query:
                return 400, {
                    "error": {
                        "code": "usage",
                        "message": "Select a catalog reference, public resource or example.",
                    }
                }
            is_launch = isinstance(body, dict) and "plan" in body
            job_id = req_headers.get("x-wgse-job-id")
            if is_launch:
                if not job_id:
                    return 400, {
                        "error": {
                            "code": "usage",
                            "message": "Select a catalog reference, public resource or example.",
                        }
                    }
                try:
                    job_paths.require_uuid4(job_id)
                except operations.RequestError as err:
                    return err.status, {
                        "error": {"code": err.code, "message": str(err)}
                    }
                if job_id in self._jobs:
                    return 409, {
                        "error": {
                            "code": "job_id_in_use",
                            "message": "Job ID is already in use.",
                        }
                    }
            origin_obj = None
            if (
                isinstance(body, dict)
                and body.get("kind") == "analysis"
                and isinstance(body.get("id"), str)
            ):
                try:
                    origin_obj = job_origin.submitted_origin(
                        req_headers.get("x-wgse-origin"),
                        local=True,
                        op=body["id"],
                    )
                except operations.RequestError as err:
                    return err.status, {
                        "error": {"code": err.code, "message": str(err)}
                    }
            reply = plan_helper.handle_request(
                {
                    "action": "prepare_public_download",
                    "body": body,
                    "context": {**self._ctx(), "config_path": str(get_config_path())},
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            data = reply["data"]
            if data.get("review"):
                return 200, data["plan"]
            sub = data["submission"]
            st, job = self._admit_and_run(
                sub["op"],
                sub,
                allow_online=False,
                digest=None,
                wait=False,
                job_id=job_id,
                approved_download_plan=sub.get("approved_download_plan"),
                origin=origin_obj,
            )
            return st, job

        if method == "POST" and route == "/jobs/analysis-batch":
            allow_online = self._qflag(query, "allow_online_only")
            digest = query.get(online_only_approval.QUERY, [None])[-1]
            reply = plan_helper.handle_request(
                {
                    "action": "prepare_analysis_batch",
                    "body": body,
                    "allow_online_only": allow_online,
                    "context": self._ctx(),
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            data = reply["data"]
            refusal = self._check_online_only(
                data, allow_online=allow_online, digest=digest
            )
            if refusal is not None:
                return refusal
            ids: list[str] = []
            for member in data["members"]:
                st, job = self._admit_and_run(
                    member["op"],
                    member,
                    allow_online=allow_online,
                    digest=member.get("online_only_digest") or "",
                    wait=False,
                    job_id=member.get("id"),
                )
                if st >= 400:
                    return st, job
                ids.append(job["id"])
            return 202, {"ids": ids}

        if (
            method == "POST"
            and route.startswith("/jobs/")
            and route.endswith("/alternate-output")
        ):
            orig_id = route.removeprefix("/jobs/").removesuffix("/alternate-output")
            orig = self._jobs.get(orig_id)
            if orig is None:
                return 404, {"error": {"code": "not_found", "message": "Unknown job."}}
            allow_online = self._qflag(query, "allow_online_only")
            digest = query.get(online_only_approval.QUERY, [None])[-1]
            outdir = body.get("outdir") if isinstance(body, dict) else None
            reply = plan_helper.handle_request(
                {
                    "action": "prepare_alternate_output",
                    "job": orig,
                    "outdir": outdir,
                    "check": self._qflag(query, "check"),
                    "allow_online_only": allow_online,
                    "context": self._ctx(),
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            data = reply["data"]
            if data.get("check"):
                return 200, data["estimate"]
            return self._admit_and_run(
                orig["op"],
                data["submission"],
                allow_online=allow_online,
                digest=digest,
                wait=False,
                rerun_of=orig_id,
                job_id=req_headers.get("x-wgse-job-id"),
            )

        if method == "GET" and route.startswith("/jobs/") and route.endswith("/rerun"):
            orig_id = route.removeprefix("/jobs/").removesuffix("/rerun")
            orig = self._jobs.get(orig_id)
            if orig is None:
                return 404, {"error": {"code": "not_found", "message": "Unknown job."}}
            allow_online = self._qflag(query, "allow_online_only")
            digest = query.get(online_only_approval.QUERY, [None])[-1]
            reply = plan_helper.handle_request(
                {
                    "action": "describe_rerun",
                    "job": orig,
                    "review": self._qflag(query, "download")
                    or self._qflag(query, "review"),
                    "allow_online_only": allow_online,
                    "online_only_digest": digest,
                    "context": self._ctx(),
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            return 200, reply["data"]

        if method == "POST" and route.startswith("/jobs/") and route.endswith("/rerun"):
            orig_id = route.removeprefix("/jobs/").removesuffix("/rerun")
            orig = self._jobs.get(orig_id)
            if orig is None:
                return 404, {"error": {"code": "not_found", "message": "Unknown job."}}
            allow_online = self._qflag(query, "allow_online_only")
            digest = query.get(online_only_approval.QUERY, [None])[-1]
            reply = plan_helper.handle_request(
                {
                    "action": "prepare_rerun",
                    "job": orig,
                    "offline": self._qflag(query, "offline"),
                    "resume": self._qflag(query, "resume"),
                    "download": self._qflag(query, "download"),
                    "network": query.get("network", [None])[-1],
                    "allow_large_download": self._qflag(query, "allow_large_download"),
                    "plan": query.get("plan", [None])[-1],
                    "allow_online_only": allow_online,
                    "online_only_digest": digest,
                    "context": self._ctx(),
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            return self._admit_and_run(
                orig["op"],
                reply["data"],
                allow_online=allow_online,
                digest=digest,
                wait=False,
                rerun_of=orig_id,
                job_id=req_headers.get("x-wgse-job-id"),
            )

        if method == "GET" and route == "/jobs":
            with self._lock:
                return 200, {"jobs": [dict(j) for j in self._jobs.values()]}

        if method == "GET" and route.startswith("/jobs/"):
            job_id = route.removeprefix("/jobs/")
            done = self._done.get(job_id)
            if done is not None and "wait" in query:
                try:
                    timeout_s = float(query["wait"][-1])
                except ValueError:
                    timeout_s = 10.0
                done.wait(timeout=max(0.0, timeout_s))
            with self._lock:
                if job_id in self._jobs:
                    return 200, dict(self._jobs[job_id])
            return 404, {"error": {"code": "not_found", "message": "Unknown job."}}

        if method == "DELETE" and route.startswith("/jobs/"):
            job_id = route.removeprefix("/jobs/")
            proc: subprocess.Popen[str] | None = None
            with self._cond:
                if job_id not in self._jobs:
                    return 404, {
                        "error": {"code": "not_found", "message": "Unknown job."}
                    }
                self._cancelled.add(job_id)
                remaining_queue: deque[tuple[str, str]] = deque()
                removed_from_queue = False
                for qid, qreq in self._queue:
                    if qid == job_id:
                        removed_from_queue = True
                    else:
                        remaining_queue.append((qid, qreq))
                if removed_from_queue:
                    self._queue = remaining_queue
                    self._jobs[job_id]["status"] = "cancelled"
                    self._done[job_id].set()
                proc = self._procs.get(job_id)
                self._cond.notify_all()
            if proc is not None:
                # Terminate child first (with bounded kill escalation) without closing stdin
                # from the cancelling thread so a blocked stdin.write unblocks immediately.
                with contextlib.suppress(OSError):
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=3)
            self._done[job_id].wait(timeout=10)
            with self._lock:
                return 200, dict(self._jobs[job_id])

        if method == "GET" and route == "/working-copies":
            reply = plan_helper.handle_request(
                {
                    "action": "list_working_copies",
                    "context": {**self._ctx(), "config_path": str(get_config_path())},
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            return 200, reply["data"]

        if method == "DELETE" and route.startswith("/working-copies/"):
            key = route.removeprefix("/working-copies/")
            reply = plan_helper.handle_request(
                {
                    "action": "remove_working_copy",
                    "id": key,
                    "context": {**self._ctx(), "config_path": str(get_config_path())},
                }
            )
            if not reply["ok"]:
                return self._error_reply(reply["error"])
            return 200, reply["data"]

        raise AssertionError(f"Unsupported harness route: {method} {path}")

    def _admit_and_run(
        self,
        op_name: str,
        sub: dict[str, Any],
        *,
        allow_online: bool,
        digest: str | None,
        wait: bool,
        rerun_of: str | None = None,
        job_id: str | None = None,
        approved_download_plan: str | None = None,
        origin: Any = None,
    ) -> tuple[int, Any]:
        diag = sub.get("diagnostic")
        if isinstance(diag, dict) and diag.get("severity") == "error":
            code = diag.get("code") or "usage"
            status = 403 if code in {"path_not_allowed", "output_not_writable"} else 400
            return status, {
                "error": {
                    "code": code,
                    "message": diag.get("message") or "Invalid request.",
                }
            }
        refusal = self._check_online_only(sub, allow_online=allow_online, digest=digest)
        if refusal is not None:
            return refusal
        online_keys = tuple(sub.get("online_only_keys") or ())
        ref_keys = tuple(sub.get("unconfirmed_reference_keys") or ())
        approved = list(dict.fromkeys([*online_keys, *ref_keys]))
        if job_id is None:
            self._seq += 1
            job_id = f"harness-{self._seq}"
        worker_req = json.dumps(
            {
                "op": op_name,
                "params": sub["params"],
                "config": str(get_config_path()),
                "allowed": self._roots,
                "network": self._network,
                "allow_large_download": self._allow_large_download,
                "approved_online_only": approved,
                "pinned_outputs": sub.get("pinned_outputs") or [],
                **(
                    {"approved_download_plan": approved_download_plan}
                    if approved_download_plan
                    else {}
                ),
            }
        )
        done = threading.Event()
        with self._cond:
            initial_status = (
                "queued" if (self._running_id is not None or self._queue) else "running"
            )
            job: dict[str, Any] = {
                "id": job_id,
                "op": op_name,
                "kind": sub.get("kind") or "job",
                "status": initial_status,
                "params": sub["params"],
            }
            if rerun_of is not None:
                job["rerun_of"] = rerun_of
            if origin is not None:
                job["origin"] = origin
            self._jobs[job_id] = job
            self._done[job_id] = done
            self._queue.append((job_id, worker_req))
            self._cond.notify_all()
            snapshot = dict(job)
        if wait:
            done.wait(timeout=120)
            with self._lock:
                return 200, dict(self._jobs[job_id])
        return 202, snapshot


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
) -> Iterator[Any]:
    if worker_command is not None or in_process:
        harness = _WorkerHarnessClient(
            roots,
            worker_command or [sys.executable, "-m", "wgsextract_cli.server.worker"],
            state_dir=tmp_path / "state",
            network=network,
            allow_large_download=allow_large_download,
            allow_destructive=allow_destructive,
            mygenomes_root=mygenomes_root,
        )
        try:
            yield harness
        finally:
            harness.close()
        return
    del allow_large_download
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
        config_path=get_config_path(),
        allowed_roots=list(roots),
        browse_roots=list(browse_roots or ()),
        python_executable=sys.executable,
        mygenomes_root=mygenomes_root,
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
    stderr_file = tempfile.TemporaryFile()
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
        stderr_file.close()


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work, FAKE_DIR]) as client:
        yield client


def estimate_adapter(
    *,
    allowed: Sequence[Path | str] | None = None,
    config_path: Path | str | None = None,
    default_outdir: str | None = None,
    network: str | None = None,
    allow_large_download: bool = False,
) -> plan_helper._EstimateAdapter:
    """In-process ``preflight.SubmissionPreparer`` matching ``plan_helper``."""
    return plan_helper._EstimateAdapter(
        plan_helper.PreflightContext(
            allowed=[str(p) for p in allowed] if allowed is not None else None,
            config_path=str(config_path) if config_path is not None else None,
            default_outdir=default_outdir,
            network=network,
            allow_large_download=allow_large_download,
        )
    )


def review_download_plan(
    kind: str,
    identifier: str,
    options: dict[str, Any] | None,
    guard: operations.PathGuard,
) -> dict[str, Any]:
    """Compute a reviewed public download plan directly through kept domain modules."""
    opts = dict(options or {})
    if kind == "reference":
        op_name = "ref/library"
        raw: dict[str, Any] = {"install": identifier, **opts}
    elif kind == "resource":
        if identifier not in reference_resources.RESOURCE_INSTALLS:
            raise operations.RequestError(
                400, "usage", f"Unknown resource {identifier!r}."
            )
        op_name, fixed, allowed_opts = reference_resources.RESOURCE_INSTALLS[identifier]
        if set(opts) - allowed_opts:
            raise operations.RequestError(400, "usage", "Unsupported resource options.")
        raw = {**fixed, **opts}
    elif kind == "analysis":
        op_name = identifier
        raw = {
            k: v
            for k, v in opts.items()
            if k not in {"network", "download", "allow_large_download"}
        }
    else:
        raise operations.RequestError(400, "usage", f"Unsupported kind {kind!r}.")
    op = operations.find(op_name)
    values: dict[str, Any] = {
        **raw,
        "network": "off",
        "allow_large_download": False,
    }
    if kind == "analysis":
        values["download"] = True
        if not analysis_downloads.can_review(op_name, values):
            raise operations.RequestError(
                409, "download_review_unavailable", "Open the original tool."
            )
    params = job_paths.with_config_defaults(operations.params_from_json(op, values))
    params = guard.check(params)
    inputs = job_paths.online_only_input_entries(op_name, params, values, guard)
    online_only_approval.require_online_only_approval(
        tuple(path for _, path in inputs.entries),
        inputs.unconfirmed_references,
        unconfirmed_annotations=inputs.unconfirmed_annotations,
        allow_online_only=False,
        digest=None,
    )
    return dict(job_rerun_plan.public_download_plan(params, guard))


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
