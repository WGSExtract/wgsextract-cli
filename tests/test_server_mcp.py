"""Focused server mcp regressions."""

import io
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.server_data import fake_data as fake_data
from tests.server_fast_runtime import (
    InProcessMcp,
    hold_worker_command,
    install_fast_server_workers,
    run_cli_process,
)
from tests.server_helpers import FAKE_DIR, _serve
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.core.results import SCHEMA_ID
from wgsextract_cli.server import jobs
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.mcp_server import McpServer
from wgsextract_cli.server.operations import PathGuard, find

pytestmark = pytest.mark.shared_fake_data


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    install_tool_version_cache(monkeypatch)
    yield


def _indexed_bam(work: Path, bam: Path) -> Path:
    copy = work / "s.bam"
    shutil.copyfile(bam, copy)
    src_bai = Path(f"{bam}.bai")
    if src_bai.is_file():
        shutil.copyfile(src_bai, Path(f"{copy}.bai"))
    else:
        subprocess.run(["samtools", "index", str(copy)], check=True)
    return copy


def test_1209_stdio_cancel_before_started_stops_worker_without_reply(tmp_path):
    submitted = threading.Event()
    release = threading.Event()

    class PausedSubmit(JobManager):
        def submit(self, op, params, **kwargs):
            job = super().submit(op, params, **kwargs)
            submitted.set()
            assert release.wait(10)
            return job

    manager = PausedSubmit(
        tmp_path / "jobs",
        config_path=None,
        worker_command=hold_worker_command(),
    )
    stdout = io.StringIO()
    server = McpServer(manager, PathGuard([tmp_path]), allow_jobs=True, stdout=stdout)
    server.handle_line(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "example_genome_list",
                    "arguments": {"target_root": str(tmp_path)},
                },
            }
        )
    )
    try:
        assert submitted.wait(10)
        server.handle_line(
            '{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}'
        )
        release.set()
        job = manager.wait(manager.summaries()[0]["id"], 5)
        assert job is not None and job.status == "cancelled"
    finally:
        release.set()
        server.serve(io.BytesIO())
    assert stdout.getvalue() == ""


