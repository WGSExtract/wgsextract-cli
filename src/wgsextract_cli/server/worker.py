"""A job's worker process: runs one operation through the typed API.

Reads ``{"op", "params", "config", "debug", "allowed", "card", "workspace_lease"}``
as one JSON line on stdin, then
writes ``{"event": "progress", ...}`` lines and a final ``{"event":
"result", "result": <manifest>}`` to stdout. A ``cancel`` line on stdin, or
stdin closing (the server went away), cancels the operation.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import traceback
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from wgsextract_cli.api._runtime import ProgressEvent
    from wgsextract_cli.core.results import ErrorKind

_VALID_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]*$")
_EXIT_FAILURE = 1
_EXIT_USAGE = 2
_EXIT_CANCELLED = 130


class _CancelLatch:
    """Stdlib-only cancel latch active before wgsextract_cli imports run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._delegate: Any = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            delegate = self._delegate
        if delegate is not None:
            delegate.cancel()

    def bind(self, token: Any) -> Any:
        with self._lock:
            self._delegate = token
            already = self._cancelled
        if already:
            token.cancel()
        return token


def _watch(stdin: TextIO, token: Any) -> None:
    for line in stdin:
        if line.strip() == "cancel":
            break
    token.cancel()


def _private_pipes() -> tuple[TextIO, TextIO]:
    """Move the server's pipes off stdin and stdout, so the tools a job starts
    don't inherit them: stray tool output would corrupt the protocol, and on
    Windows a child that touches a pipe this process is reading blocks. Tools
    get the null device as stdin and the job log as stdout."""
    control_in = os.fdopen(os.dup(0), encoding="utf-8")
    control_out = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    return control_in, control_out


def _emit_json(out: TextIO, lock: threading.Lock, message: dict[str, Any]) -> None:
    with lock:
        out.write(json.dumps(message, default=str) + "\n")
        out.flush()


def _build_failure_result(
    command_name: str,
    kind: ErrorKind,
    message: str,
    exit_code: int,
    *,
    code: str | None = None,
) -> dict[str, Any]:
    try:
        from wgsextract_cli.core.results import CommandResult

        result = CommandResult(command_name)
        result.fail(kind, message, exit_code, code=code)
        return result.to_dict()
    except Exception:
        status = "cancelled" if kind == "cancelled" else "failed"
        error: dict[str, Any] = {"kind": kind, "message": message}
        if code is not None:
            error["code"] = code
        return {
            "schema": "wgsextract.result/1",
            "command": command_name,
            "status": status,
            "exit_code": exit_code,
            "error": error,
        }


def _emit_cancelled(out: TextIO, lock: threading.Lock, command_name: str) -> int:
    result = _build_failure_result(
        command_name, "cancelled", "Cancelled.", _EXIT_CANCELLED
    )
    _emit_json(out, lock, {"event": "result", "result": result})
    return 0


def _emit_failure(
    out: TextIO,
    lock: threading.Lock,
    command_name: str,
    error: Exception,
    *,
    kind: ErrorKind = "failure",
    code: str | None = None,
    exit_code: int = _EXIT_FAILURE,
    log_traceback: bool = True,
) -> int:
    if log_traceback:
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
    safe_code = (
        code
        if (code and _VALID_ERROR_CODE.match(code))
        else ("usage" if kind == "usage" else "failure")
    )
    message = str(error).strip() or type(error).__name__
    result = _build_failure_result(
        command_name, kind, message, exit_code, code=safe_code
    )
    _emit_json(out, lock, {"event": "result", "result": result})
    return 0


def _is_request_error(error: Exception) -> bool:
    try:
        from .request_errors import RequestError

        return isinstance(error, RequestError)
    except Exception:
        return False


