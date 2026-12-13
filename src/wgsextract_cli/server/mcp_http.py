"""MCP over streamable HTTP (``wgsextract serve --mcp-transport http``).

The official MCP Python SDK (the optional ``mcp`` package) speaks the
transport; the tools are :class:`~.mcp_server.McpTools`, as on stdio. The
endpoint is ``/mcp`` on 127.0.0.1 only, and every request needs the
per-launch bearer token and a local Host and Origin, as the HTTP API does.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import socket
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any, cast

from wgsextract_cli import __version__
from wgsextract_cli.core import stop
from wgsextract_cli.core.execution_context import context_thread
from wgsextract_cli.core.utils import MissingDependencyError
from wgsextract_cli.policy import load_default_policy

from .http_request import MAX_BODY_BYTES
from .listener import check_headers, check_singletons, local_hosts
from .mcp_server import INSTRUCTIONS, InvalidParams, McpTools
from .operations import RequestError

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

_POLICY_LIMITS = load_default_policy().limits
PATH = "/mcp"
MAX_CONCURRENCY = _POLICY_LIMITS.http.max_concurrency
KEEP_ALIVE_SECONDS = 5
INPUT_TIMEOUT_SECONDS = _POLICY_LIMITS.mcp.input_timeout_seconds

SDK_RANGE = ">=2.3,<3"


def require_sdk() -> None:
    """Stop with a clear error unless a supported MCP SDK is installed."""
    try:
        # The 2.x interfaces build_app uses; 1.x lacks them.
        import mcp.server.context  # noqa: F401
        import mcp.server.lowlevel  # noqa: F401
        import mcp.server.transport_security  # noqa: F401
        import mcp.shared.exceptions  # noqa: F401
        import mcp_types  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError as e:
        raise MissingDependencyError(
            f"MCP over HTTP needs the optional 'mcp' package {SDK_RANGE} (the "
            "official MCP Python SDK), which is not installed, or too old, for "
            f"{sys.executable}. Install it into that environment (pip install "
            "'wgsextract-cli[mcp]', or pixi run -e mcp from a source checkout), "
            "or use MCP over stdio (--mcp-transport stdio), which needs nothing "
            f"extra. ({e})"
        ) from e


def listen(port: int) -> socket.socket:
    """A socket listening on 127.0.0.1:``port`` (0: any free port)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform != "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    return sock