def test_1735_stdio_keeps_session_storage_for_pending_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    directory = tmp_path / "jobs"
    manager = JobManager(directory, config_path=None, ephemeral=True)
    entered, release, replied = (threading.Event() for _ in range(3))
    connect = sqlite3.connect

    def blocked_connect(
        database: Path, *args: Any, **kwargs: Any
    ) -> sqlite3.Connection:
        if database == directory / "summaries.sqlite":
            entered.set()
            assert release.wait(10)
        return connect(database, *args, **kwargs)

    class Output(io.StringIO):
        def flush(self) -> None:
            replied.set()

    stdout = Output()
    server = McpServer(manager, PathGuard([tmp_path]), allow_jobs=True, stdout=stdout)
    monkeypatch.setattr(sqlite3, "connect", blocked_connect)
    monkeypatch.setattr(jobs, "CANCEL_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(jobs, "SHUTDOWN_FLUSH_SECONDS", 0.1)
    server.handle_line(
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_jobs"}}'
    )
    with ThreadPoolExecutor(max_workers=1) as threads:
        try:
            assert entered.wait(10)
            threads.submit(server.serve, io.StringIO()).result(timeout=3)
            assert "shutdown timed out" in caplog.text
            assert directory.is_dir()
        finally:
            release.set()
        assert replied.wait(10)
    assert json.loads(stdout.getvalue())["result"]["structuredContent"] == {"jobs": []}


@pytest.mark.parametrize(
    "interrupt",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="POSIX signal delivery"
            ),
        ),
    ],
    ids=["eof", "sigint"],
)
def test_1735_stdio_exits_cleanly_with_an_unread_reply(
    work: Path, interrupt: bool
) -> None:
    manifest = work / "big.manifest.json"
    manifest.write_text(
        json.dumps({"schema": SCHEMA_ID, "metrics": {"x": "a" * 2_000_000}}),
        encoding="utf-8",
    )
    code = """
from wgsextract_cli.main import main
from wgsextract_cli.server import jobs
jobs.CANCEL_GRACE_SECONDS = 0.1
jobs.SHUTDOWN_FLUSH_SECONDS = 0.1
main()
"""
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_manifest", "arguments": {"path": str(manifest)}},
    }
    with (
        ThreadPoolExecutor(max_workers=1) as threads,
        subprocess.Popen(
            [sys.executable, "-c", code, "serve", "--mcp", "--allow", str(work)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc,
    ):
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write((json.dumps(request) + "\n").encode())
            proc.stdin.flush()
            assert threads.submit(proc.stdout.read, 1).result(timeout=10) == b"{"
            if interrupt:
                proc.send_signal(signal.SIGINT)
            else:
                proc.stdin.close()
            assert proc.wait(timeout=5) == 0
            assert proc.stderr is not None
            assert b"shutdown timed out" in proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()


def test_1209_mcp_job_status_rejects_boolean_wait(work):
    mcp = InProcessMcp("--allow", str(work), "--allow-jobs")
    try:
        job = mcp.call("example_genome_list", target_root=str(work))[
            "structuredContent"
        ]
        for value in (True, False):
            result = mcp.call("job_status", job_id=job["id"], wait_seconds=value)
            assert result["isError"] is True
            assert result["structuredContent"]["error"]["code"] == "usage"
    finally:
        mcp.close()


def test_1711_mcp_rejects_falsy_non_object_arguments(work):
    mcp = InProcessMcp("--allow", str(work))
    try:
        for value in (False, [], 0, ""):
            reply = mcp.request("tools/call", {"name": "list_jobs", "arguments": value})
            assert reply["error"]["code"] == -32602
        reply = mcp.request("tools/call", {"name": "list_jobs", "arguments": None})
        assert reply["result"]["structuredContent"] == {"jobs": []}
    finally:
        mcp.close()


def test_1711_oversized_stdio_line_closes_session(work):
    line = json.dumps(
        {"method": "ping", "id": 1, "params": {"text": "é" * 530_000}},
        ensure_ascii=False,
    )
    completed = run_cli_process(
        ["serve", "--mcp", "--allow", str(work)],
        input_data=(line + '\n{"method":"ping","id":2}\n').encode("utf-8"),
        text=False,
        timeout=30,
    )
    (reply,) = map(json.loads, completed.stdout.splitlines())
    assert reply["id"] is None and reply["error"]["code"] == -32600


def test_1711_stdio_tool_slots_do_not_block_ping(tmp_path):
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=hold_worker_command(),
    )
    stdout = io.StringIO()
    server = McpServer(manager, PathGuard([tmp_path]), allow_jobs=True, stdout=stdout)
    try:
        job = manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}
        )
        for request_id in range(17):
            server.handle_line(
                json.dumps(
                    {
                        "id": request_id,
                        "method": "tools/call",
                        "params": {
                            "name": "job_status",
                            "arguments": {"job_id": job.id, "wait_seconds": 30},
                        },
                    }
                )
            )
        server.handle_line('{"id":"ping","method":"ping"}')
        replies = {
            reply["id"]: reply
            for reply in map(json.loads, stdout.getvalue().splitlines())
        }
        assert replies[16]["error"]["code"] == -32000
        assert replies["ping"]["result"] == {}
    finally:
        server.serve(io.BytesIO())


