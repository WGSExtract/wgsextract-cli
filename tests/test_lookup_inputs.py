"""Typed lookup inputs preserve HTTP/MCP's existing wire behavior (#929)."""

import contextlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import pytest
from jsonschema import Draft202012Validator

from tests.server_helpers import TOKEN, Client, ensure_wgsextractd_binary
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core.config import get_config_path


class _McpSession:
    """A per-test Streamable HTTP MCP session against a shared ``wgsextractd``."""

    def __init__(self, url: str, token: str) -> None:
        self.url = url
        self.token = token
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
        if not self.session_id:
            return 0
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
            resp = conn.getresponse()
            resp.read()
            assert resp.status in (200, 204)
            self.session_id = None
            return 0
        finally:
            conn.close()


@pytest.fixture(scope="module")
def _lookup_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Path, str, str, Client]]:
    """One real ``wgsextractd`` serving both ``/v1`` HTTP and ``/mcp``."""
    root = tmp_path_factory.mktemp("lookup-inputs")
    state = root / "_daemon_state"
    state.mkdir(parents=True, exist_ok=True)
    port_file = state / "backend.port"
    disc_file = state / "mcp.json"
    cmd = serve_cmd.build_go_daemon_command(
        ensure_wgsextractd_binary(),
        host="127.0.0.1",
        port=0,
        jobs_dir=state / "jobs",
        library_registry=state / "library.json",
        config_path=get_config_path(),
        allowed_roots=[root],
        python_executable=sys.executable,
    )
    cmd.extend(["--mcp", "--mcp-discovery-file", str(disc_file)])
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
    started = False
    try:
        deadline = time.monotonic() + 15.0
        bound_port: int | None = None
        mcp_info: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                stderr_file.seek(0)
                stderr = stderr_file.read().decode("utf-8", "replace")
                raise RuntimeError(
                    f"wgsextractd exited during startup (status {rc}): {stderr}"
                )
            if bound_port is None:
                with contextlib.suppress(OSError, ValueError):
                    parsed = int(port_file.read_text(encoding="utf-8").strip())
                    if 0 < parsed <= 65535:
                        bound_port = parsed
            if mcp_info is None:
                with contextlib.suppress(OSError, ValueError):
                    candidate = json.loads(disc_file.read_text(encoding="utf-8"))
                    if (
                        isinstance(candidate, dict)
                        and candidate.get("url")
                        and candidate.get("token")
                    ):
                        mcp_info = candidate
            if bound_port is not None and mcp_info is not None:
                break
            time.sleep(0.015)
        if bound_port is None or mcp_info is None:
            raise TimeoutError("Timed out waiting for wgsextractd port/MCP discovery.")
        started = True
        yield (
            root,
            str(mcp_info["url"]),
            str(mcp_info["token"]),
            Client(f"http://127.0.0.1:{bound_port}"),
        )
    finally:
        serve_cmd._terminate_process(proc)
        stderr_file.close()
        if started:
            assert proc.returncode == 0


def test_929_optional_lookup_fields_are_omittable_not_nullable(
    _lookup_daemon: tuple[Path, str, str, Client],
) -> None:
    root, mcp_url, mcp_token, client = _lookup_daemon
    work = root / "optional_fields"
    work.mkdir(parents=True, exist_ok=True)
    manifest = work / "example.manifest.json"
    manifest.write_text(
        json.dumps({"schema": "wgsextract.result/1", "provenance": {"test": True}}),
        encoding="utf-8",
    )
    mcp = _McpSession(mcp_url, mcp_token)
    try:
        tools = {
            tool["name"]: tool
            for tool in mcp.request("tools/list", {})["result"]["tools"]
        }
        for extra in ({}, {"full": False}, {"full": True}):
            answer = mcp.call("read_manifest", path=str(manifest), **extra)
            assert answer["isError"] is False
            assert ("provenance" in answer["structuredContent"]) is bool(
                extra.get("full")
            )
        for name, bad_fields in (
            ("read_manifest", {"full": None}),
            ("read_manifest", {"full": 1}),
            ("query_variants", {"gene": None}),
            ("query_variants", {"limit": True}),
            ("query_variants", {"limit": "2"}),
            ("query_variants", {"limit": 0}),
            ("query_variants", {"limit": 1001}),
            ("query_variants", {"columns": None}),
            ("query_variants", {"columns": ["pos", 3]}),
            ("query_variants", {"columns": ["not_a_column"]}),
            ("query_variants", {"min_confidence": "unknown"}),
            ("report_section", {"section": None}),
            ("report_section", {"section": "unknown"}),
        ):
            arguments = {"path": str(manifest), **bad_fields}
            assert not Draft202012Validator(tools[name]["inputSchema"]).is_valid(
                arguments
            )
            answer = mcp.call(name, **arguments)
            assert answer["isError"] is True
            assert answer["structuredContent"]["error"]["code"] == "usage"
        for invalid_arguments in (
            {},
            {"path": ""},
            {"path": str(manifest), "unknown": True},
        ):
            answer = mcp.call("read_manifest", **invalid_arguments)
            assert answer["structuredContent"]["error"]["code"] == "usage"
    finally:
        assert mcp.close() == 0

    for full in ("yes", "false"):
        status, answer = client.request(
            "GET", f"/manifest?{urlencode({'path': str(manifest), 'full': full})}"
        )
        assert status == 200
        assert ("provenance" in answer) is (full == "yes")


def test_929_typed_variant_inputs_preserve_empty_filters_and_array_decoding(
    _lookup_daemon: tuple[Path, str, str, Client],
) -> None:
    root, mcp_url, mcp_token, client = _lookup_daemon
    work = root / "typed_variants"
    work.mkdir(parents=True, exist_ok=True)
    table = work / "example_variants.tsv"
    table.write_text(
        "chrom\tpos\tgene\nchr1\t100\tGENEA\nchr1\t200\t\n", encoding="utf-8"
    )
    before = table.read_bytes()
    mcp = _McpSession(mcp_url, mcp_token)
    try:
        answer = mcp.call(
            "query_variants", path=str(table), columns=["pos"], limit=1000
        )
        assert answer["structuredContent"]["rows"] == [{"pos": 100}, {"pos": 200}]
        answer = mcp.call("query_variants", path=str(table), gene="")
        assert answer["structuredContent"]["rows"] == []
        first = mcp.call("query_variants", path=str(table), columns=["pos"], limit=1)
        page = first["structuredContent"]
        second = mcp.call(
            "query_variants",
            path=str(table),
            columns=["pos"],
            limit=1,
            cursor=page["next_cursor"],
        )
        assert page["rows"] == [{"pos": 100}]
        assert second["structuredContent"]["rows"] == [{"pos": 200}]
        assert second["structuredContent"]["next_cursor"] is None
    finally:
        assert mcp.close() == 0
    status, answer = client.request(
        "GET",
        f"/variants?{urlencode({'path': str(table)})}&columns=pos,gene&columns=chrom&limit=1",
    )
    assert status == 200
    assert answer["rows"] == [{"pos": 100, "gene": "GENEA", "chrom": "chr1"}]
    assert table.read_bytes() == before
