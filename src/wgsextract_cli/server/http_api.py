"""The HTTP/JSON front end: ``/v1`` on 127.0.0.1, with a bearer token.

Every request but ``GET /v1/health`` needs ``Authorization: Bearer <token>``;
requests naming another host (DNS rebinding) or sent from a web page of
another origin are refused, and so are POST bodies that aren't JSON.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any
from urllib.parse import SplitResult, parse_qs, urlsplit

from wgsextract_cli import __version__

from . import job_api, job_batch, preflight, public_downloads, working_copies
from .http_limits import LimitedHandler, LimitedHTTPServer
from .http_request import (
    body_length,
    check_request,
    decode_body,
    drain_unread_body,
    read_json_body,
    read_request_body,
    require_empty_body,
    require_json,
)
from .job_api import MAX_WAIT_SECONDS as MAX_WAIT_SECONDS
from .job_ids import require_job
from .job_logs import job_log_openapi, read_job_log, serve_raw_log
from .job_origin import ORIGIN_HEADER, submitted_origin
from .job_paths import require_uuid4
from .job_record import JobSnapshot
from .job_rerun_plan import describe_rerun
from .jobs import JobManager
from .library_http import (
    BROWSE_PATH,
    LIBRARY_PATH,
    LIBRARY_ROUTES,
    MUTATION_PREFIX,
    library_paths,
)
from .library_photo import require_photo_upload_headers, upload_person_photo
from .library_scan_jobs import LibraryScans
from .library_suggest_http import ComparisonSlot
from .listener import (
    advertised_listener_url,
    exact_headers,
    local_hosts,
    parse_listener,
)
from .operations import PathGuard, RequestError, find, operations
from .queries import QUERIES
from .transport import Health, Index, Operations
from .transport import Job as JobView

SSE_KEEPALIVE_SECONDS = 15.0
INTERNAL_ERROR = "Internal server error."


class Server(LimitedHTTPServer):
    def __init__(
        self,
        port: int,
        token: str,
        manager: JobManager,
        guard: PathGuard,
        *,
        desktop_token: str | None = None,
        browse_guard: PathGuard | None = None,
        mygenomes_root: Path | None = None,
        listen: str = "127.0.0.1",
        allowed_hosts: frozenset[str] = frozenset(),
        allowed_origins: frozenset[str] = frozenset(),
        viewer_files: bool = False,
        public_url: str | None = None,
        max_connections: int = 32,
        header_timeout_seconds: float = 10.0,
        comparison_slot: ComparisonSlot | None = None,
    ) -> None:
        listener = parse_listener(listen, port)
        if (not listener.loopback or viewer_files) and not token.strip():
            raise ValueError(
                "Non-loopback listening and viewer files require bearer token authentication."
            )
        if not listener.loopback and not allowed_hosts:
            raise ValueError("Non-loopback listening requires server.allowed_hosts.")
        self.loopback = listener.loopback
        self.browse_guard = browse_guard if browse_guard is not None else PathGuard(())
        from .library_registry import LibraryRegistry

        self.library_registry = LibraryRegistry(
            manager.directory.parent / "library.json",
            mygenomes_root=mygenomes_root,
        )
        if self.loopback and token.strip() and mygenomes_root is not None:
            self.library_registry.migrate_mygenomes()
        self.comparison_slot = (
            comparison_slot if comparison_slot is not None else ComparisonSlot()
        )
        self.library_scans = LibraryScans()
        self.allowed_hosts = exact_headers(tuple(allowed_hosts), origins=False)
        self.allowed_origins = exact_headers(tuple(allowed_origins), origins=True)
        self.viewer_files = viewer_files
        self.public_url = advertised_listener_url(
            public_url, loopback=self.loopback, allowed_hosts=self.allowed_hosts
        )
        if ":" in listener.address:
            self.address_family = socket.AF_INET6
        self._cache_janitor: working_copies.CacheJanitor | None = None
        super().__init__(
            (listener.address, listener.port),
            Handler,
            max_connections=max_connections,
            header_timeout_seconds=header_timeout_seconds,
        )
        self.token = token
        self.manager = manager
        self.desktop_token = (
            desktop_token
            if self.loopback
            and desktop_token != token
            and not (allowed_hosts or allowed_origins or viewer_files or public_url)
            else None
        )
        self.guard = guard
        self._wait_slots = BoundedSemaphore(max(1, max_connections // 2))
        self._cache_janitor = working_copies.CacheJanitor(
            manager.config_path, manager.working_copy_overrides
        )

    @contextmanager
    def wait_slot(self, *, needed: bool = True) -> Iterator[None]:
        if not needed:
            yield
            return
        if not self._wait_slots.acquire(blocking=False):
            raise RequestError(503, "busy", "Too many active job streams or waits.")
        try:
            yield
        finally:
            self._wait_slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that drops its connection (Windows resets idle keep-alive
        # connections) isn't a server error worth a traceback.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        try:
            if self._cache_janitor is not None:
                self._cache_janitor.close()
            self.comparison_slot.close()
            self.library_scans.close()
            self.library_registry.close()
        finally:
            super().server_close()

    @property
    def url(self) -> str:
        return self.public_url or self.bind_url

    @property
    def bind_url(self) -> str:
        host = str(self.server_address[0])
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{self.server_address[1]}"

    @property
    def hosts(self) -> frozenset[str]:
        if not self.loopback:
            return self.allowed_hosts
        return local_hosts(self.server_address[1]) | frozenset(
            {self.bind_url.removeprefix("http://")}
        )


def job_view(job: JobSnapshot, query: dict[str, list[str]]) -> JobView:
    return job.view(full=_flag(query, "full"))


_flag = job_api.flag


Route = Callable[["Handler", re.Match[str], dict[str, list[str]]], None]


class Handler(LimitedHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    server_version = f"wgsextract/{__version__}"
    _response_status = 200
    desktop_session = False

    # Plumbing ---------------------------------------------------------------

    def log_message(self, format: str, *args: Any) -> None:
        logging.debug("HTTP %s", format % args)

    def end_headers(self) -> None:
        if self._response_status >= 200:
            self.response_started = True
        super().end_headers()

    def send_response_only(self, code: int, message: str | None = None) -> None:
        self._response_status = code
        super().send_response_only(code, message)

    def abort_response(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def send_safe_header(self, name: str, value: str) -> None:
        self.send_header(
            name.replace("\r", "").replace("\n", ""),
            value.replace("\r", "").replace("\n", ""),
        )

    def _send_json(self, status: int, body: object, **headers: str) -> None:
        data = json.dumps(body, separators=(",", ":"), default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers.items():
            self.send_safe_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_error(self, error: RequestError, *, drain: bool = True) -> None:
        if self.response_started:
            self.abort_response()
            return
        # The request's body may be unread: don't parse it as the next request.
        self.close_connection = True
        headers = {"Connection": "close"}
        origin = self.headers.get("Origin")
        if (
            self.path.split("?", 1)[0] == "/v1/viewer-file"
            and self.server.viewer_files
            and self.headers.get("Host") in self.server.hosts
            and origin in self.server.allowed_origins
            and len(self.headers.get_all("Host", [])) == 1
            and len(self.headers.get_all("Origin", [])) == 1
            and origin is not None
        ):
            headers["Access_Control_Allow_Origin"] = origin
            headers["Vary"] = "Origin"
        if error.status == 401:
            headers["WWW_Authenticate"] = "Bearer"
        self._send_json(error.status, error.to_dict(), **headers)
        if drain:
            drain_unread_body(self)

    def _check_request(self, path: str, *, preflight: bool = False) -> None:
        check_request(self, path, preflight=preflight)

    def _request_url(self) -> SplitResult:
        try:
            return urlsplit(self.path)
        except ValueError:
            raise RequestError(400, "usage", "Invalid request URL.") from None

    def handle_expect_100(self) -> bool:
        try:
            path = self._request_url().path
            self._check_request(path)
            for method, pattern, route in ROUTES:
                if method == self.command and pattern.fullmatch(path):
                    if route is Handler.rerun_job:
                        require_empty_body(self.headers)
                    elif route is upload_person_photo:
                        require_photo_upload_headers(self.headers)
                    elif method == "POST" and body_length(self.headers):
                        require_json(self.headers)
                    return super().handle_expect_100()
            raise RequestError(404, "not_found", "No matching route.")
        except RequestError as error:
            self._send_error(error, drain=False)
        return False

    def _dispatch(self, method: str) -> None:
        try:
            try:
                url = self._request_url()
                query = parse_qs(
                    url.query,
                    keep_blank_values=url.path
                    in (BROWSE_PATH, LIBRARY_PATH, "/v1/jobs")
                    or url.path.startswith(MUTATION_PREFIX),
                )
                self._check_request(url.path)
                for route_method, pattern, route in ROUTES:
                    match = pattern.fullmatch(url.path)
                    if match and route_method == method:
                        route(self, match, query)
                        return
                raise RequestError(404, "not_found", f"No route {method} {url.path}.")
            except RequestError as e:
                self._send_error(e)
            except (ConnectionError, TimeoutError):
                raise
            except Exception:
                logging.exception("%s request failed", method)
                self._send_error(RequestError(500, "internal", INTERNAL_ERROR))
        except (ConnectionError, TimeoutError):
            # The client went away (closed, reset or aborted); nobody to answer.
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def list_working_copies(
        self, match: re.Match[str], query: dict[str, list[str]]
    ) -> None:
        if not self.server.loopback:
            raise RequestError(
                404,
                "not_found",
                "Working copies are only available on the local server.",
            )
        self._send_json(
            200,
            working_copies.inventory(
                self.server.manager.config_path,
                self.server.guard,
                self.server.manager.working_copy_overrides,
            ),
        )

    def remove_working_copy(
        self, match: re.Match[str], query: dict[str, list[str]]
    ) -> None:
        if not self.server.loopback:
            raise RequestError(
                404,
                "not_found",
                "Working copies are only available on the local server.",
            )
        self._send_json(
            200,
            working_copies.remove(
                self.server.manager.config_path,
                self.server.guard,
                match["id"],
                self.server.manager.working_copy_overrides,
            ),
        )

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        from .viewer_http import preflight

        preflight(self)

    def viewer_file(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        from .viewer_http import serve_file

        serve_file(self, query)

    # Routes ----------------------------------------------------------------

    def health(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(200, Health(ok=True, version=__version__))

    def index(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(
            200,
            Index(
                name="wgsextract",
                version=__version__,
                ops="/v1/ops",
                jobs="/v1/jobs",
                openapi="/v1/openapi.json",
                lookups=[f"/v1/{q.route}" for q in QUERIES.values()],
                allowed_paths=[str(p) for p in self.server.guard.roots],
            ),
        )

    def openapi(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(
            200,
            openapi_document(
                self.server.url, health_requires_auth=not self.server.loopback
            ),
        )

    def lookup(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        (lookup,) = (q for q in QUERIES.values() if q.route == match["route"])
        arguments = lookup.from_query_string(query)
        self._send_json(200, lookup.run(self.server.guard, arguments))

    def job_artifact(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        job = self._job(match)
        kind = match["route"]
        variants = kind == "variants"
        roles = {"variant_database", "variant_table"} if variants else {"report_json"}
        outputs = (job.view().get("result") or {}).get("outputs")
        paths = query.get("path", [])
        if (
            job.status != "succeeded"
            or job.op != ("vcf/export" if variants else "report")
            or len(paths) != 1
            or not isinstance(outputs, list)
            or not any(
                isinstance(row, dict)
                and row.get("exists")
                and row.get("role") in roles
                and paths[0] == (row.get("canonical_path") or row.get("path"))
                for row in outputs
            )
        ):
            raise RequestError(404, "not_found", "This job did not save that result.")
        guard = self.server.manager.saved_output_guard(
            self.server.guard, job, desktop_session=self.desktop_session
        )
        lookup = QUERIES["query_variants" if variants else "report_section"]
        self._send_json(200, lookup.run(guard, lookup.from_query_string(query)))

    def list_ops(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(
            200, Operations(ops=[op.describe() for op in operations().values()])
        )

    def describe_op(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        op = find(match["op"])
        self._send_json(200, op.describe_http(self.server.guard.allow_destructive))

    def system(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        self._send_json(200, preflight.capabilities())

    def estimate(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        body = read_json_body(self)
        job_id = self.headers.get("X-WGSE-Job-ID")
        if job_id is not None:
            require_uuid4(job_id)
        origin = submitted_origin(
            self.headers.get("X-WGSE-Origin"),
            local=self.server.loopback and bool(self.server.token),
            op=body.get("op", "")
            if isinstance(body, dict) and isinstance(body.get("op"), str)
            else "",
        )
        self._send_json(
            200,
            preflight.estimate(
                body,
                self.server.guard,
                self.server.manager,
                job_id=job_id,
                origin=origin,
                variant_verdicts=self.server.library_registry.variant_verdicts,
                desktop_session=self.desktop_session,
                check_dependencies=query.get("check_dependencies") == ["1"],
                caller_checks=self.server.loopback
                and query.get("caller_checks") == ["1"],
            ),
        )

    def run_op(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        # Closing with unread POST data can reset the connection before the
        # client receives the conflict. Read the body without validating JSON yet.
        raw = read_request_body(self)
        job_id = self.headers.get("X-WGSE-Job-ID")
        if job_id is not None:
            self.server.manager.check_job_id(job_id)
        op = find(match["op"])
        wait = job_api.wait_seconds(query)
        params = decode_body(raw, self.headers)
        card = _flag(query, "card") if "card" in query else None
        origin = submitted_origin(
            self.headers.get("X-WGSE-Origin"),
            local=self.server.loopback and bool(self.server.token),
            op=op.name,
        )
        with self.server.wait_slot(needed=bool(wait)):
            job = self.server.manager.submit(
                op,
                params,
                guard=self.server.guard,
                card=card,
                job_id=job_id,
                origin=origin,
                allow_online_only=_flag(query, "allow_online_only"),
                online_only_digest=job_api.online_only_digest(query),
                desktop_session=self.desktop_session,
            )
            if wait:
                job = self.server.manager.wait(job.id, wait) or job
        self._send_json(200 if job.done else 202, job_view(job, query))

    def public_download(
        self, match: re.Match[str], query: dict[str, list[str]]
    ) -> None:
        public_downloads.serve_public_download(self)

    def _job(self, match: re.Match[str]) -> JobSnapshot:
        return require_job(self.server.manager, match["id"])

    def list_jobs(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        server = self.server
        jobs = job_api.list_jobs(
            server.manager,
            query,
            guard=server.guard if server.loopback else None,
            authenticated=bool(server.token),
            include_inputs=self.headers.get("X-WGSE-Job-Inputs") == "1",
            desktop_session=self.desktop_session,
        )
        self._send_json(200, jobs)

    def job_history_usage(
        self, match: re.Match[str], query: dict[str, list[str]]
    ) -> None:
        self._send_json(200, self.server.manager.history_usage())

    def get_job(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        job = self._job(match)
        wait = job_api.wait_seconds(query)
        if wait and not job.done:
            with self.server.wait_slot():
                job = self.server.manager.wait(job.id, wait) or job
        local_invocation = (
            self.server.loopback and self.headers.get("X-WGSE-Job-Invocation") == "1"
        )
        view = job.view(
            full=_flag(query, "full"),
            invocation=local_invocation,
            inputs=(
                self.server.loopback
                and bool(self.server.token)
                and self.headers.get("X-WGSE-Job-Inputs") == "1"
            ),
        )
        if not self.desktop_session:
            view.pop("output_fallback", None)
        self._send_json(200, view)

    def job_coverage(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        from .coverage_results import OPERATIONS, coverage_outcome
        from .library_lineage import lineage_path_resolver

        if query:
            raise RequestError(
                400, "usage", "Coverage results do not accept parameters."
            )
        if not self.server.loopback:
            raise RequestError(
                403,
                "coverage_local_only",
                "Coverage results are available on this computer.",
            )
        snapshot = self._job(match)
        job = snapshot.view(full=True)
        if job["op"] not in OPERATIONS:
            raise RequestError(
                404, "no_coverage_result", "This job did not calculate coverage."
            )
        guard = self.server.manager.saved_output_guard(
            self.server.guard, snapshot, desktop_session=self.desktop_session
        )
        self._send_json(
            200, coverage_outcome(job, lineage_path_resolver(map(str, guard.roots)))
        )

    def cancel_job(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        job = self.server.manager.cancel(match["id"], strict=True)
        assert job is not None
        self._send_json(200 if job.done else 202, job_view(job, query))

    def rerun_job(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        require_empty_body(self.headers)
        new = job_api.rerun(
            self.server.manager,
            self.server.guard,
            self._job(match),
            query,
            desktop_session=self.desktop_session,
        )
        self._send_json(202, job_view(new, query))

    def rerun_plan(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        job = self._job(match)
        self._send_json(
            200,
            describe_rerun(
                job,
                self.server.manager.saved_output_guard(
                    self.server.guard, job, desktop_session=self.desktop_session
                ),
                review=_flag(query, "download"),
                allow_online_only=_flag(query, "allow_online_only"),
                online_only_digest=job_api.online_only_digest(query),
            ),
        )

    def alternate_output(
        self, match: re.Match[str], query: dict[str, list[str]]
    ) -> None:
        from .job_recovery import alternate_output

        body = read_json_body(self)
        status, response = alternate_output(
            self.server.manager,
            self.server.guard,
            self._job(match),
            body,
            check=_flag(query, "check"),
            job_id=self.headers.get("X-WGSE-Job-ID"),
            allow_online_only=_flag(query, "allow_online_only"),
            online_only_digest=job_api.online_only_digest(query),
        )
        self._send_json(status, response)

    def job_log(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        job = self._job(match)
        if job.origin is not None and not self.server.loopback:
            raise RequestError(
                403,
                "bad_host",
                "Job logs with local submission details require loopback.",
            )
        path = self.server.manager.log_root / f"{job.id}.log"
        if "raw" in query or self.command == "HEAD":
            if query != {"raw": ["1"]}:
                raise RequestError(400, "usage", "Raw log requests accept only raw=1.")
            serve_raw_log(self, path)
            return
        try:
            tail = int(query.get("tail", ["200"])[-1])
            max_bytes = int(query.get("max_bytes", ["0"])[-1])
            if tail < 0 or max_bytes < 0:
                raise ValueError
        except ValueError:
            raise RequestError(
                400, "usage", "tail and max_bytes must be nonnegative integers."
            ) from None
        with read_job_log(path, tail, max_bytes) as (
            chunks,
            truncated,
        ):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-WGSE-Log-Truncated", "1" if truncated else "0")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(chunk)

    def job_events(self, match: re.Match[str], query: dict[str, list[str]]) -> None:
        """Server-sent events: each event's ``id`` is its ``seq``; the stream
        ends after the job's final status. ``Last-Event-ID`` resumes."""
        job = self._job(match)
        with self.server.wait_slot():
            self._stream_events(job)

    def _stream_events(self, job: JobSnapshot) -> None:
        try:
            after = int(self.headers.get("Last-Event-ID") or 0)
        except ValueError:
            after = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        while True:
            events, finished = self.server.manager.events(
                job.id, after, SSE_KEEPALIVE_SECONDS
            )
            for event in events:
                after = event["seq"]
                data = json.dumps(event, separators=(",", ":"))
                self.wfile.write(
                    f"id: {after}\nevent: {event['type']}\ndata: {data}\n\n".encode()
                )
            if not events:
                self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            # The final status event is recorded together with the job finishing.
            if finished:
                return