def test_read_only_mcp_info_saves_nothing(tmp_path, fake_data):
    # Security review of PR #422 & #2650: read-only `info` must not create
    # folders named by outdir, save its metrics cache, update a My Genomes
    # catalog, or record sample facts in wgsextract.sample.toml.
    from wgsextract_cli.core.config import scoped_config
    from wgsextract_cli.core.mygenomes.catalog import Entry
    from wgsextract_cli.core.sample_workspace import SampleWorkspace

    data = tmp_path / "data"
    library = data / "mygenomes"
    entry_dir = library / "alice"
    entry_dir.mkdir(parents=True)
    for name in ("fake.bam", "fake.bam.bai"):
        shutil.copy2(FAKE_DIR / name, entry_dir / name)
    Entry(id="alice", folder=entry_dir, name="Alice", kind="genome").save()
    SampleWorkspace(entry_dir).set_overrides({"sex": "female"}, entry_dir / "fake.bam")

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")

    catalog_path = entry_dir / "genome-config.toml"
    workspace_path = entry_dir / "wgsextract.sample.toml"
    catalog_before = catalog_path.read_bytes()
    workspace_before = workspace_path.read_bytes()
    before = {p: p.read_bytes() if p.is_file() else None for p in data.rglob("*")}

    with scoped_config(cfg):
        mcp = InProcessMcp("--allow", str(data))
        schema = next(
            t["inputSchema"]
            for t in mcp.request("tools/list", {})["result"]["tools"]
            if t["name"] == "info"
        )
        assert not {"outdir", "detailed", "cache"} & set(schema["properties"])
        bam = str(entry_dir / "fake.bam")
        result = mcp.call("info", input=bam)
        assert result["structuredContent"]["result"]["metrics"]["sorted"] is True
        assert mcp.call("info", input=bam, cache=False)["isError"] is False
        for refused in (
            {"outdir": str(data / "a" / "b")},
            {"detailed": True},
            {"cache": True},
        ):
            result = mcp.call("info", input=bam, **refused)
            assert result["structuredContent"]["error"]["code"] == "read_only", refused
        assert mcp.close() == 0

    assert catalog_path.read_bytes() == catalog_before
    assert workspace_path.read_bytes() == workspace_before
    after = {p: p.read_bytes() if p.is_file() else None for p in data.rglob("*")}
    assert after == before


def test_mcp_offers_read_only_queries_by_default(work, fake_data):
    bam, _ = fake_data
    mcp = InProcessMcp("--allow", str(work), "--allow", str(FAKE_DIR))
    tools = {t["name"]: t for t in mcp.request("tools/list", {})["result"]["tools"]}
    assert {"info", "read_manifest", "job_status"} <= set(tools)
    assert "call_small" not in tools and "cancel_job" not in tools
    # ref acmg-data downloads and builds tens of GB (issue 629): a job.
    assert "ref_acmg_data" not in tools
    assert tools["info"]["annotations"]["readOnlyHint"] is True
    assert tools["info"]["inputSchema"]["required"] == ["input"]
    assert "Certification: Tested" in tools["info"]["description"]

    result = mcp.call("info", input=str(bam))
    assert result["isError"] is False
    job = result["structuredContent"]
    assert job["status"] == "succeeded" and job["result"]["metrics"]["sorted"]
    assert job["result"]["certification"] == "Tested"
    assert json.loads(result["content"][0]["text"]) == job

    result = mcp.call("info", input=str(work.parent / "a.bam"))
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "path_not_allowed"
    assert mcp.call("call_small", input=str(bam))["error"]["code"] == -32602
    assert mcp.call("ref_acmg_data", ref=str(work))["error"]["code"] == -32602

    # PR #422 review: info's table_format saves files, yet read-only MCP
    # offered it; malformed params killed the call or the server.
    assert "table_format" not in tools["info"]["inputSchema"]["properties"]
    result = mcp.call("info", input=str(bam), table_format="tsv")
    assert result["structuredContent"]["error"]["code"] == "read_only"
    assert not list(work.glob("*.tsv"))
    assert mcp.request("tools/call", [])["error"]["code"] == -32602
    mcp.send({"method": "notifications/cancelled", "params": {"requestId": {}}})
    assert mcp.request("ping", {})["result"] == {}
    assert mcp.close() == 0


def test_mcp_runs_jobs_when_allowed(work, fake_data):
    bam, ref = fake_data
    mcp = InProcessMcp("--allow", str(work), "--allow", str(FAKE_DIR), "--allow-jobs")
    started = mcp.call(
        "call_small",
        input=str(bam),
        ref=str(ref),
        outdir=str(work),
        region="chrM",
        ploidy="1",
    )["structuredContent"]
    assert started["status"] in ("queued", "running")
    job = mcp.call("job_status", job_id=started["id"], wait_seconds=300)
    assert job["structuredContent"]["status"] == "succeeded"

    manifest = mcp.call(
        "read_manifest",
        path=str(work / "manifests" / f"{Path(bam).stem}_snp.vcf.manifest.json"),
    )
    assert manifest["structuredContent"]["command"] == "call small"
    assert "provenance" not in manifest["structuredContent"]
    assert mcp.call("cancel_job", job_id=started["id"])["isError"] is True
    assert mcp.close() == 0


