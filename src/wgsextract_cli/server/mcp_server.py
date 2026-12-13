"""The MCP front end (``wgsextract serve --mcp``): JSON-RPC 2.0 over stdio, one
message per line, as the Model Context Protocol specifies. :class:`McpTools`
is the tools themselves, also served over streamable HTTP (``mcp_http``).

Tools are the API's operations (``info``, ``call_small``, ...) with their Params'
JSON Schema, the lookups (``read_manifest``, ``query_variants``,
``report_section``), ``list_jobs`` and ``job_status``. Only
read-only queries are offered unless ``--allow-jobs``; then every operation
is, and ``cancel_job``. A query tool waits for its result; a job tool returns
the started job, to follow with ``job_status``.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, BinaryIO, TextIO

from wgsextract_cli import __version__
from wgsextract_cli.policy import load_default_policy

from .http_api import INTERNAL_ERROR, MAX_WAIT_SECONDS
from .http_request import MAX_BODY_BYTES
from .job_record import JobSnapshot
from .jobs import JobManager
from .operations import (
    Operation,
    PathGuard,
    RequestError,
    find,
    find_tool,
    operations,
    params_from_json,
)
from .queries import QUERIES

# Newest first; a client asking for another gets the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR_CODE = -32603
SERVER_BUSY = -32000
MAX_TOOL_THREADS = load_default_policy().limits.mcp.max_concurrent_calls

INSTRUCTIONS = (
    "WGS Extract analyses a person's whole-genome BAM/CRAM/VCF on this "
    "computer. Paths must be absolute and inside the folders the user allowed "
    "(see read_manifest errors). Query tools return the result manifest: "
    "read `metrics` and `outputs` first. Job tools start a background job; "
    "follow it with job_status (wait_seconds) and stop it with cancel_job."
)


def _tool(
    name: str,
    description: str,
    schema: dict[str, Any],
    *,
    read_only: bool,
    destructive: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": schema,
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "openWorldHint": False,
        },
    }


def _object(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_JOB_ID = {"type": "string", "description": "The job's id."}


def initialize(params: dict[str, Any]) -> dict[str, Any]:
    asked = params.get("protocolVersion")
    version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "wgsextract", "version": __version__},
        "instructions": INSTRUCTIONS,
    }


Progress = Callable[[int, str], None]


class McpTools:
    """The tools an MCP session offers and runs, whatever its transport."""

    def __init__(
        self, manager: JobManager, guard: PathGuard, *, allow_jobs: bool
    ) -> None:
        self.manager = manager
        self.guard = guard
        self.allow_jobs = allow_jobs

    def _offered(self, op: Operation) -> bool:
        if op.deletes and not self.guard.allow_destructive:
            return False
        return op.kind == "query" or self.allow_jobs

    def list(self) -> list[dict[str, Any]]:
        read_only = not self.allow_jobs
        tools = [
            _tool(
                op.tool_name,
                f"{op.summary} ("
                + (
                    f"`wgsextract {op.command}`"
                    if op.params.certification_path()
                    else "server-only operation"
                )
                + (
                    "; waits for the result)"
                    if op.kind == "query"
                    else "; starts a background job, follow it with job_status)"
                )
                + " "
                + op.certification.describe(),
                op.schema(read_only=read_only),
                read_only=read_only,
                destructive=op.may_delete and self.guard.allow_destructive,
            )
            for op in operations().values()
            if self._offered(op)
        ]
        tools += [
            _tool(query.name, query.summary, query.schema, read_only=True)
            for query in QUERIES.values()
        ]
        tools += [
            _tool(
                "list_jobs",
                "List this server's jobs: id, op, status and times.",
                _object({"status": {"type": "string"}}),
                read_only=True,
            ),
            _tool(
                "job_status",
                "A job's status, progress and, once finished, its result.",
                _object(
                    {
                        "job_id": _JOB_ID,
                        "wait_seconds": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": MAX_WAIT_SECONDS,
                            "description": "Wait up to this long for it to finish.",
                        },
                    },
                    "job_id",
                ),
                read_only=True,
            ),
        ]
        if self.allow_jobs:
            tools.append(
                _tool(
                    "cancel_job",
                    "Cancel a queued or running job.",
                    _object({"job_id": _JOB_ID}, "job_id"),
                    read_only=False,
                )
            )
        return tools

    def call(
        self,
        name: object,
        arguments: object,
        *,
        progress: Progress | None = None,
        started: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run a tool, giving the ``tools/call`` result. A query tool waits for
        its job, telling ``started`` the job's id (to cancel it) and
        ``progress`` its events. Malformed calls raise :class:`InvalidParams`;
        failures are results with ``isError``."""
        try:
            if not isinstance(arguments, dict):
                raise InvalidParams("arguments must be an object.")
            payload, failed = self._run(str(name), arguments, progress, started)
        except RequestError as e:
            payload, failed = e.to_dict(), True
        except InvalidParams:
            raise
        except Exception:
            logging.exception("MCP tool call failed")
            payload, failed = (
                {"error": {"code": "internal", "message": INTERNAL_ERROR}},
                True,
            )
        try:
            text = json.dumps(payload, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError):
            # Every call gets a response, even one whose result can't be sent.
            logging.exception("MCP tool result is not JSON")
            payload = {"error": {"code": "internal", "message": INTERNAL_ERROR}}
            text, failed = json.dumps(payload, separators=(",", ":")), True
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": failed,
        }

    def _run(
        self,
        name: str,
        arguments: dict[str, Any],
        progress: Progress | None,
        started: Callable[[str], None] | None,
    ) -> tuple[Mapping[str, object], bool]:
        op = find_tool(name)
        if op is not None and self._offered(op):
            read_only = not self.allow_jobs
            params = params_from_json(op, arguments, read_only=read_only)
            if read_only:
                params = replace(params, **op.read_only_values())
            job = self.manager.submit(
                op,
                op.request_values(params),
                guard=self.guard,
                read_only=read_only,
            )
            if op.kind != "query":
                return job.view(), False
            if started is not None:
                started(job.id)
            job = self._follow(job, progress)
            return job.view(), job.status != "succeeded"
        if name in QUERIES:
            return QUERIES[name].run(self.guard, arguments), False
        if name == "list_jobs":
            status = arguments.get("status")
            if status is not None and not isinstance(status, str):
                raise RequestError(400, "usage", "status must be a string.")
            return {
                "jobs": [
                    {key: value for key, value in job.items() if key != "finished"}
                    for job in self.manager.summaries(status)
                ]
            }, False
        if name == "job_status":
            job = self._job(arguments)
            wait = arguments.get("wait_seconds", 0)
            if (
                isinstance(wait, bool)
                or not isinstance(wait, (int, float))
                or not 0 <= wait <= MAX_WAIT_SECONDS
            ):
                raise RequestError(
                    400, "usage", f"wait_seconds must be 0 to {MAX_WAIT_SECONDS:g}."
                )
            if wait:
                job = self.manager.wait(job.id, float(wait)) or job
            return job.view(), False
        if name == "cancel_job" and self.allow_jobs:
            cancelled = self.manager.cancel(str(arguments.get("job_id")), strict=True)
            assert cancelled is not None
            return cancelled.view(), False
        raise InvalidParams(f"Unknown tool {name!r}.")

    def _follow(self, job: JobSnapshot, progress: Progress | None) -> JobSnapshot:
        """Wait for a job, relaying its events to ``progress``."""
        after = 0
        while True:
            events, finished = self.manager.events(job.id, after, 15.0)
            for event in events:
                after = event["seq"]
                if progress is not None:
                    text = event.get("message") or event.get("status") or ""
                    progress(after, f"{event.get('stage', 'status')}: {text}")
            if finished:
                return self.manager.get(job.id) or job

    def _job(self, arguments: dict[str, Any]) -> JobSnapshot:
        job_id = arguments.get("job_id")
        job = self.manager.get(str(job_id))
        if job is None:
            raise RequestError(404, "unknown_job", f"No job {job_id!r}.")
        return job