_OP = r"(?P<op>[a-z0-9-]+(?:/[a-z0-9-]+)*)"
_ID = r"(?P<id>[A-Za-z0-9-]+)"
ROUTES: list[tuple[str, re.Pattern[str], Route]] = [
    (method, re.compile(pattern), route)
    for method, pattern, route in (
        ("GET", "/v1/health", Handler.health),
        *LIBRARY_ROUTES,
        ("GET", "/v1/viewer-file", Handler.viewer_file),
        ("HEAD", "/v1/viewer-file", Handler.viewer_file),
        ("GET", "/v1/?", Handler.index),
        ("GET", "/v1/openapi.json", Handler.openapi),
        ("GET", "/v1/ops", Handler.list_ops),
        ("GET", "/v1/system", Handler.system),
        ("POST", "/v1/estimate", Handler.estimate),
        ("POST", public_downloads.PATH, Handler.public_download),
        ("GET", f"/v1/ops/{_OP}", Handler.describe_op),
        ("POST", f"/v1/ops/{_OP}", Handler.run_op),
        ("GET", "/v1/jobs", Handler.list_jobs),
        ("POST", job_batch.PATH, job_batch.submit),
        ("GET", "/v1/job-history", Handler.job_history_usage),
        ("POST", "/v1/job-history/remove", job_api.remove_history_batch),
        ("DELETE", f"/v1/job-history/{_ID}", job_api.remove_history_entry),
        ("GET", "/v1/working-copies", Handler.list_working_copies),
        (
            "DELETE",
            r"/v1/working-copies/(?P<id>[a-f0-9]{64})",
            Handler.remove_working_copy,
        ),
        ("GET", f"/v1/jobs/{_ID}", Handler.get_job),
        ("GET", f"/v1/jobs/{_ID}/coverage", Handler.job_coverage),
        ("GET", f"/v1/jobs/{_ID}/(?P<route>variants|report)", Handler.job_artifact),
        ("DELETE", f"/v1/jobs/{_ID}", Handler.cancel_job),
        ("POST", f"/v1/jobs/{_ID}/rerun", Handler.rerun_job),
        ("GET", f"/v1/jobs/{_ID}/rerun", Handler.rerun_plan),
        ("POST", f"/v1/jobs/{_ID}/alternate-output", Handler.alternate_output),
        ("GET", f"/v1/jobs/{_ID}/log", Handler.job_log),
        ("HEAD", f"/v1/jobs/{_ID}/log", Handler.job_log),
        ("GET", f"/v1/jobs/{_ID}/events", Handler.job_events),
        ("GET", "/v1/(?P<route>manifest|variants|report)", Handler.lookup),
    )
]