class _Guard:
    """ASGI middleware refusing requests without the token, or naming another
    host or origin, before the SDK sees them."""

    def __init__(self, app: ASGIApp, token: str, hosts: frozenset[str]) -> None:
        self.app = app
        self.token = token
        self.hosts = hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            from starlette.datastructures import Headers
            from starlette.responses import JSONResponse

            headers = Headers(scope=scope)
            try:
                check_singletons(headers.getlist)
                check_headers(headers.get, self.hosts, self.token, "mcp.json")
            except RequestError as e:
                extra = {"WWW-Authenticate": "Bearer"} if e.status == 401 else {}
                expects_continue = scope["http_version"] == "1.1" and any(
                    item.strip().lower() == "100-continue"
                    for value in headers.getlist("Expect")
                    for item in value.split(",")
                )
                if expects_continue:
                    # The client may be waiting for permission to send its body.
                    extra["Connection"] = "close"
                response = JSONResponse(
                    e.to_dict(),
                    e.status,
                    headers={"Cache-Control": "no-store", **extra},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _ToolCalls:
    def __init__(self) -> None:
        self._running = 0
        self._condition = threading.Condition()

    def wait(self) -> None:
        with self._condition:
            self._condition.wait_for(lambda: not self._running)

    def start(self, call: Callable[[], None]) -> None:
        def tracked_call() -> None:
            try:
                call()
            finally:
                with self._condition:
                    self._running -= 1
                    self._condition.notify_all()

        with self._condition:
            self._running += 1
            try:
                # AnyIO's worker threads are non-daemon, even with abandon_on_cancel.
                context_thread(tracked_call, name="mcp-http-tool", daemon=True).start()
            except BaseException:
                self._running -= 1
                raise


async def _run_call(
    run: Callable[[], dict[str, Any]], calls: _ToolCalls
) -> dict[str, Any]:
    from anyio.to_thread import current_default_thread_limiter

    loop = asyncio.get_running_loop()
    limiter = current_default_thread_limiter()
    borrower = object()
    await limiter.acquire_on_behalf_of(borrower)
    result: Future[dict[str, Any]] = Future()
    result.set_running_or_notify_cancel()

    def call() -> None:
        try:
            result.set_result(run())
        except BaseException as error:
            result.set_exception(error)
        finally:
            # A cancelled request still uses capacity until its tool returns.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(limiter.release_on_behalf_of, borrower)

    try:
        calls.start(call)
    except BaseException:
        limiter.release_on_behalf_of(borrower)
        raise
    return await asyncio.wrap_future(result)


def build_app(tools: McpTools, token: str, port: int, calls: _ToolCalls) -> ASGIApp:
    """The ASGI app serving ``tools`` at ``/mcp`` to clients with ``token``."""
    import anyio
    import mcp_types as types
    from mcp.server.context import ServerRequestContext
    from mcp.server.lowlevel import Server
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.shared.exceptions import MCPError

    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[types.Tool.model_validate(tool) for tool in tools.list()]
        )

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        jobs: list[str] = []
        cancelled = False
        lock = threading.Lock()
        loop = asyncio.get_running_loop()

        def started(job_id: str) -> None:
            # A job submitted after the call was cancelled is cancelled at once.
            with lock:
                jobs.append(job_id)
                late = cancelled
            if late:
                tools.manager.cancel(job_id)

        def progress(step: int, message: str) -> None:
            report = ctx.session.report_progress(step, None, message)
            try:
                try:
                    update = asyncio.run_coroutine_threadsafe(report, loop)
                except RuntimeError:
                    report.close()
                    raise
                update.result()
            except Exception:  # the call was cancelled or the client left
                logging.debug("MCP progress not sent", exc_info=True)

        run: Callable[[], dict[str, Any]] = functools.partial(
            tools.call,
            params.name,
            {} if params.arguments is None else params.arguments,
            progress=progress,
            started=started,
        )
        try:
            # Tools can take minutes; the job keeps the thread, not the loop.
            result = await _run_call(run, calls)
        except InvalidParams as e:
            raise MCPError(types.INVALID_PARAMS, str(e)) from None
        except anyio.get_cancelled_exc_class():
            # notifications/cancelled, or the client went away.
            with lock:
                cancelled = True
                submitted = list(jobs)
            for job_id in submitted:
                tools.manager.cancel(job_id)
            raise
        return types.CallToolResult.model_validate(result)

    server: Server[Any] = Server(
        "wgsextract",
        version=__version__,
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    hosts = local_hosts(port)
    app = server.streamable_http_app(
        streamable_http_path=PATH,
        max_request_body_size=MAX_BODY_BYTES,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=sorted(hosts),
            allowed_origins=[f"http://{host}" for host in sorted(hosts)],
        ),
    )
    return _Guard(app, token, hosts)


def _http_protocol() -> type[asyncio.Protocol]:
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class HttpTransport:
        def __init__(
            self, transport: asyncio.Transport, close_response: Callable[[], None]
        ) -> None:
            self.raw = transport
            self.close_response = close_response
            self.draining = False

        def __getattr__(self, name: str) -> Any:
            return getattr(self.raw, name)

        def close(self) -> None:
            self.close_response()

        def is_closing(self) -> bool:
            return self.draining or self.raw.is_closing()

    # Uvicorn is installed in dev, but its base class is Any in the lint environment.
    class TimedHttp(H11Protocol):  # type: ignore[misc, unused-ignore]
        _input_deadline: asyncio.TimerHandle | None = None
        _sending_bad_request = False
        _http_transport: HttpTransport

        def _arm_input_deadline(self) -> None:
            self._cancel_input_deadline()
            self._input_deadline = self.loop.call_later(
                INPUT_TIMEOUT_SECONDS, self._http_transport.raw.close
            )

        def _cancel_input_deadline(self) -> None:
            if self._input_deadline is not None:
                self._input_deadline.cancel()
                self._input_deadline = None

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self._http_transport = HttpTransport(
                cast(asyncio.Transport, transport), self._close_response
            )
            super().connection_made(cast(asyncio.Transport, self._http_transport))
            self._arm_input_deadline()

        def _close_response(self) -> None:
            wrapped = self._http_transport
            if wrapped.is_closing():
                return
            transport = wrapped.raw
            unread_body = self.cycle is not None and (
                self.cycle.response_complete and self.cycle.more_body
            )
            if not (self._sending_bad_request or unread_body) or not (
                transport.can_write_eof()
            ):
                transport.close()
                return
            # Flush the response and send FIN without closing the read side.
            # A full close with an upload in flight can lose the response to RST.
            try:
                transport.write_eof()
            except OSError:
                transport.close()
                return
            wrapped.draining = True
            transport.resume_reading()
            if self._input_deadline is None:
                self._arm_input_deadline()

        def send_400_response(self, msg: str) -> None:
            # h11 can reject malformed headers before creating an ASGI cycle.
            self._sending_bad_request = True
            try:
                super().send_400_response(msg)
            finally:
                self._sending_bad_request = False

        def data_received(self, data: bytes) -> None:
            if not self._http_transport.draining:
                super().data_received(data)

        def handle_events(self) -> None:
            super().handle_events()
            if (
                not self._http_transport.draining
                and self.cycle is not None
                and not (self.cycle.more_body or self.cycle.response_complete)
            ):
                self._cancel_input_deadline()

        def on_response_complete(self) -> None:
            # Start before the base class processes any buffered next request.
            if not self._http_transport.draining:
                self._arm_input_deadline()
            super().on_response_complete()

        def shutdown(self) -> None:
            if not self._http_transport.draining:
                super().shutdown()
                return
            grace = self.config.timeout_graceful_shutdown
            if grace is not None:
                close_at = self.loop.time() + grace
                if (
                    self._input_deadline is None
                    or close_at < self._input_deadline.when()
                ):
                    self._cancel_input_deadline()
                    self._input_deadline = self.loop.call_at(
                        close_at, self._http_transport.raw.close
                    )

        def connection_lost(self, exc: Exception | None) -> None:
            self._cancel_input_deadline()
            super().connection_lost(exc)

    return TimedHttp


