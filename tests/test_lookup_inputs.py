"""Typed lookup inputs preserve HTTP/MCP's existing wire behavior (#929)."""

import itertools
import json
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlencode

import pytest
from jsonschema import Draft202012Validator

from tests import server_preflight_helpers
from tests.server_helpers import Client, Mcp, _serve, ensure_wgsextractd_binary
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock

_WORK_SEQ = itertools.count(1)


@pytest.fixture(scope="module")
def _shared_daemon_bin(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    """Compile or locate wgsextractd once per pytest run across xdist workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "wgsextractd-bin")
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    cached_bin = cache_dir / binary_name
    if not cached_bin.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cached_bin) + ".lock"):
            if not cached_bin.is_file():
                built = ensure_wgsextractd_binary()
                staging = cache_dir / f"{binary_name}.{os.getpid()}.tmp"
                shutil.copy2(built, staging)
                os.replace(staging, cached_bin)
    prev_env = os.environ.get("WGSE_DAEMON_BIN")
    prev_cached = server_preflight_helpers._CACHED_DAEMON
    os.environ["WGSE_DAEMON_BIN"] = str(cached_bin)
    server_preflight_helpers._CACHED_DAEMON = cached_bin
    try:
        yield cached_bin
    finally:
        if prev_env is None:
            os.environ.pop("WGSE_DAEMON_BIN", None)
        else:
            os.environ["WGSE_DAEMON_BIN"] = prev_env
        server_preflight_helpers._CACHED_DAEMON = prev_cached


@pytest.fixture(scope="module")
def _lookup_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Shared allowed root for module-scoped HTTP/MCP lookup servers."""
    return tmp_path_factory.mktemp("lookup_inputs_allowed")


@pytest.fixture(scope="module")
def _lookup_http(
    tmp_path_factory: pytest.TempPathFactory,
    _lookup_root: Path,
    _shared_daemon_bin: Path,
) -> Iterator[Client]:
    """Reuse one wgsextractd HTTP server across stateless lookup tests."""
    del _shared_daemon_bin
    with _serve(
        tmp_path_factory.mktemp("lookup_inputs_http_state"), [_lookup_root]
    ) as http_client:
        yield http_client


@pytest.fixture(scope="module")
def _lookup_mcp(_lookup_root: Path, _shared_daemon_bin: Path) -> Iterator[Mcp]:
    """Reuse one read-only MCP server across stateless lookup tests."""
    del _shared_daemon_bin
    mcp = Mcp("--allow", str(_lookup_root))
    try:
        yield mcp
    finally:
        assert mcp.close() == 0


@pytest.fixture
def lookup_work(_lookup_root: Path) -> Path:
    """Per-test isolated directory inside the shared allowed root."""
    folder = _lookup_root / f"case-{next(_WORK_SEQ)}"
    folder.mkdir()
    return folder


def test_929_optional_lookup_fields_are_omittable_not_nullable(
    lookup_work: Path, _lookup_mcp: Mcp, _lookup_http: Client
) -> None:
    manifest = lookup_work / "example.manifest.json"
    manifest.write_text(
        json.dumps({"schema": "wgsextract.result/1", "provenance": {"test": True}}),
        encoding="utf-8",
    )
    mcp = _lookup_mcp
    tools = {
        tool["name"]: tool for tool in mcp.request("tools/list", {})["result"]["tools"]
    }
    for extra in ({}, {"full": False}, {"full": True}):
        answer = mcp.call("read_manifest", path=str(manifest), **extra)
        assert answer["isError"] is False
        assert ("provenance" in answer["structuredContent"]) is bool(extra.get("full"))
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
        assert not Draft202012Validator(tools[name]["inputSchema"]).is_valid(arguments)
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

    for full in ("yes", "false"):
        status, answer = _lookup_http.request(
            "GET", f"/manifest?{urlencode({'path': str(manifest), 'full': full})}"
        )
        assert status == 200
        assert ("provenance" in answer) is (full == "yes")


def test_929_typed_variant_inputs_preserve_empty_filters_and_array_decoding(
    lookup_work: Path, _lookup_mcp: Mcp, _lookup_http: Client
) -> None:
    table = lookup_work / "example_variants.tsv"
    table.write_text(
        "chrom\tpos\tgene\nchr1\t100\tGENEA\nchr1\t200\t\n", encoding="utf-8"
    )
    before = table.read_bytes()
    mcp = _lookup_mcp
    answer = mcp.call("query_variants", path=str(table), columns=["pos"], limit=1000)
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
    status, answer = _lookup_http.request(
        "GET",
        f"/variants?{urlencode({'path': str(table)})}&columns=pos,gene&columns=chrom&limit=1",
    )
    assert status == 200
    assert answer["rows"] == [{"pos": 100, "gene": "GENEA", "chrom": "chr1"}]
    assert table.read_bytes() == before
