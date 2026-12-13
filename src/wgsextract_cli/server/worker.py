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
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any, TextIO

from wgsextract_cli.api._runtime import CancelToken, ProgressEvent, use_config
from wgsextract_cli.core.workspace_activity import workspace_use


def _watch(stdin: TextIO, token: CancelToken) -> None:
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


def main() -> int:
    from wgsextract_cli.core.process_registry import proc_registry

    control_in, out = _private_pipes()
    request = json.loads(control_in.readline())
    with (
        workspace_use(request.get("workspace_lease")),
        proc_registry.track_detached_tools(),
    ):
        return _run(request, control_in, out)


def _run(request: dict[str, Any], control_in: TextIO, out: TextIO) -> int:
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

    configure_logging(debug=bool(request.get("debug")))
    lock = threading.Lock()

    def emit(message: dict[str, Any]) -> None:
        with lock:
            out.write(json.dumps(message, default=str) + "\n")
            out.flush()

    token = CancelToken()
    threading.Thread(target=_watch, args=(control_in, token), daemon=True).start()
    use_config(request.get("config"))
    op = find(request["op"])
    params = params_from_json(op, request["params"])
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
                key: value for key, value in asdict(event).items() if value is not None
            }
            if event.working_copy is not None:
                use = event.working_copy
                copied_bytes[use.key] = use.bytes
                data["working_copy"] = {
                    "bytes": sum(copied_bytes.values()),
                    "idle_hours": use.idle_hours,
                }
            step = event.step or op.name
            if journal_step and event.step_status is None and event.stage != "download":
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
        guard = PathGuard(allowed, files=allowed_files) if allowed is not None else None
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

    def refuse_destination(error: Exception) -> int:
        from wgsextract_cli.core.results import CommandResult

        result = CommandResult(op.command)
        result.fail("failure", str(error), 1, code="path_not_allowed")
        emit({"event": "result", "result": result.to_dict()})
        return 0

    try:
        check_destinations()
    except RequestError as error:
        return refuse_destination(error)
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
    refusal: list[RequestError] = []
    source_move_guard: Callable[[], AbstractContextManager[None]] | None = None
    from wgsextract_cli.api._specs._server_bam import REMOVE

    if (
        op.name == REMOVE
        and isinstance(conversion_evidence := request.get("conversion_evidence"), dict)
        and isinstance(raw_registry_path := request.get("library_registry_path"), str)
        and raw_registry_path
    ):
        from wgsextract_cli.core.errors import WGSExtractError

        from .conversion_jobs import (
            library_provenance_lock,
            require_conversion_source_unprotected,
        )

        registry_path = Path(raw_registry_path)
        raw_catalog_root = request.get("catalog_root")
        catalog_root = (
            Path(raw_catalog_root)
            if isinstance(raw_catalog_root, str) and raw_catalog_root
            else None
        )

        @contextmanager
        def _guard_source_move() -> Iterator[None]:
            with library_provenance_lock(
                registry_path, checkpoint=token.raise_if_cancelled
            ):
                try:
                    require_conversion_source_unprotected(
                        conversion_evidence,
                        registry_path=registry_path,
                        allowed=allowed,
                        catalog_root=catalog_root,
                    )
                except RequestError as error:
                    refusal.append(error)
                    raise WGSExtractError(str(error)) from error
                yield

        source_move_guard = _guard_source_move
    with (
        scope,
        working_copy_options(**request.get("working_copy_overrides", {})),
        keep_awake(bool(settings.get("keep_awake"))),
        execution_context.bound(
            result_card=False if read_only else request.get("card"),
            server_job=True,
            read_only=read_only,
            approved_online_only=frozenset(request.get("approved_online_only") or ()),
            conversion_evidence=request.get("conversion_evidence"),
            source_move_guard=source_move_guard,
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
        except (OSError, RequestError) as error:
            return refuse_destination(error)
        outcome = op.run(params, progress=progress, cancel=token, check=False)
        if refusal:
            outcome.fail("failure", str(refusal[0]), 1, code=refusal[0].code)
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


if __name__ == "__main__":
    sys.exit(main())
