"""In-process preflight and custom-worker HTTP harness decoupled from server.worker."""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
from collections import deque
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.server import (
    job_origin,
    job_paths,
    online_only_approval,
    path_guard,
    plan_helper,
)

# Must satisfy wgsextractd's >=32-char URL-safe GFC_API_TOKEN requirement.
TOKEN = "test-token-wgsextractd-0000000000000000"


class _WorkerHarnessClient:
    """In-process ``plan_helper`` + custom ``worker_command`` client for tests that
    monkeypatch ``os.stat`` (simulated cloud-offline files) in the pytest process."""

    def __init__(
        self,
        roots: Sequence[Path],
        worker_command: Sequence[str] | None = None,
        *,
        state_dir: Path | None = None,
        network: str | None = None,
        allow_large_download: bool = False,
        allow_destructive: bool = False,
        mygenomes_root: Path | None = None,
    ) -> None:
        self.url = "http://127.0.0.1/v1"
        self._roots = [str(r) for r in roots]
        self._worker_command = (
            list(worker_command) if worker_command is not None else None
        )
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
                if self._worker_command is None:
                    raise RuntimeError(
                        "in_process=True without worker_command only supports "
                        "preflight and refusal routes; pass worker_command=... "
                        "to run a worker subprocess."
                    )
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
                except path_guard.RequestError as err:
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
                except path_guard.RequestError as err:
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

        if method == "POST" and route in {"/data/downloads", "/ref/downloads"}:
            if parsed.query or (
                isinstance(body, dict)
                and body.get("kind")
                not in (
                    "analysis",
                    "reference",
                    "example",
                    "example-tag",
                    "example-all",
                    "resource",
                )
            ):
                return 400, {
                    "error": {
                        "code": "usage",
                        "message": "Select a catalog reference, public resource or example.",
                    }
                }
            if isinstance(body, dict) and (
                (body.get("kind") == "reference") != (route == "/ref/downloads")
            ):
                group = "ref" if body.get("kind") == "reference" else "data"
                return 400, {
                    "error": {
                        "code": f"use_{group}_downloads",
                        "message": f"Use POST /v1/{group}/downloads for this download kind.",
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
                except path_guard.RequestError as err:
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
                except path_guard.RequestError as err:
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
        if self._worker_command is None:
            raise RuntimeError(
                "in_process=True without worker_command only supports preflight "
                "and refusal routes; pass worker_command=... to run a worker "
                "subprocess."
            )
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
def serve_preflight(
    tmp_path: Path,
    roots: Sequence[Path],
    max_jobs: int = 1,
    *,
    max_downloads: int = 3,
    history_min_jobs: int | None = None,
    history_max_bytes: int | None = None,
    worker_command: Sequence[str] | None = None,
    in_process: bool = True,
    network: str | None = None,
    allow_large_download: bool = False,
    allow_destructive: bool = False,
    allow_reference_removal: bool = False,
    browse_roots: Sequence[Path] | None = None,
    mygenomes_root: Path | None = None,
    viewer_files: bool = False,
    card: bool | None = None,
) -> Iterator[_WorkerHarnessClient]:
    """Run the in-process preflight / custom-worker harness without wgsextractd."""
    del (
        max_jobs,
        max_downloads,
        history_min_jobs,
        history_max_bytes,
        allow_reference_removal,
        browse_roots,
        viewer_files,
        card,
    )
    if not in_process and worker_command is None:
        raise ValueError(
            "serve_preflight requires in_process=True or an explicit worker_command."
        )
    harness = _WorkerHarnessClient(
        roots,
        worker_command,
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


_serve = serve_preflight
