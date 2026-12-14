"""`wgsextract serve --mcp-transport http` (#351): MCP over streamable HTTP,
spoken to with the official MCP SDK's client."""

import contextlib
import http.client
import ipaddress
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

import psutil
import pytest

from tests.fake_tool_launchers import python_tool
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.server_data import fake_data as fake_data
from tests.server_fast_runtime import spawn_cli_process
from tests.server_helpers import interrupt_serve_announcement
from tests.server_helpers import work as work

# The loadgroup scheduler recognizes this import for shared fake_30x fixtures.
from tests.smoke_utils import get_cli_command
from wgsextract_cli.core.last_run import state_directory
from wgsextract_cli.server.http_request import MAX_BODY_BYTES

pytest.importorskip("mcp", reason="the optional MCP SDK is not installed")

import anyio  # noqa: E402
import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

pytestmark = pytest.mark.shared_fake_data

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@dataclass
class Served:
    proc: Any
    url: str
    token: str
    discovery: Path


@contextlib.contextmanager
def _serve(
    *args: str,
    cancel_grace_seconds: float | None = None,
    transport_limits: tuple[int, float] | None = None,
    stderr: IO[str] | int = subprocess.DEVNULL,
    command: list[str] | None = None,
    use_zygote: bool = False,
) -> Iterator[Served]:
    cli_args = ["serve", "--mcp-transport", "http", "--ready-json", *args]
    setup = ""
    if cancel_grace_seconds is not None:
        # Scale the clock boundary without replacing the worker or process kill.
        setup += (
            "from wgsextract_cli.server import jobs; "
            f"jobs.CANCEL_GRACE_SECONDS = {cancel_grace_seconds!r}; "
        )
    if transport_limits is not None:
        concurrency, idle_timeout = transport_limits
        setup += (
            "from wgsextract_cli.server import mcp_http; "
            f"mcp_http.MAX_CONCURRENCY = {concurrency!r}; "
            f"mcp_http.KEEP_ALIVE_SECONDS = {idle_timeout!r}; "
            f"mcp_http.INPUT_TIMEOUT_SECONDS = {idle_timeout!r}; "
        )
    if use_zygote and command is None and not setup:
        proc: Any = spawn_cli_process(
            cli_args,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
        )
    else:
        launch = command or get_cli_command()
        if setup:
            launch = [
                sys.executable,
                "-c",
                setup + "from wgsextract_cli.main import main; main()",
            ]
        proc = subprocess.Popen(
            [*launch, *cli_args],
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
        )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line, "serve exited"
        info = json.loads(line)
        discovery = state_directory() / "server" / "mcp.json"
        assert json.loads(discovery.read_text(encoding="utf-8")) == info
        # Discovery precedes ASGI startup; verify the endpoint is serving.
        status, _ = _post(
            info["url"], INITIALIZE, {"Authorization": f"Bearer {info['token']}"}
        )
        assert status == 200
        yield Served(proc, info["url"], info["token"], discovery)
    finally:
        if proc.poll() is None:
            proc.send_signal(
                signal.SIGINT if sys.platform != "win32" else signal.SIGTERM
            )
        proc.wait(60)


def _post(url: str, body: object, headers: dict[str, str]) -> tuple[int, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.headers
    except urllib.error.HTTPError as e:
        return e.code, {
            **{k.lower(): v for k, v in e.headers.items()},
            "body": json.loads(e.read() or b"null"),
        }


@contextlib.asynccontextmanager
async def _session(served: Served):
    headers = {"Authorization": f"Bearer {served.token}"}
    async with (
        httpx2.AsyncClient(headers=headers, timeout=120) as http,
        streamable_http_client(served.url, http_client=http) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Served]:
    """Share one listener for request-only cases, not job or lifecycle tests."""
    with _serve(
        "--allow", str(tmp_path_factory.mktemp("mcp-http")), use_zygote=True
    ) as server:
        yield server


@pytest.fixture(scope="module")
def limited_served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Served]:
    """Share one transport-limited listener for connection-limit cases."""
    with _serve(
        "--allow",
        str(tmp_path_factory.mktemp("mcp-http-limited")),
        transport_limits=(3, 0.2),
    ) as server:
        yield server