class McpServer:
    """MCP over stdio."""

    def __init__(
        self,
        manager: JobManager,
        guard: PathGuard,
        *,
        allow_jobs: bool,
        stdout: TextIO | None = None,
    ) -> None:
        self.manager = manager
        self.tools = McpTools(manager, guard, allow_jobs=allow_jobs)
        self._out = stdout
        self._write_lock = threading.Lock()
        # Running tool calls by JSON-RPC request id, for notifications/cancelled.
        self._calls: dict[object, str | None] = {}
        self._cancelled: set[object] = set()
        self._threads: list[threading.Thread] = []
        self._calls_lock = threading.Lock()
        self._closing = False

    # Transport -------------------------------------------------------------

    def serve(self, stdin: BinaryIO) -> None:
        """Answer messages from ``stdin`` until it closes; then stop the jobs
        (the client has gone) and let the tool calls in progress end."""
        try:
            while line := stdin.readline(MAX_BODY_BYTES + 1):
                if len(line) > MAX_BODY_BYTES:
                    self._error(None, INVALID_REQUEST, "MCP message is too large.")
                    break  # Don't parse the remainder of an oversized line as a request.
                if line.strip():
                    try:
                        text = line.decode("utf-8")
                    except UnicodeDecodeError:
                        self._error(None, PARSE_ERROR, "MCP messages must be UTF-8.")
                        continue
                    self.handle_line(text)
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._calls_lock:
            self._closing = True
            threads = tuple(self._threads)

        def join_calls() -> None:
            for thread in threads:
                thread.join()

        self.manager.shutdown(wait_for_clients=join_calls)

    def _send(self, message: dict[str, Any]) -> None:
        text = json.dumps({"jsonrpc": "2.0", **message}, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self._out is not None:
                self._out.write(text)
                self._out.flush()
            else:
                # A blocked client must not hold CPython's buffered stdout lock
                # when the daemon call thread outlives the shutdown deadline.
                fd = sys.stdout.fileno()
                output = memoryview(text.encode("ascii"))
                while output:
                    output = output[os.write(fd, output) :]

    def _reply(self, request_id: object, result: dict[str, Any]) -> None:
        self._send({"id": request_id, "result": result})

    def _error(self, request_id: object, code: int, message: str) -> None:
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    def handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError) as e:
            self._error(None, PARSE_ERROR, f"Parse error: {e}")
            return
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            if isinstance(message, dict) and (
                "result" in message or "error" in message
            ):
                return  # a response to a request we never send
            self._error(
                message.get("id") if isinstance(message, dict) else None,
                INVALID_REQUEST,
                "Invalid request.",
            )
            return
        method: str = message["method"]
        params = message.get("params")
        if params is None:
            params = {}
        if "id" not in message:
            if isinstance(params, dict):
                self._notification(method, params)
            return
        request_id = message["id"]
        if not isinstance(params, dict) or not isinstance(
            params.get("_meta", {}), dict
        ):
            self._error(request_id, INVALID_PARAMS, "params must be an object.")
            return
        if method == "tools/call":
            if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
                self._error(None, INVALID_REQUEST, "Invalid request ID.")
                return
            error = self._start_call(request_id, params)
            if error is not None:
                self._error(request_id, *error)
            return
        handler = self._methods().get(method)
        if handler is None:
            self._error(request_id, METHOD_NOT_FOUND, f"Unknown method {method!r}.")
            return
        try:
            self._reply(request_id, handler(params))
        except InvalidParams as e:
            self._error(request_id, INVALID_PARAMS, str(e))
        except Exception:
            logging.exception("MCP request failed")
            self._error(request_id, INTERNAL_ERROR_CODE, INTERNAL_ERROR)

    def _start_call(
        self, request_id: str | int, params: dict[str, Any]
    ) -> tuple[int, str] | None:
        with self._calls_lock:
            if self._closing:
                return SERVER_BUSY, "Server is shutting down."
            if request_id in self._calls:
                return INVALID_REQUEST, "Request ID already in use."
            self._threads = [t for t in self._threads if t.is_alive()]
            if len(self._threads) >= MAX_TOOL_THREADS:
                return SERVER_BUSY, "Too many active tool calls."
            self._calls[request_id] = None
            thread = threading.Thread(
                target=self._call_tool, args=(request_id, params), daemon=True
            )
            try:
                thread.start()
            except RuntimeError:
                self._calls.pop(request_id)
                logging.exception("Could not start MCP tool thread")
                return INTERNAL_ERROR_CODE, INTERNAL_ERROR
            self._threads.append(thread)
        return None

    def _methods(self) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
        return {
            "initialize": initialize,
            "ping": lambda params: {},
            "tools/list": lambda params: {"tools": self.tools.list()},
        }

    def _notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "notifications/cancelled":
            request_id = params.get("requestId")
            if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
                return
            with self._calls_lock:
                if request_id not in self._calls:
                    return
                self._cancelled.add(request_id)
                job_id = self._calls[request_id]
            if job_id is not None:
                self.manager.cancel(job_id)

    def _call_tool(self, request_id: object, params: dict[str, Any]) -> None:
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        progress_token = (params.get("_meta") or {}).get("progressToken")
        error: str | None = None
        try:
            result = self.tools.call(
                name,
                arguments,
                progress=self._progress(progress_token),
                started=lambda job_id: self._started(request_id, job_id),
            )
        except InvalidParams as e:
            error = str(e)
            result = {}
        finally:
            with self._calls_lock:
                self._calls.pop(request_id, None)
                cancelled = request_id in self._cancelled
                self._cancelled.discard(request_id)
        if not cancelled:
            if error is None:
                self._reply(request_id, result)
            else:
                self._error(request_id, INVALID_PARAMS, error)

    def _started(self, request_id: object, job_id: str) -> None:
        with self._calls_lock:
            self._calls[request_id] = job_id
            late = request_id in self._cancelled
        if late:
            self.manager.cancel(job_id)

    def _progress(self, token: object) -> Progress | None:
        if token is None:
            return None
        return lambda progress, message: self._send(
            {
                "method": "notifications/progress",
                "params": {
                    "progressToken": token,
                    "progress": progress,
                    "message": message,
                },
            }
        )


class InvalidParams(Exception):
    """A request whose parameters are malformed: a JSON-RPC error, not a tool
    result."""


__all__ = ["INSTRUCTIONS", "McpServer", "McpTools", "PROTOCOL_VERSIONS", "find"]