def _handle_exception(
    out: TextIO,
    lock: threading.Lock,
    command_name: str,
    error: Exception,
    *,
    token: Any = None,
) -> int:
    if token is not None and token.cancelled:
        return _emit_cancelled(out, lock, command_name)
    if _is_request_error(error):
        err_code = getattr(error, "code", None)
        err_status = getattr(error, "status", 500)
        kind: ErrorKind = (
            "usage" if err_code == "usage" or err_status == 400 else "failure"
        )
        return _emit_failure(
            out,
            lock,
            command_name,
            error,
            kind=kind,
            code=err_code if isinstance(err_code, str) else None,
            exit_code=_EXIT_USAGE if kind == "usage" else _EXIT_FAILURE,
        )
    if isinstance(error, ValueError):
        return _emit_failure(
            out,
            lock,
            command_name,
            error,
            kind="usage",
            code="usage",
            exit_code=_EXIT_USAGE,
        )
    return _emit_failure(
        out,
        lock,
        command_name,
        error,
        kind="failure",
        code="failure",
        exit_code=_EXIT_FAILURE,
    )


def main() -> int:
    control_in, out = _private_pipes()
    lock = threading.Lock()
    command_name = "worker"
    latch = _CancelLatch()
    try:
        request = json.loads(control_in.readline())
        if not isinstance(request, dict):
            raise ValueError("The worker request must be a JSON object.")
        raw_op = request.get("op")
        if isinstance(raw_op, str) and raw_op.strip():
            command_name = raw_op.replace("/", " ")
        threading.Thread(target=_watch, args=(control_in, latch), daemon=True).start()

        from wgsextract_cli.core.process_registry import proc_registry
        from wgsextract_cli.core.workspace_activity import workspace_use

        with (
            workspace_use(request.get("workspace_lease")),
            proc_registry.track_detached_tools(),
        ):
            return _run(request, control_in, out, lock=lock, cancel_latch=latch)
    except Exception as error:
        return _handle_exception(out, lock, command_name, error, token=latch)