def test_mcp_http_refuses_requests_without_the_token_or_a_local_host(served: Served):
    status, reply = _post(served.url, INITIALIZE, {})
    assert status == 401 and reply["body"]["error"]["code"] == "unauthorized"
    assert reply["www-authenticate"] == "Bearer"
    status, reply = _post(served.url, INITIALIZE, {"Authorization": "Bearer no"})
    assert status == 401

    auth = {"Authorization": f"Bearer {served.token}"}
    status, reply = _post(served.url, INITIALIZE, {**auth, "Host": "evil.test"})
    assert (status, reply["body"]["error"]["code"]) == (403, "bad_host")
    origin = {**auth, "Origin": "http://evil.test"}
    status, reply = _post(served.url, INITIALIZE, origin)
    assert (status, reply["body"]["error"]["code"]) == (403, "bad_origin")

    status, _ = _post(served.url, INITIALIZE, auth)
    assert status == 200


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ([], 401, "unauthorized"),
        ([("Host", "other")], 403, "bad_host"),
        ([("Host", "local"), ("Host", "local")], 400, None),
        ([("Origin", "local"), ("Origin", "local")], 400, "bad_headers"),
        ([("Authorization", "token")], 413, None),
    ],
)
def test_1961_mcp_http_refuses_post_without_resetting_connection(
    served: Served, headers: list[tuple[str, str]], status: int, code: str | None
) -> None:
    url = urlsplit(served.url)
    # 128 KiB still fills the 16 KiB socket send buffer so the upload stays in
    # flight during header checks; only 413 needs a body larger than MAX_BODY_BYTES.
    body = b"x" * (MAX_BODY_BYTES + 1 if status == 413 else 128 * 1024)
    with contextlib.closing(http.client.HTTPConnection(url.netloc, timeout=5)) as peer:
        peer.connect()
        assert peer.sock is not None
        # Keep the upload in flight when the server processes the headers.
        peer.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16 * 1024)
        peer.putrequest(
            "POST", url.path, skip_host=any(name == "Host" for name, _ in headers)
        )
        peer.putheader("Connection", "close")
        peer.putheader("Content-Length", str(len(body)))
        peer.putheader("Accept", "application/json, text/event-stream")
        peer.putheader("Content-Type", "application/json")
        for name, value in headers:
            if name == "Host":
                value = url.netloc if value == "local" else "other.test"
            elif name == "Origin":
                value = f"http://{url.netloc}"
            elif name == "Authorization":
                value = f"Bearer {served.token}"
            peer.putheader(name, value)
        peer.endheaders(body)
        with peer.getresponse() as reply:
            assert reply.status == status
            if code is not None:
                assert json.load(reply)["error"]["code"] == code
            else:
                assert reply.read()


@pytest.mark.parametrize("expect_continue", [False, True])
def test_1961_mcp_http_refuses_before_upload_finishes(
    served: Served, expect_continue: bool
) -> None:
    url = urlsplit(served.url)
    assert url.port is not None
    with socket.create_connection((url.hostname, url.port), timeout=5) as peer:
        request = (
            f"POST {url.path} HTTP/1.1\r\nHost: {url.netloc}\r\nContent-Length: 100\r\n"
        )
        request += (
            "Expect: 100-continue\r\n\r\n"
            if expect_continue
            else "Connection: close\r\n\r\nx"
        )
        peer.sendall(request.encode("ascii"))
        with http.client.HTTPResponse(peer) as reply:
            reply.begin()
            assert reply.status == 401
            assert json.load(reply)["error"]["code"] == "unauthorized"
            assert reply.getheader("Connection") == "close"
        if not expect_continue:
            peer.sendall(b"x" * 99)
            assert peer.recv(1) == b""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize("blocked_io", ["queued-write", "index-read"])