# OpenAPI ---------------------------------------------------------------------


_JOB_ID = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}


_DELETES = (
    " It can delete data it didn't make, so the server refuses it (403 "
    "destructive) unless started with `serve --allow-destructive`."
)


def openapi_document(
    server_url: str = "http://127.0.0.1", *, health_requires_auth: bool = False
) -> dict[str, Any]:
    """The OpenAPI 3.1 description of the HTTP API, generated from the API's
    Params classes."""
    from .transport_schema import errors as _errors
    from .transport_schema import response as _response
    from .transport_schema import response_schemas
    from .viewer_http import openapi_path

    schemas: dict[str, Any] = response_schemas()
    paths = library_paths(_response, _errors)
    paths["/v1/viewer-file"] = openapi_path()
    paths[job_batch.PATH] = job_batch.contract(
        _errors(400, 401, 403, 409, 411, 413, 415, 503)
    )
    paths["/v1/estimate"] = preflight.openapi_path(
        _response("Readiness and estimates", "Estimate"),
        _errors(400, 401, 403, 404, 411, 413, 415),
    )
    paths[public_downloads.PATH] = public_downloads.openapi_path(
        _response("Offline public download disclosure", "DownloadRerun"),
        _response("New download job", "Job"),
        _errors(400, 401, 403, 409, 411, 413, 415, 503),
    )
    paths["/v1/jobs/{id}/alternate-output"] = job_api.alternate_output_path(
        _JOB_ID,
        _response("Preflight", "Estimate"),
        _response("New job", "Job"),
        _errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
    )
    for op in operations().values():
        name = op.params.__name__
        schemas[name] = op.schema()
        paths[f"/v1/ops/{op.name}"] = {
            "get": {
                "operationId": f"describe_{op.tool_name}",
                "summary": f"Describe {op.command}",
                "responses": {
                    "200": _response(
                        "The operation and its params", "OperationDescription"
                    )
                },
            },
            "post": {
                "operationId": op.tool_name,
                "summary": op.summary,
                "description": op.describe_run() + (_DELETES if op.may_delete else ""),
                "parameters": [
                    job_api.WAIT,
                    job_api.FULL,
                    ORIGIN_HEADER,
                    job_api.CARD,
                    job_api.ALLOW_ONLINE_ONLY,
                    job_api.ONLINE_ONLY_DIGEST,
                    {
                        "name": "X-WGSE-Job-ID",
                        "in": "header",
                        "description": "Client-generated lowercase UUIDv4. Use GET /v1/jobs/{id} "
                        "to recover the original job after losing the response.",
                        "schema": {"type": "string", "format": "uuid"},
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{name}"}
                        }
                    },
                },
                "responses": {
                    "200": _response("Finished within ?wait", "Job"),
                    "202": _response("Queued or running", "Job"),
                    **_errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
                },
            },
        }
    for lookup in QUERIES.values():
        paths[f"/v1/{lookup.route}"] = {
            "get": {
                "operationId": lookup.name,
                "summary": lookup.summary,
                "description": "Read-only; array parameters are comma-separated.",
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "required": name in lookup.required,
                        "schema": spec,
                        **({"explode": False} if spec["type"] == "array" else {}),
                    }
                    for name, spec in lookup.properties.items()
                ],
                "responses": {
                    "200": (
                        _response("The answer", "VariantPage")
                        if lookup.name == "query_variants"
                        else {
                            "description": "The loaded document (not fully validated)",
                            "content": {
                                "application/json": {"schema": {"type": "object"}}
                            },
                        }
                    ),
                    **_errors(400, 401, 403, 404),
                    **(_errors(413) if lookup.name != "query_variants" else {}),
                },
            }
        }
    paths.update(
        {
            "/v1/jobs": job_api.list_contract(_errors(400, 401, 403)),
            "/v1/working-copies": {
                "get": {
                    "operationId": "list_working_copies",
                    "summary": "List working copies (local server only)",
                    "responses": {
                        "200": _response("Allowed working copies", "WorkingCopies"),
                        **_errors(401, 404),
                    },
                },
            },
            "/v1/working-copies/{id}": {
                "delete": {
                    "operationId": "remove_working_copy",
                    "summary": "Remove an idle working copy (local server only)",
                    "parameters": [
                        {
                            **_JOB_ID,
                            "schema": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                        }
                    ],
                    "responses": {
                        "200": _response("Working copy removed", "WorkingCopyRemoved"),
                        **_errors(401, 404, 409),
                    },
                },
            },
            **job_api.job_history_paths(_JOB_ID, _response, _errors),
            "/v1/jobs/{id}": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "get_job",
                    "summary": "A job, with its result once finished",
                    "parameters": [
                        job_api.WAIT,
                        job_api.FULL,
                        job_api.INPUTS_HEADER,
                        {
                            "name": "X-WGSE-Job-Invocation",
                            "in": "header",
                            "description": "Set to 1 on loopback to include the recorded CLI invocation, if available.",
                            "schema": {"type": "string", "enum": ["1"]},
                        },
                    ],
                    "responses": {
                        "200": _response("The job", "Job"),
                        **_errors(400, 401, 404, 503),
                    },
                },
                "delete": {
                    "operationId": "cancel_job",
                    "summary": "Cancel a queued or running job",
                    "parameters": [job_api.FULL],
                    "responses": {
                        "200": _response("Cancelled", "Job"),
                        "202": _response("Cancelling", "Job"),
                        **_errors(401, 404, 409),
                    },
                },
            },
            "/v1/jobs/{id}/coverage": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "job_coverage",
                    "summary": "Read a source-verified coverage job and its bounded TSV depth bands",
                    "responses": {
                        "200": _response("Coverage outcome", "CoverageOutcome"),
                        **_errors(400, 401, 403, 404, 409),
                    },
                },
            },
            "/v1/jobs/{id}/rerun": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "rerun_plan",
                    "summary": "Describe a guarded public download or offline rerun",
                    "parameters": [
                        job_api.REVIEW_DOWNLOAD,
                        job_api.ALLOW_ONLINE_ONLY,
                        job_api.ONLINE_ONLY_DIGEST,
                    ],
                    "responses": {
                        "200": job_api.PLAN_RESPONSE,
                        **_errors(401, 403, 404, 409),
                    },
                },
                "post": {
                    "operationId": "rerun_job",
                    "summary": "Run a job's params again; long workflows resume "
                    "from their completed steps",
                    "description": "Send an empty request body.",
                    "parameters": [
                        job_api.FULL,
                        job_api.RESUME,
                        job_api.OFFLINE,
                        job_api.DOWNLOAD,
                        job_api.LARGE_DOWNLOAD,
                        job_api.DOWNLOAD_PLAN,
                        job_api.NETWORK,
                        job_api.ALLOW_ONLINE_ONLY,
                        job_api.ONLINE_ONLY_DIGEST,
                    ],
                    "responses": {
                        "202": _response("The new job", "Job"),
                        **_errors(400, 401, 403, 404, 409, 413),
                    },
                },
            },
            "/v1/jobs/{id}/events": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "job_events",
                    "summary": "Progress as server-sent events (status, progress); "
                    "ends after the final status",
                    "responses": {
                        "200": {
                            "description": "An event stream",
                            "content": {
                                "text/event-stream": {
                                    "schema": {"type": "string"},
                                    "x-event-schema": {
                                        "$ref": "#/components/schemas/JobEvent"
                                    },
                                },
                            },
                        },
                        **_errors(400, 401, 404, 503),
                    },
                },
            },
            "/v1/jobs/{id}/log": job_log_openapi(
                _JOB_ID, _errors(400, 401, 403, 404, 503)
            ),
        }
    )
    for path, name, model in (
        ("/v1/health", "health", "Health"),
        ("/v1/", "index", "Index"),
        ("/v1/ops", "list_ops", "Operations"),
        ("/v1/system", "system_capabilities", "Capabilities"),
    ):
        paths[path] = {
            "get": {
                "operationId": name,
                "responses": {"200": _response("The answer", model)},
                **(
                    {"security": []}
                    if name == "health" and not health_requires_auth
                    else {}
                ),
            }
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "WGS Extract",
            "version": __version__,
            "description": "The [typed WGS Extract API]"
            "(https://wgsextract.github.io/wgsextract-cli/api.html) over local "
            "HTTP: operations run as jobs. See docs/server.md.",
        },
        "servers": [{"url": server_url}],
        "security": [{"bearer": []}],
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
        },
    }