def _run(
    request: dict[str, Any],
    control_in: TextIO,
    out: TextIO,
    *,
    lock: threading.Lock | None = None,
    cancel_latch: _CancelLatch | None = None,
) -> int:
    emit_lock = lock if lock is not None else threading.Lock()
    raw_op = request.get("op")
    command_name = (
        raw_op.replace("/", " ")
        if isinstance(raw_op, str) and raw_op.strip()
        else "worker"
    )
    latch = cancel_latch if cancel_latch is not None else _CancelLatch()

    def emit(message: dict[str, Any]) -> None:
        _emit_json(out, emit_lock, message)

    try:
        if cancel_latch is None:
            threading.Thread(
                target=_watch, args=(control_in, latch), daemon=True
            ).start()

        from wgsextract_cli.api._runtime import CancelToken, use_config
        from wgsextract_cli.cli.bootstrap import configure_logging
        from wgsextract_cli.core import execution_context, read_scope
        from wgsextract_cli.core.config import settings
        from wgsextract_cli.core.keep_awake import keep_awake
        from wgsextract_cli.core.working_copies import (
            working_copy_args,
            working_copy_options,
        )

        from .job_invocation import recorded_invocation
        from .job_origin import log_line
        from .job_paths import unchanged_destination
        from .operations import (
            PathGuard,
            RequestError,
            find,
            params_from_json,
            resolved_fastq_outputs,
        )
        from .repair_hints import failed_job_hint

        token = latch.bind(CancelToken())
        configure_logging(debug=bool(request.get("debug")))
        use_config(request.get("config"), workspace_dir=request.get("workspace_dir"))
        if not isinstance(raw_op, str) or not raw_op.strip():
            raise RequestError(400, "usage", "Operation name is required.")
        op = find(raw_op)
        command_name = op.command
        params = params_from_json(op, request.get("params"))
        journal_step: str | None = None
        copied_bytes: dict[str, int] = {}
        progress_lock = threading.Lock()

        def progress(event: ProgressEvent) -> None:
            nonlocal journal_step
            # Child API calls can emit their own start and finish events.
            if event.stage in {"start", "finish"}:
                return
            with progress_lock:
                if event.step_status == "running":
                    journal_step = event.step
                data = {
                    key: value
                    for key, value in asdict(event).items()
                    if value is not None
                }
                if event.working_copy is not None:
                    use = event.working_copy
                    copied_bytes[use.key] = use.bytes
                    data["working_copy"] = {
                        "bytes": sum(copied_bytes.values()),
                        "idle_hours": use.idle_hours,
                    }
                step = event.step or op.name
                if (
                    journal_step
                    and event.step_status is None
                    and event.stage != "download"
                ):
                    step = journal_step
                data["step"] = step
                if event.fraction is not None:
                    data["fraction_scope"] = "step"
                emit({"event": "progress", **data})
                if event.step == journal_step and event.step_status in {
                    "succeeded",
                    "failed",
                }:
                    journal_step = None

        def boundary(stage: str, fraction: float) -> None:
            emit(
                {
                    "event": "progress",
                    "stage": stage,
                    "step": op.name,
                    "message": op.command,
                    "fraction": fraction,
                    "fraction_scope": "job",
                }
            )

        allowed = request.get("allowed")
        allowed_files = tuple(request.get("allowed_files") or ())

        def check_destinations() -> None:
            guard = (
                PathGuard(allowed, files=allowed_files) if allowed is not None else None
            )
            for path, expected in request.get("pinned_outputs", ()):
                if not unchanged_destination(Path(path), Path(expected)) or (
                    guard is not None and not guard.allows_in_roots(path)
                ):
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        f"Output destination changed before the job started: {path}.",
                    )
            if guard is not None:
                for field, path in resolved_fastq_outputs(params, command=op.command):
                    guard.check_output_path(field, path)

        check_destinations()
        origins = None
        if approved := request.get("approved_download_plan"):
            from .job_rerun_plan import public_download_plan

            plan = public_download_plan(
                params, PathGuard(allowed or (), files=allowed_files)
            )
            if plan["plan"] != approved:
                raise ValueError(
                    "The public download changed before it started; review it again."
                )
            origins = frozenset(plan["origins"])
        scope = (
            nullcontext()
            if allowed is None
            else read_scope.limited_to_folders(allowed, files=allowed_files)
        )
        read_only = bool(request.get("read_only"))
        with (
            scope,
            working_copy_options(**request.get("working_copy_overrides", {})),
            keep_awake(bool(settings.get("keep_awake"))),
            execution_context.bound(
                result_card=False if read_only else request.get("card"),
                server_job=True,
                read_only=read_only,
                approved_online_only=frozenset(
                    request.get("approved_online_only") or ()
                ),
                conversion_evidence=request.get("conversion_evidence"),
                public_http_origins=origins,
            ),
        ):
            invocation = recorded_invocation(
                params,
                request.get("config"),
                debug=bool(request.get("debug")),
                card=request.get("card"),
                working_copy_args=working_copy_args(),
            )
            if request.get("log_invocation"):
                command = (
                    log_line(invocation["command"])
                    if invocation
                    else "not available for this operation"
                )
                with os.fdopen(os.dup(2), "w", encoding="utf-8", newline="\n") as log:
                    log.write(f"Command: {command}\n")
            if invocation:
                emit({"event": "invocation", "invocation": invocation})
            boundary("start", 0.0)
            try:
                check_destinations()
            except OSError as error:
                if latch.cancelled or token.cancelled:
                    return _emit_cancelled(out, emit_lock, command_name)
                return _emit_failure(
                    out,
                    emit_lock,
                    command_name,
                    error,
                    kind="failure",
                    code="path_not_allowed",
                    exit_code=_EXIT_FAILURE,
                )
            outcome = op.run(params, progress=progress, cancel=token, check=False)
            result = outcome.to_dict()
            if outcome.error and outcome.failure_artifact and allowed is not None:
                repair = failed_job_hint(
                    outcome.error.code,
                    outcome.failure_artifact,
                    PathGuard(allowed, files=allowed_files),
                )
                if repair:
                    # Private worker envelope; the public result/manifest is unchanged.
                    result["job_repair"] = repair
        if result["status"] == "ok":
            boundary("finish", 1.0)
        emit({"event": "result", "result": result})
        return 0
    except Exception as error:
        return _handle_exception(out, emit_lock, command_name, error, token=latch)


if __name__ == "__main__":
    sys.exit(main())