def test_1735_mcp_http_exits_with_unresponsive_job_storage(
    work: Path, blocked_io: str
) -> None:
    blocked = work / blocked_io
    code = """
import json, os, sqlite3, sys, threading
from pathlib import Path
from wgsextract_cli.main import main
from wgsextract_cli.server import jobs

blocked = Path(sys.argv.pop(1))
replace = os.replace
connect = sqlite3.connect
def publish(source, dest, *args, **kwargs):
    dest = Path(dest)
    if dest.parent.name.startswith("mcp-") and dest.suffix == ".json":
        if json.loads(Path(source).read_text())["status"] == "queued":
            blocked.touch()
            threading.Event().wait()
    return replace(source, dest, *args, **kwargs)

def read_index(database, *args, **kwargs):
    database = Path(database)
    if database.name == "summaries.sqlite" and database.is_file():
        blocked.touch()
        threading.Event().wait()
    return connect(database, *args, **kwargs)

if blocked.name == "queued-write":
    os.replace = publish
else:
    sqlite3.connect = read_index
jobs.CANCEL_GRACE_SECONDS = 0.1
jobs.SHUTDOWN_FLUSH_SECONDS = 0.1
main()
"""
    with (
        _serve(
            "--allow",
            str(work),
            command=[sys.executable, "-c", code, str(blocked)],
            stderr=subprocess.PIPE,
        ) as served,
        ThreadPoolExecutor(max_workers=1) as threads,
    ):
        try:
            auth = {"Authorization": f"Bearer {served.token}"}
            status, headers = _post(served.url, INITIALIZE, auth)
            assert status == 200
            auth["Mcp-Session-Id"] = headers["Mcp-Session-Id"]
            status, _ = _post(
                served.url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                auth,
            )
            assert status == 202
            call = (
                {"name": "list_jobs"}
                if blocked_io == "index-read"
                else {
                    "name": "example_genome_list",
                    "arguments": {"target_root": str(work)},
                }
            )
            pending = threads.submit(
                _post,
                served.url,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": call,
                },
                auth,
            )
            deadline = time.monotonic() + 10
            while not blocked.exists():
                assert time.monotonic() < deadline, "MCP job did not reach storage"
                time.sleep(0.02)
            served.proc.send_signal(signal.SIGTERM)
            assert served.proc.wait(timeout=3) == 0
            assert served.proc.stderr is not None
            assert "shutdown timed out" in served.proc.stderr.read()
            assert list(served.discovery.parent.glob("mcp-*/summaries.sqlite"))
            with contextlib.suppress(OSError):
                pending.result(timeout=3)
        finally:
            if served.proc.poll() is None:
                served.proc.kill()


@pytest.mark.parametrize("name", ["Host", "Origin", "Authorization"])
def test_1711_mcp_http_refuses_duplicate_security_headers(served: Served, name):
    url = urlsplit(served.url)
    body = json.dumps(INITIALIZE).encode()
    with contextlib.closing(
        http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    ) as peer:
        peer.putrequest("POST", url.path, skip_host=True)
        for key, value in {
            "Host": url.netloc,
            "Origin": f"http://{url.netloc}",
            "Authorization": f"Bearer {served.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Content-Length": str(len(body)),
        }.items():
            peer.putheader(key, value)
            if key == name:
                peer.putheader(key, value)
        peer.endheaders(body)
        with peer.getresponse() as response:
            assert response.status == 400
            if name != "Host":  # uvicorn can refuse duplicate Host before middleware.
                assert json.loads(response.read())["error"]["code"] == "bad_headers"


def test_1711_mcp_http_bounds_admission_and_expires_idle_keep_alive(
    limited_served: Served,
):
    url = urlsplit(limited_served.url)
    with contextlib.ExitStack() as stack:
        connections = [
            stack.enter_context(
                contextlib.closing(
                    http.client.HTTPConnection(url.hostname, url.port, timeout=8)
                )
            )
            for _ in range(3)
        ]
        for connection in connections[:2]:
            connection.request("GET", url.path)
            with connection.getresponse() as reply:
                assert reply.status == 401
                reply.read()
        rejected = connections[2]
        rejected.connect()
        assert rejected.sock is not None
        rejected.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16 * 1024)
        rejected.request("POST", url.path, body=b"x" * (128 * 1024))
        with rejected.getresponse() as reply:
            assert reply.status == 503
            assert reply.read()
        idle = connections[0].sock
        assert idle is not None
        assert idle.recv(1) == b""
    assert (
        _post(
            limited_served.url,
            INITIALIZE,
            {"Authorization": f"Bearer {limited_served.token}"},
        )[0]
        == 200
    )