def serve(tools: McpTools, token: str, sock: socket.socket) -> None:
    """Serve until interrupted, including while waiting for ASGI startup."""
    import anyio
    import uvicorn

    startup_interrupted = False
    calls = _ToolCalls()
    transport_closed = threading.Event()
    transport_grace = 5

    def wait_for_transport() -> None:
        transport_closed.wait()
        calls.wait()

    # Uvicorn is an optional dependency and is absent from the lint environment.
    class SignalAwareServer(uvicorn.Server):  # type: ignore[misc, unused-ignore]
        should_exit: bool

        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            if self.should_exit or stop.requested():
                self.should_exit = True
                return

            loop = asyncio.get_running_loop()
            with anyio.CancelScope() as startup:
                timer: asyncio.TimerHandle

                # Uvicorn sets should_exit on Ctrl-C, but its lifespan startup
                # can still be waiting for the app to acknowledge startup.
                def check_for_shutdown() -> None:
                    nonlocal startup_interrupted, timer
                    if self.should_exit or stop.requested():
                        startup_interrupted = True
                        self.should_exit = True
                        startup.cancel()
                    else:
                        timer = loop.call_later(0.1, check_for_shutdown)

                timer = loop.call_later(0.1, check_for_shutdown)
                try:
                    await super().startup(sockets=sockets)
                finally:
                    timer.cancel()
            if stop.requested():
                self.should_exit = True

        async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
            deadline = tools.manager.begin_shutdown(wait_for_transport)
            self.config.timeout_graceful_shutdown = min(
                transport_grace, int(max(0, deadline - time.monotonic()))
            )
            await super().shutdown(sockets)

    stop.checkpoint()
    port = sock.getsockname()[1]
    app = build_app(tools, token, port, calls)

    async def serve_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await app(scope, receive, send)
            return

        async def send_lifespan(message: Message) -> None:
            # Starlette reports the active exception as a lifespan failure
            # before re-raising it. A shutdown-triggered cancellation isn't one.
            if (
                startup_interrupted
                and message["type"]
                in {"lifespan.startup.failed", "lifespan.shutdown.failed"}
                and isinstance(sys.exc_info()[1], asyncio.CancelledError)
            ):
                return
            await send(message)

        try:
            await app(scope, receive, send_lifespan)
        except asyncio.CancelledError:
            if not startup_interrupted:
                raise

    config = uvicorn.Config(
        serve_app,
        lifespan="on",
        http=_http_protocol(),
        ws="none",
        log_level="warning",
        access_log=False,
        server_header=False,
        limit_concurrency=MAX_CONCURRENCY,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
        timeout_graceful_shutdown=transport_grace,
    )
    try:
        stop.checkpoint()
        SignalAwareServer(config).run(sockets=[sock])
    finally:
        transport_closed.set()
    stop.checkpoint()