def test_deleting_data_needs_allow_destructive(tmp_path, work, fake_data):
    # #351 asks for an explicit opt-in before a request deletes data the
    # server didn't make: an index, a sample's settings, the gene maps.
    bam = _indexed_bam(work, fake_data[0])
    index = Path(f"{bam}.bai")
    with _serve(tmp_path, [work]) as client:
        listed = {o["op"]: o for o in client.request("GET", "/ops")[1]["ops"]}
        assert listed["reads/unindex"]["destructive"] is True
        assert listed["ref/gene-map"]["destructive"] is True
        assert listed["ref/dense-sa"]["destructive"] is True
        assert listed["ref/library-delete"]["destructive"] is True
        assert listed["ref/test-genome"]["destructive"] is True
        assert "destructive" not in listed["reads/index"]
        status, response = client.request(
            "POST", "/ops/reads/unindex", {"input": str(bam)}
        )
        assert (status, response["error"]["code"]) == (403, "destructive")
        status, response = client.request(
            "POST", "/ops/ref/gene-map", {"ref": str(work), "delete": True}
        )
        assert (status, response["error"]["code"]) == (403, "destructive")
        status, response = client.request(
            "POST", "/ops/ref/dense-sa", {"ref": str(bam), "delete": True}
        )
        assert (status, response["error"]["code"]) == (403, "destructive")
        # #825: deleting a library genome, as the app's delete button does.
        status, response = client.request(
            "POST", "/ops/ref/library-delete", {"ref": str(work), "genome": "hs38"}
        )
        assert (status, response["error"]["code"]) == (403, "destructive")
        # #825: deleting the test genome, as the app's Datasets page does.
        status, response = client.request(
            "POST",
            "/ops/ref/test-genome",
            {"dataset_library": str(work), "delete": True},
        )
        assert (status, response["error"]["code"]) == (403, "destructive")
        assert client.request("GET", "/jobs")[1]["jobs"] == []
    assert index.exists()
    with _serve(tmp_path / "again", [work], allow_destructive=True) as client:
        status, job = client.request(
            "POST", "/ops/reads/unindex?wait=60", {"input": str(bam)}
        )
    assert (status, job["status"]) == (200, "succeeded")
    assert not index.exists() and bam.exists()


def test_mcp_offers_deleting_tools_only_with_allow_destructive(work):
    default = InProcessMcp("--allow", str(work), "--allow-jobs")
    names = {t["name"]: t for t in default.request("tools/list", {})["result"]["tools"]}
    assert default.close() == 0
    assert "reads_unindex" not in names and "sample_unset" not in names
    assert "ref_library_delete" not in names
    assert names["ref_gene_map"]["annotations"]["destructiveHint"] is False
    allowed = InProcessMcp("--allow", str(work), "--allow-jobs", "--allow-destructive")
    names = {t["name"]: t for t in allowed.request("tools/list", {})["result"]["tools"]}
    assert names["reads_unindex"]["annotations"]["destructiveHint"] is True
    assert names["ref_gene_map"]["annotations"]["destructiveHint"] is True
    assert names["ref_library_delete"]["annotations"]["destructiveHint"] is True
    assert names["reads_index"]["annotations"]["destructiveHint"] is False
    assert allowed.close() == 0


def test_chip_list_page_is_a_checked_write(tmp_path):
    # PR review: --list saves known_chips.html, by default in config.toml's
    # folder; a server must check that folder and a read-only one save nothing.
    from wgsextract_cli.api import ChipParams
    from wgsextract_cli.core.config import get_config_path
    from wgsextract_cli.server.operations import RequestError, find, params_from_json

    listing = ChipParams(list_revisions=True)
    with pytest.raises(RequestError) as refused:
        PathGuard([tmp_path]).check(listing)
    assert refused.value.code == "path_not_allowed"
    PathGuard([get_config_path().parent]).check(listing)
    PathGuard([tmp_path]).check(ChipParams(list_revisions=True, html=False))
    op = find("info/chip")
    assert "html" not in op.schema(read_only=True)["properties"]
    with pytest.raises(RequestError) as refused:
        params_from_json(op, {"list_revisions": True, "html": True}, read_only=True)
    assert refused.value.code == "read_only"
    assert op.read_only_values()["html"] is False