def test_1711_mcp_http_expires_incomplete_request_before_it_gets_a_reply(
    limited_served: Served,
):
    url = urlsplit(limited_served.url)
    with socket.create_connection((url.hostname, url.port), timeout=8) as peer:
        peer.sendall(f"GET {url.path} HTTP/1.1\r\n".encode("ascii"))
        assert peer.recv(1) == b""


def _accepts(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def _non_loopback_ipv4() -> set[str]:
    return {
        a.address
        for addrs in psutil.net_if_addrs().values()
        for a in addrs
        if a.family == socket.AF_INET
        and not ipaddress.ip_address(a.address).is_loopback
    }


def test_mcp_http_listens_on_loopback_only_and_cleans_up(work):
    with contextlib.ExitStack() as peers, _serve("--allow", str(work)) as served:
        assert served.url.startswith("http://127.0.0.1:")
        if sys.platform != "win32":
            assert served.discovery.stat().st_mode & 0o777 == 0o600
        port = int(served.url.rsplit(":", 1)[1].split("/")[0])
        # Connect rather than read the OS connection table: on some Windows
        # hosts it leaves out Python's listening sockets (psutil reports them
        # with status NONE and netstat doesn't list them).
        assert _accepts("127.0.0.1", port)
        reachable = [ip for ip in _non_loopback_ipv4() if _accepts(ip, port)]
        assert reachable == [], f"also listening on {reachable}"
        # Keep an accepted, idle connection open until the server shuts down.
        peer = peers.enter_context(
            contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5))
        )
        peer.request("GET", urlsplit(served.url).path)
        with peer.getresponse() as reply:
            assert reply.status == 401
            reply.read()
        assert peer.sock is not None
        if sys.platform != "win32":
            process = psutil.Process(served.proc.pid)
            listening = []
            for proc in [process, *process.children(recursive=True)]:
                with contextlib.suppress(psutil.AccessDenied):
                    listening += [
                        c.laddr
                        for c in proc.net_connections(kind="inet")
                        if c.status == psutil.CONN_LISTEN
                    ]
            assert listening and {addr.ip for addr in listening} == {"127.0.0.1"}
    if sys.platform != "win32":
        assert served.proc.returncode == 0
        assert not served.discovery.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize(
    "during_mcp_setup", [False, True], ids=["announcement", "app-setup"]
)
def test_799_interrupting_discovery_announcement_exits_cleanly(
    work: Path, stop_signal: int, during_mcp_setup: bool
) -> None:
    proc = interrupt_serve_announcement(
        work, stop_signal, "--mcp-transport", "http", during_mcp_setup=during_mcp_setup
    )
    assert json.loads(proc.stdout)["url"].startswith("http://127.0.0.1:")
    assert proc.returncode == 0
    assert not (state_directory() / "server" / "mcp.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
def test_1766_ctrl_c_interrupts_mcp_http_lifespan_startup(work: Path) -> None:
    # Stall at the ASGI boundary after Uvicorn has installed its signal handlers.
    code = """
import asyncio
import signal
import sys
from contextlib import asynccontextmanager
from mcp.server.lowlevel import Server
from wgsextract_cli.main import main

build = Server.streamable_http_app

def build_slow(self, *args, **kwargs):
    app = build(self, *args, **kwargs)
    @asynccontextmanager
    async def slow_start(_app):
        print("lifespan startup entered", file=sys.stderr, flush=True)
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(300)
        yield
    app.router.lifespan_context = slow_start
    return app

Server.streamable_http_app = build_slow
main()
"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            "serve",
            "--mcp-transport",
            "http",
            "--ready-json",
            "--allow",
            str(work),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "lifespan startup entered" in proc.stderr
    assert "CancelledError" not in proc.stderr
    port = int(json.loads(proc.stdout)["url"].rsplit(":", 1)[1].split("/")[0])
    assert not _accepts("127.0.0.1", port)
    assert not (state_directory() / "server" / "mcp.json").exists()


@needs_tools("samtools")
def test_mcp_http_runs_tool_calls(tmp_path: Path, work: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:100",
                "read1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII",
            ],
            inputs / "tiny.bam",
        )
    )

    async def calls(served: Served) -> None:
        async with _session(served) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert {"info", "read_manifest", "job_status"} <= set(tools)
            assert "call_small" not in tools
            assert tools["info"].annotations.read_only_hint is True

            messages: list[str] = []

            async def progress(step: float, total: float | None, message: str | None):
                messages.append(message or "")

            result = await session.call_tool(
                "info", {"input": str(bam)}, progress_callback=progress
            )
            assert result.is_error is False
            job = result.structured_content
            assert job["status"] == "succeeded" and job["result"]["metrics"]["sorted"]
            assert "status: succeeded" in messages

            result = await session.call_tool(
                "info", {"input": str(work.parent / "a.bam")}
            )
            assert result.is_error is True
            assert result.structured_content["error"]["code"] == "path_not_allowed"

    with _serve(
        "--allow", str(work), "--allow", str(inputs), use_zygote=True
    ) as served:
        anyio.run(calls, served)


HANGING_SAMTOOLS = """
import os, sys, time
open(os.path.join({pids!r}, str(os.getpid())), "w").close()
time.sleep(600)
"""


def _hanging_samtools(tmp_path, monkeypatch) -> Path:
    """Put a samtools that runs until killed first on PATH; each run records
    its pid in the returned folder."""
    if sys.platform == "win32":
        pytest.skip("a scripted fake can't replace a bare 'samtools' on Windows")
    pids = tmp_path / "pids"
    pids.mkdir()
    bindir = python_tool(
        tmp_path / "bin", "samtools", HANGING_SAMTOOLS.format(pids=str(pids))
    ).parent
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return pids


async def _all_cancelled(session: Any, pids: Path) -> None:
    """Wait until every job is cancelled and every samtools has exited."""
    with anyio.fail_after(60):
        while True:
            jobs = await session.call_tool("list_jobs", {})
            statuses = {j["status"] for j in jobs.structured_content["jobs"]}
            if statuses <= {"cancelled"}:
                break
            await anyio.sleep(0.02)
    with anyio.fail_after(30):
        for pid in pids.iterdir():
            while True:
                try:
                    tool = psutil.Process(int(pid.name))
                    if tool.status() == psutil.STATUS_ZOMBIE:
                        break
                except psutil.NoSuchProcess:
                    break
                await anyio.sleep(0.02)


@needs_tools("samtools")
def test_cancelling_an_mcp_http_call_stops_its_job(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:100",
                "read1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII",
            ],
            inputs / "tiny.bam",
        )
    )
    pids = _hanging_samtools(tmp_path, monkeypatch)

    async def cancel(served: Served) -> None:
        async with _session(served) as session:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(session.call_tool, "info", {"input": str(bam)})
                with anyio.fail_after(120):
                    while not any(pids.iterdir()):
                        await anyio.sleep(0.02)
                tasks.cancel_scope.cancel()
            await _all_cancelled(session, pids)
            jobs = await session.call_tool("list_jobs", {})
            (job,) = jobs.structured_content["jobs"]
            assert job["status"] == "cancelled"
            status = await session.call_tool("job_status", {"job_id": job["id"]})
            assert status.structured_content["exit_code"] == 130

    log = tmp_path / "server.log"
    with (
        log.open("w", encoding="utf-8") as stderr,
        _serve(
            "--allow",
            str(work),
            "--allow",
            str(inputs),
            cancel_grace_seconds=0.1,
            stderr=stderr,
        ) as served,
    ):
        anyio.run(cancel, served)
    assert "killing its worker" in log.read_text(encoding="utf-8")


def test_mcp_http_without_the_sdk_says_how_to_get_it(work):
    # The optional SDK missing from the environment (the OS boundary).
    code = (
        "import sys; sys.modules['mcp'] = None; "
        "from wgsextract_cli.main import main; "
        f"sys.argv = ['wgsextract', 'serve', '--mcp-transport', 'http', "
        f"'--allow', {str(work)!r}]; main()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 3
    assert "wgsextract-cli[mcp]" in proc.stderr
