"""Focused unit tests for the wgsextractd Python preflight helper module."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
import threading
from contextvars import Context
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.microarray_template_cache import packaged_templates as packaged_templates
from tests.server_contract_validation import validate
from wgsextract_cli.core import personal_report
from wgsextract_cli.core.result_files import fingerprint as wgse_fingerprint
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.server import online_only_approval, plan_helper, queries


def _write_manifest(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema": RESULT_SCHEMA,
                "command": "tools list",
                "status": "ok",
                "metrics": {"tools": 1},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_list_ops_and_describe_op_return_catalog_metadata() -> None:
    listed = plan_helper.handle_request(
        {"action": "list_ops", "context": {"allowed": []}}
    )
    assert listed["ok"] is True
    ops = listed["data"]
    assert isinstance(ops, list) and len(ops) > 0
    tools_list = next((item for item in ops if item["op"] == "tools/list"), None)
    assert tools_list is not None
    assert tools_list["tool_name"] == "tools_list"
    assert tools_list["kind"] == "query"
    assert isinstance(tools_list["input_schema"], dict)
    assert isinstance(tools_list["read_only_schema"], dict)

    described = plan_helper.handle_request(
        {
            "action": "describe_op",
            "op": "tools/list",
            "context": {"allowed": []},
        }
    )
    assert described["ok"] is True
    assert described["data"]["op"] == "tools/list"

    missing = plan_helper.handle_request(
        {
            "action": "describe_op",
            "op": "does/not-exist",
            "context": {"allowed": []},
        }
    )
    assert missing["ok"] is False
    assert missing["error"]["status"] == 404
    assert missing["error"]["code"] == "unknown_op"


def test_estimate_succeeds_and_fails_closed_for_unallowed_paths(tmp_path: Path) -> None:
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"BAM")

    ok = plan_helper.handle_request(
        {
            "action": "estimate",
            "op": "tools/list",
            "params": {},
            "context": {"allowed": []},
        }
    )
    assert ok["ok"] is True
    validate(ok["data"], "Estimate")
    assert ok["data"]["ready"] is True

    # Non-nil empty allowed=[] MUST fail closed with 403 path_not_allowed.
    denied_empty = plan_helper.handle_request(
        {
            "action": "estimate",
            "op": "qc/coverage",
            "params": {"input": str(sample), "quick": True},
            "context": {"allowed": []},
        }
    )
    assert denied_empty["ok"] is False
    assert denied_empty["error"]["status"] == 403
    assert denied_empty["error"]["code"] == "path_not_allowed"

    # Unrestricted allowed=None also fails closed for estimate.
    denied_none = plan_helper.handle_request(
        {
            "action": "estimate",
            "op": "qc/coverage",
            "params": {"input": str(sample), "quick": True},
            "context": {"allowed": None},
        }
    )
    assert denied_none["ok"] is False
    assert denied_none["error"]["status"] == 403
    assert denied_none["error"]["code"] == "path_not_allowed"


def test_prepare_enforces_path_scope_destructive_auth_and_no_owner_guard(
    tmp_path: Path,
) -> None:
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside"
    jobs_dir = tmp_path / "jobs"
    allowed_dir.mkdir()
    outside_dir.mkdir()
    jobs_dir.mkdir()
    sample = allowed_dir / "sample.bam"
    sample.write_bytes(b"BAM")
    outside_sample = outside_dir / "other.bam"
    outside_sample.write_bytes(b"BAM")

    # Valid submission inside allowed folder succeeds and never creates owner.guard.
    prepared = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "qc/coverage",
            "params": {"input": str(sample), "quick": True},
            "context": {
                "allowed": [str(allowed_dir)],
                "jobs_dir": str(jobs_dir),
            },
        }
    )
    assert prepared["ok"] is True
    assert prepared["data"]["op"] == "qc/coverage"
    assert prepared["data"]["kind"] == "job"
    assert not (jobs_dir / "owner.guard").exists()

    # Non-nil empty allowed=[] fails closed with 403 path_not_allowed.
    denied_empty = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "qc/coverage",
            "params": {"input": str(sample), "quick": True},
            "context": {"allowed": []},
        }
    )
    assert denied_empty["ok"] is False
    assert denied_empty["error"]["status"] == 403
    assert denied_empty["error"]["code"] == "path_not_allowed"

    # Path outside allowed fails with Option B 403 path_not_allowed.
    denied_outside = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "qc/coverage",
            "params": {"input": str(outside_sample), "quick": True},
            "context": {"allowed": [str(allowed_dir)]},
        }
    )
    assert denied_outside["ok"] is False
    assert denied_outside["error"]["status"] == 403
    assert denied_outside["error"]["code"] == "path_not_allowed"

    # Parent traversal or relative path rejected with 400 usage.
    denied_rel = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "qc/coverage",
            "params": {"input": "relative.bam", "quick": True},
            "context": {"allowed": [str(allowed_dir)]},
        }
    )
    assert denied_rel["ok"] is False
    assert denied_rel["error"]["status"] == 400
    assert denied_rel["error"]["code"] == "usage"

    # Unrestricted allowed=None still enforces destructive authorization independently.
    denied_destructive = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "ref/remove",
            "params": {"genome": "hs38"},
            "context": {"allowed": None, "allow_destructive": False},
        }
    )
    assert denied_destructive["ok"] is False
    assert denied_destructive["error"]["status"] == 403
    assert denied_destructive["error"]["code"] == "destructive"

    # Network/UNC roots in allowed are rejected lexically with 400 usage.
    denied_unc = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "tools/list",
            "params": {},
            "context": {"allowed": [r"\\server\share"]},
        }
    )
    assert denied_unc["ok"] is False
    assert denied_unc["error"]["status"] == 400
    assert denied_unc["error"]["code"] == "usage"


def test_prepare_reports_write_folders_and_caps_network_mode(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    out_dir = allowed_dir / "out"
    out_dir.mkdir(parents=True)
    sample = allowed_dir / "sample.bam"
    sample.write_bytes(b"BAM")

    resp = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "call/small",
            "params": {"input": str(sample), "outdir": str(out_dir)},
            "context": {"allowed": [str(allowed_dir)]},
        }
    )
    assert resp["ok"] is True
    assert resp["data"]["outdir"] == str(out_dir)
    assert os.path.normcase(str(out_dir)) in resp["data"]["write_folders"]

    # Output outside allowed fails with 403 path_not_allowed.
    outside_out = tmp_path / "outside_out"
    outside_out.mkdir()
    denied_out = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "call/small",
            "params": {"input": str(sample), "outdir": str(outside_out)},
            "context": {"allowed": [str(allowed_dir)]},
        }
    )
    assert denied_out["ok"] is False
    assert denied_out["error"]["status"] == 403
    assert denied_out["error"]["code"] == "path_not_allowed"

    # Network ceiling "off" caps client-requested network="full" to "off".
    capped = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "call/small",
            "params": {
                "input": str(sample),
                "outdir": str(out_dir),
                "network": "full",
            },
            "context": {"allowed": [str(allowed_dir)], "network": "off"},
        }
    )
    assert capped["ok"] is True
    assert capped["data"]["params"]["network"] == "off"


def test_list_lookups_and_lookup_online_only_refusal_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = plan_helper.handle_request(
        {"action": "list_lookups", "context": {"allowed": []}}
    )
    assert listed["ok"] is True
    names = {item["name"] for item in listed["data"]}
    assert {"read_manifest", "query_variants", "report_section"} <= names

    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    manifest = _write_manifest(allowed_dir / "sample.manifest.json")

    # Valid lookup via canonical "lookup" action and legacy "run_lookup" alias.
    for action in ("lookup", "run_lookup"):
        ok = plan_helper.handle_request(
            {
                "action": action,
                "name": "read_manifest",
                "args": {"path": str(manifest)},
                "context": {"allowed": [str(allowed_dir)]},
            }
        )
        assert ok["ok"] is True
        assert ok["data"]["status"] == "ok"

    # Empty allowed=[] fails closed with 403 path_not_allowed.
    denied = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "read_manifest",
            "args": {"path": str(manifest)},
            "context": {"allowed": []},
        }
    )
    assert denied["ok"] is False
    assert denied["error"]["status"] == 403
    assert denied["error"]["code"] == "path_not_allowed"

    # Online-only file MUST be refused with 409 file_online_only BEFORE reading it.
    cloud_manifest = allowed_dir / "cloud.manifest.json"
    cloud_manifest.write_text(
        "not even valid json because it must not be read", encoding="utf-8"
    )
    monkeypatch.setattr(
        plan_helper,
        "is_cloud_offline_path",
        lambda path: Path(path) == cloud_manifest,
    )
    refused = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "read_manifest",
            "args": {"path": str(cloud_manifest)},
            "context": {"allowed": [str(allowed_dir)]},
        }
    )
    assert refused["ok"] is False
    assert refused["error"]["status"] == 409
    assert refused["error"]["code"] == "file_online_only"
    assert refused["error"]["online_only"]["files"] == ["cloud.manifest.json"]
    assert refused["error"]["online_only"]["digest"] == (
        online_only_approval.online_only_digest([cloud_manifest])
    )

    # Unknown lookup returns 404 unknown_op.
    unknown = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "no_such_lookup",
            "args": {},
            "context": {"allowed": [str(allowed_dir)]},
        }
    )
    assert unknown["ok"] is False
    assert unknown["error"]["status"] == 404
    assert unknown["error"]["code"] == "unknown_op"


def test_run_stream_bounds_and_subprocess_entrypoint() -> None:
    # Malformed JSON -> 400 usage.
    out = io.StringIO()
    assert plan_helper.run_stream(io.StringIO("{not json"), out) == 0
    bad_json = json.loads(out.getvalue())
    assert bad_json["ok"] is False
    assert bad_json["error"]["status"] == 400
    assert bad_json["error"]["code"] == "usage"

    # Non-object JSON -> 400 usage.
    out = io.StringIO()
    assert plan_helper.run_stream(io.StringIO("[]"), out) == 0
    non_obj = json.loads(out.getvalue())
    assert non_obj["ok"] is False
    assert non_obj["error"]["status"] == 400
    assert non_obj["error"]["code"] == "usage"

    # Oversized stdin -> 413 too_large.
    out = io.StringIO()
    assert (
        plan_helper.run_stream(io.StringIO("x" * 128), out, max_request_bytes=64) == 0
    )
    too_big = json.loads(out.getvalue())
    assert too_big["ok"] is False
    assert too_big["error"]["status"] == 413
    assert too_big["error"]["code"] == "too_large"

    # Unknown action -> 400 usage.
    out = io.StringIO()
    assert (
        plan_helper.run_stream(
            io.StringIO(json.dumps({"action": "bogus", "context": {"allowed": []}})),
            out,
        )
        == 0
    )
    bad_action = json.loads(out.getvalue())
    assert bad_action["ok"] is False
    assert bad_action["error"]["status"] == 400
    assert bad_action["error"]["code"] == "usage"

    # Real module invocation via `python -m wgsextract_cli.server.plan_helper`.
    proc = subprocess.run(
        [sys.executable, "-m", "wgsextract_cli.server.plan_helper"],
        input=json.dumps({"action": "list_lookups", "context": {"allowed": []}}) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=20,
    )
    sub_resp = json.loads(proc.stdout)
    assert sub_resp["ok"] is True
    assert any(item["name"] == "read_manifest" for item in sub_resp["data"])


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM disposition is Unix-only")
@pytest.mark.parametrize("background_thread", [False, True])
def test_serve_helper_finishes_atexit_work_when_sigterm_follows_stdin_eof(
    tmp_path: Path, background_thread: bool, monkeypatch
) -> None:
    monkeypatch.setenv("PYTHONVERBOSE", "2")
    # The daemon closes stdin and signals SIGTERM at once; the atexit hook stands in
    # for coverage's save, which that SIGTERM used to interrupt (#2846).
    script = textwrap.dedent(
        """
        import atexit, signal, sys, threading, time
        from pathlib import Path
        from wgsextract_cli.server import plan_helper

        release = Path(sys.argv[1])
        if sys.argv[2] == "True":
            started = threading.Event()
            def background():
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
                started.set()
                threading.Event().wait()
            threading.Thread(target=background, daemon=True).start()
            assert started.wait(10)

        def finish():
            print("atexit started", file=sys.stderr, flush=True)
            deadline = time.monotonic() + 10
            while not release.exists():
                if time.monotonic() > deadline:
                    break
                time.sleep(0.01)
            print("atexit finished", file=sys.stderr, flush=True)

        atexit.register(finish)
        sys.argv = ["plan_helper", "--serve"]
        sys.exit(plan_helper.main())
        """
    )
    release = tmp_path / "release-atexit"
    stderr_lines: list[str] = []
    with subprocess.Popen(
        [sys.executable, "-c", script, str(release), str(background_thread)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        started = threading.Event()
        timed_out = threading.Event()

        def drain_stderr():
            for line in proc.stderr:
                stderr_lines.append(line)
                if line == "atexit started\n":
                    started.set()

        def expire():
            timed_out.set()
            proc.kill()

        reader = threading.Thread(target=drain_stderr, daemon=True)
        watchdog = threading.Timer(20, expire)
        reader.start()
        watchdog.start()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            assert proc.stderr is not None
            ready_line = proc.stdout.readline()
            assert not timed_out.is_set(), "helper timed out"
            assert json.loads(ready_line)["ready"] is True
            proc.stdin.close()
            assert started.wait(20), "helper did not reach atexit"
            proc.send_signal(signal.SIGTERM)
            release.touch()
            proc.wait(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            watchdog.cancel()
            watchdog.join()
            reader.join(timeout=5)
        assert not timed_out.is_set(), "helper timed out"
        assert not reader.is_alive()
    stderr = "".join(stderr_lines)
    assert proc.returncode == 0, stderr
    assert "atexit finished" in stderr


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM disposition is Unix-only")
def test_serve_helper_retains_sigterm_handling_before_stdin_eof() -> None:
    with subprocess.Popen(
        [sys.executable, "-m", "wgsextract_cli.server.plan_helper", "--serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            assert json.loads(proc.stdout.readline())["ready"] is True
            proc.stdin.write('{"action":"list_lookups"}\n')
            proc.stdin.flush()
            assert json.loads(proc.stdout.readline())["ok"] is True
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=20) == -signal.SIGTERM
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM disposition is Unix-only")
def test_serve_helper_retains_sigterm_handling_during_imports() -> None:
    script = textwrap.dedent(
        """
        import runpy, sys

        class BlockedImport:
            def find_spec(self, fullname, path, target=None):
                if fullname == "wgsextract_cli.api":
                    print("import started", file=sys.stderr, flush=True)
                    sys.stdin.buffer.peek(1)

        sys.meta_path.insert(0, BlockedImport())
        sys.argv = ["plan_helper", "--serve"]
        runpy.run_module("wgsextract_cli.server.plan_helper", run_name="__main__")
        """
    )
    with subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        try:
            assert proc.stdout is not None and proc.stderr is not None
            assert proc.stderr.readline() == "import started\n"
            # The import now waits on stdin, so the banner must already be here;
            # reading first would hang instead of failing when it is late.
            assert select.select([proc.stdout], [], [], 0)[0], (
                "no banner before imports"
            )
            assert json.loads(proc.stdout.readline())["ready"] is True
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=20) == -signal.SIGTERM
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


@pytest.mark.parametrize("exception", ["ModuleNotFoundError", "RuntimeError"])
def test_serve_helper_reports_import_failure_then_exits(exception: str) -> None:
    script = textwrap.dedent(
        f"""
        import runpy, sys

        class BrokenImport:
            def find_spec(self, fullname, path, target=None):
                if fullname == "wgsextract_cli.api":
                    print("Loading test modules", flush=True)
                    raise {exception}("missing test dependency " + "x" * 512)

        sys.meta_path.insert(0, BrokenImport())
        sys.argv = ["plan_helper", "--serve"]
        runpy.run_module("wgsextract_cli.server.plan_helper", run_name="__main__")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        input='{"action":"list_lookups"}\n{"action":"list_lookups"}\n',
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    assert proc.returncode == 1
    banner, response = [json.loads(line) for line in proc.stdout.splitlines()]
    assert banner == {"ready": True, "protocol": 1}
    assert response["ok"] is False
    assert response["error"]["status"] == 503
    assert response["error"]["code"] == "preflight_unavailable"
    message = response["error"]["message"]
    assert f"{exception}: missing test dependency" in message
    assert len(message) == 256
    assert proc.stderr == "Loading test modules\n"


@pytest.mark.parametrize("exception", ["KeyboardInterrupt()", "SystemExit(7)"])
def test_serve_helper_preserves_import_interrupts(exception: str) -> None:
    script = textwrap.dedent(
        f"""
        import runpy, sys

        class InterruptedImport:
            def find_spec(self, fullname, path, target=None):
                if fullname == "wgsextract_cli.api":
                    raise {exception}

        sys.meta_path.insert(0, InterruptedImport())
        sys.argv = ["plan_helper", "--serve"]
        runpy.run_module("wgsextract_cli.server.plan_helper", run_name="__main__")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        input='{"action":"list_lookups"}\n',
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    assert json.loads(proc.stdout) == {"ready": True, "protocol": 1}
    if exception == "SystemExit(7)":
        assert proc.returncode == 7
        assert proc.stderr == ""
    else:
        assert proc.returncode != 0
        assert "KeyboardInterrupt" in proc.stderr


def test_capabilities_and_working_copies_actions(tmp_path: Path) -> None:
    caps = plan_helper.handle_request(
        {"action": "capabilities", "context": {"allowed": []}}
    )
    assert caps["ok"] is True
    assert "logical_cpus" in caps["data"]
    assert "architecture" in caps["data"]

    listed = plan_helper.handle_request(
        {
            "action": "list_working_copies",
            "context": {
                "allowed": [str(tmp_path)],
                "working_copy_overrides": {"working_copy_dir": str(tmp_path / "wc")},
            },
        }
    )
    assert listed["ok"] is True
    assert isinstance(listed["data"]["copies"], list)
    assert "mode" in listed["data"]

    bad_id = plan_helper.handle_request(
        {
            "action": "remove_working_copy",
            "id": "not-hex",
            "context": {"allowed": [str(tmp_path)]},
        }
    )
    assert bad_id["ok"] is False
    assert bad_id["error"]["status"] == 400
    assert bad_id["error"]["code"] == "usage"

    missing = plan_helper.handle_request(
        {
            "action": "remove_working_copy",
            "id": "0" * 64,
            "context": {
                "allowed": [str(tmp_path)],
                "working_copy_overrides": {"working_copy_dir": str(tmp_path / "wc")},
            },
        }
    )
    assert missing["ok"] is False
    assert missing["error"]["status"] == 404
    assert missing["error"]["code"] == "not_found"


def _stat_identity(path: Path) -> dict[str, int]:
    st = path.lstat()
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


@pytest.mark.parametrize("inode", [42, 2**53 + 1, 2**63 + 1, (0x1CA4F0 << 64) | 2])
def test_saved_file_pin_compares_complete_inode(inode: int) -> None:
    info = os.stat_result(
        (stat.S_IFREG | 0o644, inode, 2**63 + 5, 1, 0, 0, 7, 1, 1, 1),
        {"st_mtime_ns": 1_000_000_000},
    )
    wire = json.loads(
        f'{{"dev": {2**63 + 5}, "ino": {inode}, "size": 7, "mtime_ns": 1000000000}}'
    )
    pin = plan_helper._parse_expected_identity(wire)
    assert pin is not None
    assert pin.matches(info)
    assert not dataclasses.replace(pin, ino=inode + 2**64).matches(info)
    assert not dataclasses.replace(pin, dev=0, ino=0).matches(info)


def test_pinned_lookup_verifies_identity_and_refuses_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve() / "allowed"
    sub = root / "run1"
    sub.mkdir(parents=True)

    report = sub / "alice_personal_report.json"
    report.write_text(
        json.dumps(
            {
                "schema": personal_report.SCHEMA_ID,
                "generated": "2026-01-01T00:00:00Z",
                "sample": "Alice",
                "sections": {"overview": {"status": "ok", "summary": "All good"}},
            }
        ),
        encoding="utf-8",
    )
    report_id = _stat_identity(report)

    tsv = sub / "alice_variants.tsv"
    tsv.write_text("chrom\tpos\tgene\nchr1\t100\tBRCA1\n", encoding="utf-8")
    tsv_id = _stat_identity(tsv)

    db_path = sub / "alice_variants.sqlite"
    with contextlib.closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE variants (chrom TEXT, pos INTEGER, gene TEXT)")
        db.execute("INSERT INTO variants VALUES ('chr1', 200, 'BRCA2')")
        db.commit()
    db_id = _stat_identity(db_path)

    # 1. Valid pinned reads succeed for report JSON, TSV, and SQLite.
    rep_ok = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "report_section",
            "args": {"path": str(report)},
            "context": {"allowed": [str(root)], "expected_identity": report_id},
        }
    )
    assert rep_ok["ok"] is True
    assert rep_ok["data"]["sample"] == "Alice"

    tsv_ok = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "query_variants",
            "args": {"path": str(tsv), "limit": 10},
            "context": {"allowed": [str(root)], "expected_identity": tsv_id},
        }
    )
    assert tsv_ok["ok"] is True
    assert tsv_ok["data"]["rows"] == [{"chrom": "chr1", "pos": 100, "gene": "BRCA1"}]

    db_ok = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "query_variants",
            "args": {"path": str(db_path), "limit": 10},
            "context": {"allowed": [str(root)], "expected_identity": db_id},
        }
    )
    assert db_ok["ok"] is True
    assert db_ok["data"]["rows"] == [{"chrom": "chr1", "pos": 200, "gene": "BRCA2"}]

    # 2. Mismatched identity fails closed with 409 file_changed.
    stale_id = {**report_id, "size": report_id["size"] + 1}
    changed = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "report_section",
            "args": {"path": str(report)},
            "context": {"allowed": [str(root)], "expected_identity": stale_id},
        }
    )
    assert changed["ok"] is False
    assert changed["error"]["status"] == 409
    assert changed["error"]["code"] == "file_changed"

    # 3. Cloud-offline pre-check refuses pinned lookup before opening file data.
    monkeypatch.setattr(queries.core_paths, "is_cloud_offline", lambda _info: True)
    offline = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "report_section",
            "args": {"path": str(report)},
            "context": {"allowed": [str(root)], "expected_identity": report_id},
        }
    )
    assert offline["ok"] is False
    assert offline["error"]["status"] == 409
    assert offline["error"]["code"] == "file_online_only"
    monkeypatch.setattr(queries.core_paths, "is_cloud_offline", lambda _info: False)

    # 4. Oversized SQLite fails closed instead of falling back to by-path open.
    monkeypatch.setattr(queries, "MAX_PINNED_SQLITE_BYTES", 16)
    oversized = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "query_variants",
            "args": {"path": str(db_path), "limit": 10},
            "context": {"allowed": [str(root)], "expected_identity": db_id},
        }
    )
    assert oversized["ok"] is False
    assert oversized["error"]["status"] == 413
    assert oversized["error"]["code"] == "too_large"

    # 5. Malformed expected_identity is rejected with 400 usage.
    bad_ident = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "report_section",
            "args": {"path": str(report)},
            "context": {"allowed": [str(root)], "expected_identity": {"size": True}},
        }
    )
    assert bad_ident["ok"] is False
    assert bad_ident["error"]["status"] == 400
    assert bad_ident["error"]["code"] == "usage"

    # 6. Leaf symlink and parent-directory symlink are refused (O_NOFOLLOW).
    if sys.platform != "win32":
        leaf_link = sub / "linked_personal_report.json"
        leaf_link.symlink_to(report)
        leaf_resp = plan_helper.handle_request(
            {
                "action": "lookup",
                "name": "report_section",
                "args": {"path": str(leaf_link)},
                "context": {"allowed": [str(root)], "expected_identity": report_id},
            }
        )
        assert leaf_resp["ok"] is False
        assert leaf_resp["error"]["status"] == 403
        assert leaf_resp["error"]["code"] == "path_not_allowed"

        dir_link = root / "linked_dir"
        dir_link.symlink_to(sub)
        parent_resp = plan_helper.handle_request(
            {
                "action": "lookup",
                "name": "report_section",
                "args": {"path": str(dir_link / report.name)},
                "context": {"allowed": [str(root)], "expected_identity": report_id},
            }
        )
        assert parent_resp["ok"] is False
        assert parent_resp["error"]["status"] == 403
        assert parent_resp["error"]["code"] == "path_not_allowed"


def test_job_coverage_pinned_identity_and_bands(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    bam = root / "sample.bam"
    bam.write_bytes(b"BAM-COVERAGE-BYTES")
    bam_stat = bam.stat()
    bam_fp = wgse_fingerprint(bam)
    assert bam_fp is not None

    bins = root / "sample_bins.tsv"
    bins.write_text(
        "Seq Name\tModel Len\tModel N Len\tDepth 0 fraction\tDepth 1-3 fraction\tDepth 4-7 fraction\tDepth 8+ fraction\n"
        "chr1\t1000\t100\t0.1\t0.2\t0.3\t0.4\n",
        encoding="utf-8",
    )
    bins_stat = bins.stat()
    bins_fp = wgse_fingerprint(bins)
    assert bins_fp is not None

    bam_mtime = datetime.fromtimestamp(bam_stat.st_mtime, timezone.utc).isoformat()
    bins_mtime = datetime.fromtimestamp(bins_stat.st_mtime, timezone.utc).isoformat()
    job_doc = {
        "id": "cov-job-1",
        "op": "qc/coverage",
        "status": "succeeded",
        "params": {"input": str(bam), "bins": True},
        "result": {
            "status": "ok",
            "inputs": [
                {
                    "role": "input",
                    "kind": "bam",
                    "path": str(bam),
                    "exists": True,
                    "size_bytes": bam_stat.st_size,
                    "mtime": bam_mtime,
                    "fingerprint": bam_fp,
                }
            ],
            "outputs": [
                {
                    "role": "coverage_bins",
                    "kind": "tsv",
                    "path": str(bins),
                    "exists": True,
                    "size_bytes": bins_stat.st_size,
                    "mtime": bins_mtime,
                    "fingerprint": bins_fp,
                }
            ],
            "metrics": {"ard_mapped": 28.5, "reads_mapped_pct": 99.2},
            "details": {
                "chromosomes": [
                    {
                        "Seq Name": "chr1",
                        "Map ARD": 28.5,
                        "Breadth Coverage": "98.5%",
                    }
                ]
            },
        },
    }
    bam_id = {
        "dev": bam_stat.st_dev,
        "ino": bam_stat.st_ino,
        "size": bam_stat.st_size,
        "mtime_ns": bam_stat.st_mtime_ns,
    }
    bins_id = {
        "dev": bins_stat.st_dev,
        "ino": bins_stat.st_ino,
        "size": bins_stat.st_size,
        "mtime_ns": bins_stat.st_mtime_ns,
    }

    ok = plan_helper.handle_request(
        {
            "action": "job_coverage",
            "job": job_doc,
            "bins_identity": bins_id,
            "context": {"allowed": [str(root)], "expected_identity": bam_id},
        }
    )
    assert ok["ok"] is True
    from tests.server_contract_validation import validate

    validate(ok["data"], "CoverageOutcome")
    validate(ok["data"]["summary"], "CoverageSummary")
    assert ok["data"]["summary"]["job_id"] == "cov-job-1"
    assert ok["data"]["summary"]["mean_depth"] == 28.5
    assert ok["data"]["bands"]["n_gaps_excluded"] is True
    assert ok["data"]["bands"]["rows"] == [
        {"name": "chr1", "fractions": [0.1, 0.2, 0.3, 0.4]}
    ]

    # Omitting bins_identity reports bands_unavailable without opening the TSV.
    no_bins = plan_helper.handle_request(
        {
            "action": "job_coverage",
            "job": job_doc,
            "context": {"allowed": [str(root)], "expected_identity": bam_id},
        }
    )
    assert no_bins["ok"] is True
    validate(no_bins["data"], "CoverageOutcome")
    assert no_bins["data"]["bands_unavailable"] is True

    # Missing expected_identity fails closed with 400 usage (no pathname fallback).
    missing_pin = plan_helper.handle_request(
        {
            "action": "job_coverage",
            "job": job_doc,
            "bins_identity": bins_id,
            "context": {"allowed": [str(root)]},
        }
    )
    assert missing_pin["ok"] is False
    assert missing_pin["error"]["status"] == 400
    assert missing_pin["error"]["code"] == "usage"

    # Stale expected_identity fails closed with 409 coverage_source_unverified.
    stale = plan_helper.handle_request(
        {
            "action": "job_coverage",
            "job": job_doc,
            "context": {
                "allowed": [str(root)],
                "expected_identity": {**bam_id, "size": bam_stat.st_size + 5},
            },
        }
    )
    assert stale["ok"] is False
    assert stale["error"]["status"] == 409
    assert stale["error"]["code"] == "coverage_source_unverified"


def test_prepare_analysis_batch_rerun_and_alternate_output(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    orig_out = root / "orig_out"
    alt_out = root / "alt_out"
    nonempty_out = root / "nonempty_out"
    for d in (orig_out, alt_out, nonempty_out):
        d.mkdir()
    (nonempty_out / "existing.txt").write_text("busy", encoding="utf-8")
    bam = root / "sample.bam"
    bam.write_bytes(b"BAM")

    # 1. prepare_analysis_batch forces offline network="off" and rejects bad ops.
    id1 = "11111111-1111-4111-8111-111111111111"
    batch_ok = plan_helper.handle_request(
        {
            "action": "prepare_analysis_batch",
            "body": {
                "op": "lineage/mt",
                "jobs": [
                    {
                        "id": id1,
                        "params": {
                            "input": str(bam),
                            "outdir": str(orig_out),
                            "network": "full",
                            "download": True,
                        },
                    }
                ],
            },
            "context": {"allowed": [str(root)], "network": "full"},
        }
    )
    assert batch_ok["ok"] is True
    assert len(batch_ok["data"]["members"]) == 1
    member = batch_ok["data"]["members"][0]
    assert member["id"] == id1
    assert member["params"]["network"] == "off"

    bad_batch = plan_helper.handle_request(
        {
            "action": "prepare_analysis_batch",
            "body": {"op": "tools/list", "jobs": [{"id": id1, "params": {}}]},
            "context": {"allowed": [str(root)]},
        }
    )
    assert bad_batch["ok"] is False
    assert bad_batch["error"]["status"] == 400
    assert bad_batch["error"]["code"] == "usage"

    # 2. describe_rerun + prepare_rerun enforce offline default and strip old network consent.
    failed_job = {
        "id": "orig-sort-1",
        "op": "reads/sort",
        "kind": "job",
        "status": "failed",
        "created": "2026-01-01T00:00:00+00:00",
        "started": "2026-01-01T00:00:01+00:00",
        "params": {
            "input": str(bam),
            "outdir": str(orig_out),
            "network": "full",
            "allow_large_download": True,
        },
    }
    plan = plan_helper.handle_request(
        {
            "action": "describe_rerun",
            "job": failed_job,
            "context": {"allowed": [str(root)]},
        }
    )
    assert plan["ok"] is True
    validate(plan["data"], "OfflineRerun")
    assert plan["data"]["kind"] == "offline"

    prep_rerun = plan_helper.handle_request(
        {
            "action": "prepare_rerun",
            "job": failed_job,
            "offline": True,
            "context": {"allowed": [str(root)], "network": "full"},
        }
    )
    assert prep_rerun["ok"] is True
    assert prep_rerun["data"]["params"]["network"] == "off"
    assert prep_rerun["data"]["params"].get("allow_large_download") is False

    # 3. prepare_alternate_output rejects same/non-empty folder and prepares offline submission.
    same_err = plan_helper.handle_request(
        {
            "action": "prepare_alternate_output",
            "job": failed_job,
            "outdir": str(orig_out),
            "check": True,
            "context": {"allowed": [str(root)]},
        }
    )
    assert same_err["ok"] is False
    assert same_err["error"]["status"] == 409
    assert same_err["error"]["code"] == "same_output_folder"

    nonempty_err = plan_helper.handle_request(
        {
            "action": "prepare_alternate_output",
            "job": failed_job,
            "outdir": str(nonempty_out),
            "check": True,
            "context": {"allowed": [str(root)]},
        }
    )
    assert nonempty_err["ok"] is False
    assert nonempty_err["error"]["status"] == 409
    assert nonempty_err["error"]["code"] == "output_folder_not_empty"

    alt_check = plan_helper.handle_request(
        {
            "action": "prepare_alternate_output",
            "job": failed_job,
            "outdir": str(alt_out),
            "check": True,
            "context": {"allowed": [str(root)]},
        }
    )
    assert alt_check["ok"] is True
    assert alt_check["data"]["check"] is True
    assert isinstance(alt_check["data"]["estimate"], dict)
    validate(alt_check["data"]["estimate"], "Estimate")

    alt_sub = plan_helper.handle_request(
        {
            "action": "prepare_alternate_output",
            "job": failed_job,
            "outdir": str(alt_out),
            "check": False,
            "context": {"allowed": [str(root)]},
        }
    )
    assert alt_sub["ok"] is True
    assert alt_sub["data"]["check"] is False
    assert alt_sub["data"]["submission"]["outdir"] == str(alt_out)
    assert alt_sub["data"]["submission"]["params"]["network"] == "off"


def test_prepare_public_download_review_and_offline_refusal(tmp_path: Path) -> None:
    ref_lib = tmp_path / "reference"
    ref_lib.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(ref_lib))}\n", encoding="utf-8"
    )
    calls = tmp_path / "calls.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    ctx = {
        "allowed": [str(tmp_path)],
        "config_path": str(config),
        "network": "off",
    }
    review = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(calls)},
            },
            "context": ctx,
        }
    )
    assert review["ok"] is True, review
    assert review["data"]["review"] is True
    plan_digest = review["data"]["plan"]["plan"]
    assert len(plan_digest) == 64

    blocked = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(calls)},
                "plan": plan_digest,
                "network": "full",
                "allow_large_download": False,
            },
            "context": ctx,
        }
    )
    assert blocked["ok"] is False
    assert blocked["error"]["status"] == 403
    assert blocked["error"]["code"] == "download_network_blocked"


def test_prepare_public_download_reviews_mitoleaf_for_closest_with_a_tree_file(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import mitoleaf

    ref_lib = tmp_path / "reference"
    ref_lib.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(ref_lib))}\n", encoding="utf-8"
    )
    calls = tmp_path / "calls.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    tree = tmp_path / "tree.yaml"
    tree.write_text("name: custom\n", encoding="utf-8")
    ctx = {"allowed": [str(tmp_path)], "config_path": str(config), "network": "off"}

    def review(options: dict[str, object]) -> dict:
        return plan_helper.handle_request(
            {
                "action": "prepare_public_download",
                "body": {"kind": "analysis", "id": "lineage/mt", "options": options},
                "context": ctx,
            }
        )

    refused = review({"input": str(calls), "tree_file": str(tree)})
    assert refused["ok"] is False
    assert refused["error"]["code"] == "analysis_download_unavailable"
    reviewed = review({"input": str(calls), "tree_file": str(tree), "closest": 10})
    assert reviewed["ok"] is True, reviewed
    plan = reviewed["data"]["plan"]
    assert plan["files"] == [mitoleaf.FILENAME]
    assert plan["folders"] == [str(mitoleaf.table_path(ref_lib).parent.resolve())]
    assert plan["download_bytes"] == mitoleaf.SIZE
    assert plan["licences"] == [mitoleaf.CREDIT]


def test_library_scan_stream_and_import_helpers(tmp_path: Path) -> None:
    mygenomes = tmp_path / "mygenomes"
    intake = tmp_path / "intake" / "Bob"
    mygenomes.mkdir()
    intake.mkdir(parents=True)
    vcf = intake / "bob.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tBOB\n"
        "1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    scan_req = {
        "action": "library_scan",
        "path": str(tmp_path / "intake"),
        "layout": "auto",
        "origin_mode": "auto",
        "depth": "quick",
        "mygenomes_root": str(mygenomes),
        "scan_roots": [str(mygenomes), str(tmp_path / "intake")],
        "context": {"allowed": [str(tmp_path)]},
    }
    quick = plan_helper.handle_request(scan_req)
    assert quick["ok"] is True, quick
    plan = quick["data"]["plan"]
    assert len(plan["entries"]) == 1
    fp = plan["fingerprints"]["0"]
    assert isinstance(fp, str) and fp

    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "r", encoding="utf-8") as stream_in,
        os.fdopen(write_fd, "w", encoding="utf-8") as writer,
    ):
        writer.write(json.dumps({**scan_req, "depth": "deep"}) + "\n")
        writer.flush()
        stream_out = io.StringIO()
        assert plan_helper.run_scan_stream(stream_in, stream_out) == 0
    events = [json.loads(line) for line in stream_out.getvalue().splitlines() if line]
    assert events[-1]["event"] == "done"

    imported = plan_helper.handle_request(
        {
            "action": "library_import",
            "retained": True,
            "mygenomes_root": str(mygenomes),
            "scan_roots": [str(mygenomes), str(tmp_path / "intake")],
            "plan": {
                "schema": plan["schema"],
                "entries": [
                    {
                        "name": "Bob",
                        "sample_id": "BOB",
                        "files": [
                            {
                                "path": str(vcf),
                                "origin": "lab",
                                "fingerprint": fp,
                            }
                        ],
                    }
                ],
                "singlets": [],
            },
            "context": {"allowed": [str(tmp_path)]},
        }
    )
    assert imported["ok"] is True, imported
    assert any(mygenomes.rglob("genome-config.toml"))
    [item] = imported["data"]["imported"]
    validate(item, "LibraryImportItem")


def test_2839_library_scan_producer_matches_closed_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every optional field the scan helper can emit is in the closed schema."""
    from wgsextract_cli.core.mygenomes.catalog import create_entry
    from wgsextract_cli.server import library_scan_helper

    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    entry = create_entry("SAMPLE1", "genome", mygenomes, sample_id="SAMPLE1")
    intake = tmp_path / "intake"
    folder = intake / "SAMPLE1"
    folder.mkdir(parents=True)
    (folder / "SAMPLE1.vcf").write_text(_minimal_vcf_text(), encoding="utf-8")
    (folder / "array.txt").write_text(_minimal_microarray_text(), encoding="utf-8")

    def scanned(*args: object, **kwargs: object) -> dict[str, object]:
        plan = scan(*args, **kwargs)
        plan["limited"] = {"reason": "depth", "limit": 3}
        plan["skipped_links"] = 1
        [proposal] = plan["entries"]
        proposal["files"][0]["online_only"] = True
        return plan

    scan = library_scan_helper.scan
    monkeypatch.setattr(library_scan_helper, "scan", scanned)
    reply = plan_helper.handle_request(
        {
            "action": "library_scan",
            "path": str(intake),
            "mygenomes_root": str(mygenomes),
            "scan_roots": [str(mygenomes), str(intake)],
            "context": {"allowed": [str(tmp_path)]},
        }
    )
    assert reply["ok"] is True, reply
    plan = reply["data"]["plan"]
    del plan["fingerprints"]
    [proposal] = plan["entries"]
    assert proposal["existing"] == entry.id
    assert proposal["existing_person_id"]
    assert proposal["files"][0]["online_only"] is True
    assert plan["limited"] and plan["skipped_links"]
    validate(plan, "LibraryScanResult")
    validate(reply["data"]["progress"], "LibraryScanProgress")


def _minimal_vcf_text(sample: str = "SAMPLE1") -> str:
    return (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=1000>\n"
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        "1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
    )


def _minimal_microarray_text() -> str:
    return (
        "# This data file generated by 23andMe\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t100\tAA\n"
        "rs2\t1\t200\tAG\n"
        "rs3\t1\t300\tCC\n"
        "rs4\t1\t400\tTT\n"
        "rs5\t1\t500\tGG\n"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink confinement")
def test_library_scan_and_import_refuse_replaced_approved_roots(
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    mygenomes = base / "mygenomes"
    mygenomes.mkdir()
    outside = base / "outside"
    outside.mkdir()
    outside_vcf = outside / "secret.vcf"
    outside_vcf.write_text(_minimal_vcf_text("SECRET"), encoding="utf-8")

    # 1. Approved scan / browse-only root replaced with a symlink to outside.
    replaced_intake = base / "intake"
    replaced_intake.symlink_to(outside)
    req = {
        "action": "library_scan",
        "path": str(replaced_intake),
        "layout": "auto",
        "origin_mode": "auto",
        "depth": "quick",
        "mygenomes_root": str(mygenomes),
        "scan_roots": [str(mygenomes), str(replaced_intake)],
        "context": {"allowed": [str(mygenomes)]},
    }
    quick = plan_helper.handle_request(req)
    assert quick["ok"] is False
    assert quick["error"]["status"] == 403
    assert quick["error"]["code"] == "path_not_allowed"

    val = plan_helper.handle_request({**req, "action": "library_scan_validate"})
    assert val["ok"] is False
    assert val["error"]["status"] == 403
    assert val["error"]["code"] == "path_not_allowed"

    imp = plan_helper.handle_request(
        {
            "action": "library_import",
            "retained": False,
            "mygenomes_root": str(mygenomes),
            "scan_roots": [str(mygenomes), str(replaced_intake)],
            "plan": {
                "schema": "wgsextract.mygenomes-plan/1",
                "entries": [
                    {
                        "name": "Secret",
                        "sample_id": "SECRET",
                        "files": [
                            {
                                "path": str(replaced_intake / "secret.vcf"),
                                "origin": "lab",
                            }
                        ],
                    }
                ],
                "singlets": [],
            },
            "context": {"allowed": [str(mygenomes)]},
        }
    )
    assert imp["ok"] is False
    assert imp["error"]["status"] == 403
    assert imp["error"]["code"] == "path_not_allowed"
    assert not list(mygenomes.iterdir())

    # 2. My Genomes root replaced with a symlink to outside is refused on scan and import.
    real_intake = base / "real_intake"
    real_intake.mkdir()
    local_vcf = real_intake / "alice.vcf"
    local_vcf.write_text(_minimal_vcf_text("ALICE"), encoding="utf-8")
    replaced_mg = base / "linked_mygenomes"
    replaced_mg.symlink_to(outside)

    mg_scan = plan_helper.handle_request(
        {
            "action": "library_scan",
            "path": str(real_intake),
            "layout": "auto",
            "origin_mode": "auto",
            "depth": "quick",
            "mygenomes_root": str(replaced_mg),
            "scan_roots": [str(real_intake)],
            "context": {"allowed": [str(real_intake)]},
        }
    )
    assert mg_scan["ok"] is False
    assert mg_scan["error"]["status"] == 403
    assert mg_scan["error"]["code"] == "path_not_allowed"

    mg_imp = plan_helper.handle_request(
        {
            "action": "library_import",
            "retained": False,
            "mygenomes_root": str(replaced_mg),
            "scan_roots": [str(real_intake)],
            "plan": {
                "schema": "wgsextract.mygenomes-plan/1",
                "entries": [
                    {
                        "name": "Alice",
                        "sample_id": "ALICE",
                        "files": [{"path": str(local_vcf), "origin": "lab"}],
                    }
                ],
                "singlets": [],
            },
            "context": {"allowed": [str(real_intake)]},
        }
    )
    assert mg_imp["ok"] is False
    assert mg_imp["error"]["status"] == 403
    assert mg_imp["error"]["code"] == "path_not_allowed"
    assert not any(p.name == "Alice" for p in outside.iterdir())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink confinement")
def test_mygenomes_catalog_discovery_and_singlet_creation_confined(
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    mygenomes = base / "mygenomes"
    intake = base / "intake"
    outside = base / "outside"
    mygenomes.mkdir()
    intake.mkdir()
    outside.mkdir()

    # 1. Linked catalog folder + linked genome-config.toml inside My Genomes.
    #    Make the outside catalog malformed TOML so ANY read attempt would raise!
    outside_person = outside / "SecretPerson"
    outside_person.mkdir()
    (outside_person / "genome-config.toml").write_text(
        "not valid toml = [[\n", encoding="utf-8"
    )
    (mygenomes / "LinkedPerson").symlink_to(outside_person)

    real_person = mygenomes / "RealPerson"
    real_person.mkdir()
    outside_cfg = outside / "secret-config.toml"
    outside_cfg.write_text("not valid toml = [[\n", encoding="utf-8")
    (real_person / "genome-config.toml").symlink_to(outside_cfg)

    vcf = intake / "alice.vcf"
    vcf.write_text(_minimal_vcf_text("ALICE"), encoding="utf-8")

    # Scan MUST succeed without reading either linked catalog (otherwise malformed TOML would fail).
    scan_resp = plan_helper.handle_request(
        {
            "action": "library_scan",
            "path": str(intake),
            "layout": "auto",
            "origin_mode": "auto",
            "depth": "quick",
            "mygenomes_root": str(mygenomes),
            "scan_roots": [str(mygenomes), str(intake)],
            "context": {"allowed": [str(mygenomes), str(intake)]},
        }
    )
    assert scan_resp["ok"] is True, scan_resp
    assert len(scan_resp["data"]["plan"]["entries"]) == 1

    # 2. Linked Microarray Singlets parent MUST be refused before creating any dir/catalog outside.
    outside_singlets = outside / "singlets_target"
    outside_singlets.mkdir()
    (mygenomes / "Microarray Singlets").symlink_to(outside_singlets)

    chip = intake / "genome_Jane_Doe_v5.txt"
    chip.write_text(_minimal_microarray_text(), encoding="utf-8")

    singlet_imp = plan_helper.handle_request(
        {
            "action": "library_import",
            "retained": False,
            "mygenomes_root": str(mygenomes),
            "scan_roots": [str(mygenomes), str(intake)],
            "plan": {
                "schema": "wgsextract.mygenomes-plan/1",
                "entries": [],
                "singlets": [
                    {
                        "name": "Jane Doe",
                        "sample_id": "",
                        "files": [{"path": str(chip), "origin": "lab"}],
                    }
                ],
            },
            "context": {"allowed": [str(mygenomes), str(intake)]},
        }
    )
    assert singlet_imp["ok"] is False
    assert singlet_imp["error"]["status"] == 403
    assert singlet_imp["error"]["code"] == "path_not_allowed"
    assert list(outside_singlets.iterdir()) == []


def test_variant_verdicts_does_not_recall_online_only_or_follow_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.pinned_folder import PinnedFolder
    from wgsextract_cli.server import library_variant_facts

    base = tmp_path.resolve()
    verdict_path = base / "library-variant-facts.json"
    verdict_path.write_text(
        json.dumps({"k1": ["variant_truncated", "cut off"]}), encoding="utf-8"
    )

    # 1. Online-only placeholder MUST NOT be opened by VariantVerdicts.__init__.
    opened_files: list[str] = []
    real_open = PinnedFolder.open

    def spy_open(self: PinnedFolder, name: str, flags: int, mode: int = 0o666) -> int:
        opened_files.append(name)
        return real_open(self, name, flags, mode)

    monkeypatch.setattr(PinnedFolder, "open", spy_open)
    monkeypatch.setattr(library_variant_facts, "is_cloud_offline", lambda _info: True)

    verdicts = library_variant_facts.VariantVerdicts(verdict_path)
    assert opened_files == []
    assert verdicts._verdicts == {}

    # 2. Symlinked verdict cache MUST NOT be opened.
    if sys.platform != "win32":
        monkeypatch.setattr(
            library_variant_facts, "is_cloud_offline", lambda _info: False
        )
        outside = base / "outside.json"
        outside.write_text(
            json.dumps({"k2": ["variant_truncated", "outside"]}), encoding="utf-8"
        )
        link_path = base / "linked-verdicts.json"
        link_path.symlink_to(outside)
        opened_files.clear()
        linked_verdicts = library_variant_facts.VariantVerdicts(link_path)
        assert opened_files == []
        assert linked_verdicts._verdicts == {}


def test_deep_scan_stream_emits_chunked_plan_and_large_import_mode(
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    mygenomes = base / "mygenomes"
    intake = base / "intake" / "Carol"
    mygenomes.mkdir()
    intake.mkdir(parents=True)
    vcf = intake / "carol.vcf"
    vcf.write_text(_minimal_vcf_text("CAROL"), encoding="utf-8")

    scan_req = {
        "action": "library_scan",
        "path": str(base / "intake"),
        "layout": "auto",
        "origin_mode": "auto",
        "depth": "deep",
        "mygenomes_root": str(mygenomes),
        "scan_roots": [str(mygenomes), str(base / "intake")],
        "context": {"allowed": [str(base)]},
    }
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "r", encoding="utf-8") as stream_in,
        os.fdopen(write_fd, "w", encoding="utf-8") as writer,
    ):
        writer.write(json.dumps(scan_req) + "\n")
        writer.flush()
        stream_out = io.StringIO()
        assert plan_helper.run_scan_stream(stream_in, stream_out) == 0

    events = [json.loads(line) for line in stream_out.getvalue().splitlines() if line]
    event_names = [e["event"] for e in events]
    assert "plan_meta" in event_names
    assert "plan_proposal" in event_names
    assert "plan_files" in event_names
    assert events[-1]["event"] == "done"
    assert "plan" not in events[-1]

    # --library-import mode accepts >4 MiB library_import payloads while refusing other actions.
    padding_entry = {"path": str(vcf), "include": False}
    entry_bytes = len(json.dumps(padding_entry).encode("utf-8"))
    big_padding = [padding_entry] * (plan_helper.MAX_REQUEST_BYTES // entry_bytes + 1)
    big_import_payload = json.dumps(
        {
            "action": "library_import",
            "retained": False,
            "mygenomes_root": str(mygenomes),
            "scan_roots": [str(mygenomes), str(base / "intake")],
            "plan": {
                "schema": "wgsextract.mygenomes-plan/1",
                "entries": [
                    {
                        "name": "Carol",
                        "sample_id": "CAROL",
                        "files": [{"path": str(vcf), "origin": "lab"}, *big_padding],
                    }
                ],
                "singlets": [],
            },
            "context": {"allowed": [str(base)]},
        }
    )
    assert len(big_import_payload.encode("utf-8")) > plan_helper.MAX_REQUEST_BYTES

    # Default run_stream rejects >4 MiB.
    small_out = io.StringIO()
    plan_helper.run_stream(io.StringIO(big_import_payload), small_out)
    assert json.loads(small_out.getvalue())["error"]["status"] == 413

    # Dedicated library-import stream accepts >4 MiB and completes the import.
    big_out = io.StringIO()
    plan_helper.run_stream(
        io.StringIO(big_import_payload),
        big_out,
        max_request_bytes=plan_helper.MAX_LIBRARY_IMPORT_REQUEST_BYTES,
        allowed_actions=frozenset({"library_import"}),
    )
    big_resp = json.loads(big_out.getvalue())
    assert big_resp["ok"] is True, big_resp
    assert len(big_resp["data"]["imported"]) == 1

    # Non-import action is refused in library-import mode.
    wrong_out = io.StringIO()
    plan_helper.run_stream(
        io.StringIO(json.dumps({"action": "list_ops"})),
        wrong_out,
        max_request_bytes=plan_helper.MAX_LIBRARY_IMPORT_REQUEST_BYTES,
        allowed_actions=frozenset({"library_import"}),
    )
    assert json.loads(wrong_out.getvalue())["error"]["status"] == 400


def test_library_suggest_without_reference_or_config_path_does_not_keyerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import library_suggest

    base = tmp_path.resolve()
    root = base / "genomes"
    root.mkdir()
    vcf = root / "sample.vcf"
    vcf.write_text(_minimal_vcf_text("S1"), encoding="utf-8")
    ref_dir = base / "refs"
    ref_dir.mkdir()
    monkeypatch.setattr(library_suggest, "default_reference_library", lambda: ref_dir)

    result = library_suggest.empty_suggestion()
    # Intentionally omit "reference" and "config_path" to mirror Go's request without config_path.
    req = library_suggest.ComparisonRequest(
        root=library_suggest._id(root),
        path="sample.vcf",
        library_roots=[str(root)],
        browse_roots=[str(root)],
        registry_path=str(base / "library.json"),
        config_path=None,
        reference=None,
        panels=[],
    )
    req_without_reference = dict(req)
    req_without_reference.pop("reference")
    req_without_reference.pop("config_path")
    library_suggest._compare(req_without_reference, result)  # type: ignore[arg-type]
    assert result["status"] == "insufficient_data"
    assert result["reason"] == "panel_unavailable"


def test_library_suggest_consumes_go_library_snapshot_without_python_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import library_suggest

    base = tmp_path.resolve()
    root = base / "genomes"
    alice_dir = root / "Alice"
    alice_dir.mkdir(parents=True)
    source_vcf = root / "incoming.vcf"
    source_vcf.write_text(_minimal_vcf_text("S1"), encoding="utf-8")
    cand_vcf = alice_dir / "alice.vcf"
    cand_vcf.write_text(_minimal_vcf_text("Alice"), encoding="utf-8")
    offline_vcf = alice_dir / "offline.vcf"
    offline_vcf.write_text(_minimal_vcf_text("Offline"), encoding="utf-8")
    ref_dir = base / "refs"
    ref_dir.mkdir()

    # Provide a dummy panel and fingerprint/compare hooks so we verify snapshot filtering directly.
    monkeypatch.setattr(
        library_suggest, "load_panels", lambda *_args, **_kw: [object()]
    )
    monkeypatch.setattr(
        library_suggest, "fingerprint", lambda *_args, **_kw: {"calls": 1}
    )
    compared_count = 0

    def _fake_compare(_a: object, _b: object) -> library_suggest.Evidence:
        nonlocal compared_count
        compared_count += 1
        return library_suggest.Evidence(
            shared_sites=500,
            chromosomes=22,
            relatedness=0.99,
            ibs0=0,
        )

    monkeypatch.setattr(library_suggest, "compare", _fake_compare)

    result = library_suggest.empty_suggestion()
    req: library_suggest.ComparisonRequest = {
        "root": library_suggest._id(root),
        "path": "incoming.vcf",
        "library_roots": [str(root)],
        "browse_roots": [str(root)],
        "registry_path": str(base / "library.json"),
        "reference": str(ref_dir),
        "panels": [{"sha256": "0" * 64, "name": "p.vcf", "build": "hg38"}],
        "library_snapshot": {
            "truncated": True,
            "people": [
                {
                    "id": "person-alice",
                    "files": [
                        {
                            "id": library_suggest._id(cand_vcf),
                            "kind": "VCF",
                            "location": str(cand_vcf),
                            "size_bytes": cand_vcf.stat().st_size,
                            "status": "ready",
                        },
                        {
                            "id": library_suggest._id(offline_vcf),
                            "kind": "VCF",
                            "location": str(offline_vcf),
                            "size_bytes": offline_vcf.stat().st_size,
                            "status": "online_only",
                        },
                    ],
                }
            ],
            "unassigned": [],
        },
    }
    library_suggest._compare(req, result)
    assert compared_count == 1
    assert result["compared"] == 1
    assert result["incomplete"] is True
    assert len(result["matches"]) == 1
    assert result["matches"][0]["person_id"] == "person-alice"


def test_library_suggestion_refreshes_when_only_unsampled_calls_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import library_suggest as suggest

    base = tmp_path.resolve()
    root = base / "genomes"
    root.mkdir()
    source = root / "incoming.vcf"
    candidate = root / "candidate.vcf"
    panel = {}
    rows = [
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422>\n",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n",
    ]
    for pos in range(1, 801):
        chrom = str((pos - 1) // 100 + 1)
        panel[chrom.encode(), pos] = (chrom.encode(), pos, b"A", b"G")
        gt = "0/1" if pos % 2 else "0/0"
        rows.append(f"{chrom}\t{pos}\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t{gt}:30:50\n")
    original = "".join(rows).encode()
    source.write_bytes(original)
    candidate.write_bytes(original)
    info = candidate.stat()
    monkeypatch.setattr(suggest, "load_panels", lambda *_: {"hg38": panel})
    opened = suggest.opened_genome

    @contextlib.contextmanager
    def opened_with_creation_time(*args, **kwargs):
        with opened(*args, **kwargs) as (selection, stream):
            # Windows ctime is creation time and does not change on in-place edits.
            if selection.path == candidate:
                selection = dataclasses.replace(selection, info=info)
            yield selection, stream

    monkeypatch.setattr(suggest, "opened_genome", opened_with_creation_time)
    item = {
        "id": suggest._id(candidate),
        "kind": "VCF",
        "location": str(candidate),
        "size_bytes": len(original),
    }
    request = {
        "root": suggest._id(root),
        "path": source.name,
        "library_roots": [str(root)],
        "browse_roots": [str(root)],
        "registry_path": str(base / "library.json"),
        "reference": str(base),
        "panels": [],
        "library_snapshot": {"people": [{"id": "alice", "files": [item]}]},
    }
    first = suggest.empty_suggestion()
    cache = suggest._compare(request, first)
    assert first["status"] == "match" and cache is not None
    cache.save()
    changed = original[5000:12000].replace(b"0/0", b"1/1")
    candidate.write_bytes(original[:5000] + changed + original[12000:])
    os.utime(candidate, ns=(info.st_atime_ns, info.st_mtime_ns))
    second = suggest.empty_suggestion()
    suggest._compare(request, second)
    assert second["status"] == "no_match"


def test_preflight_actions_dispatch_table_and_idempotency_complete() -> None:
    assert set(plan_helper.PREFLIGHT_ACTIONS) == set(plan_helper._ACTION_HANDLERS)
    assert plan_helper.PREFLIGHT_ACTIONS[plan_helper.ACTION_LIST_OPS] is True
    assert (
        plan_helper.PREFLIGHT_ACTIONS[plan_helper.ACTION_REMOVE_WORKING_COPY] is False
    )
    assert plan_helper.PREFLIGHT_ACTIONS[plan_helper.ACTION_LIBRARY_IMPORT] is False


def test_run_serve_loop_reuses_worker_isolates_stdout_and_reloads_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_a = tmp_path / "a.toml"
    cfg_a.write_text("output_dir = 'out-a'\n", encoding="utf-8")
    cfg_b = tmp_path / "b.toml"
    cfg_b.write_text("output_dir = 'out-b'\n", encoding="utf-8")

    observed_outdirs: list[str] = []
    real_handle = plan_helper.handle_request

    def noisy_handle(req: dict[str, object]) -> plan_helper.HelperResponse:
        print("stray diagnostic stdout that must not corrupt NDJSON framing")
        observed_outdirs.append(str(plan_helper.settings.get("output_dir")))
        return real_handle(req)

    monkeypatch.setattr(plan_helper, "handle_request", noisy_handle)

    lines = "\n".join(
        [
            json.dumps(
                {
                    "action": "list_ops",
                    "context": {"allowed": [], "config_path": str(cfg_a)},
                }
            ),
            json.dumps(
                {
                    "action": "list_ops",
                    "context": {"allowed": [], "config_path": str(cfg_b)},
                }
            ),
            "not-valid-json",
            json.dumps(
                {
                    "action": "list_lookups",
                    "context": {"allowed": []},
                }
            ),
        ]
    )
    out = io.StringIO()
    assert plan_helper.run_serve_loop(io.StringIO(lines + "\n"), out) == 0
    responses = [json.loads(line) for line in out.getvalue().splitlines() if line]
    assert responses[0] == {"ready": True, "protocol": 1}
    assert len(responses) == 5
    assert responses[1]["ok"] is True
    assert responses[2]["ok"] is True
    assert responses[3]["ok"] is False and responses[3]["error"]["status"] == 400
    assert responses[4]["ok"] is True
    assert observed_outdirs[0].endswith("out-a")
    assert observed_outdirs[1].endswith("out-b")


def test_run_serve_loop_clears_catalog_allowlist_cache_between_requests(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server import library_mygenomes

    sentinel = tmp_path / "mygenomes"
    library_mygenomes._ALLOWED_CACHE[sentinel] = ((), frozenset(), frozenset())
    req = json.dumps({"action": "list_lookups", "context": {"allowed": []}}) + "\n"
    out = io.StringIO()
    assert plan_helper.run_serve_loop(io.StringIO(req), out) == 0
    assert sentinel not in library_mygenomes._ALLOWED_CACHE


@pytest.mark.parametrize(
    ("op", "surface", "expected_prefix"),
    [
        ("lineage/y", "person", "ancestry"),
        ("lineage/mt", "person", "ancestry"),
        ("lineage/y-str", "person", "ancestry"),
        ("ancestry/admixture", "person", "ancestry"),
        ("ancestry/relate", "tools", "relate"),
        ("report/hirisplex-s", "tools", "hirisplex"),
        ("lineage/y", "tools", "ancestry"),
        ("lineage/mt", "api", "ancestry"),
        ("lineage/y", None, "ancestry"),
    ],
)
def test_prepare_and_estimate_isolate_lineage_and_fixed_filename_ops_across_surfaces(
    tmp_path: Path,
    op: str,
    surface: str | None,
    expected_prefix: str,
) -> None:
    out_root = tmp_path / "output"
    out_root.mkdir()
    sample = tmp_path / "byron.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tbyron\n",
        encoding="utf-8",
    )
    second = tmp_path / "ken.vcf"
    second.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tken\n",
        encoding="utf-8",
    )
    job_id = "11111111-2222-4333-8444-555555555555"
    params: dict[str, object] = (
        {"inputs": [str(sample), str(second)]}
        if op == "ancestry/relate"
        else {"input": str(sample)}
    )
    origin = {"surface": surface} if surface is not None else None
    ctx = {
        "allowed": [str(tmp_path)],
        "default_outdir": str(out_root),
        "network": "off",
    }

    prep = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": op,
            "params": params,
            "job_id": job_id,
            **({"origin": origin} if origin is not None else {}),
            "context": ctx,
        }
    )
    assert prep["ok"] is True, prep
    expected_dir = str((out_root / f"{expected_prefix}-{job_id}").resolve())
    assert prep["data"]["outdir"] == expected_dir
    assert prep["data"]["params"]["outdir"] == expected_dir
    assert prep["data"].get("isolated_outdir") is True

    # Explicit outdir must remain untouched (even if named like an isolated dir).
    explicit_out = tmp_path / "chosen" / f"{expected_prefix}-{job_id}"
    explicit_out.mkdir(parents=True)
    explicit = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": op,
            "params": {**params, "outdir": str(explicit_out)},
            "job_id": job_id,
            **({"origin": origin} if origin is not None else {}),
            "context": ctx,
        }
    )
    assert explicit["ok"] is True, explicit
    assert explicit["data"]["outdir"] == str(explicit_out.resolve())
    assert not explicit["data"].get("isolated_outdir")


def test_prepare_analysis_batch_isolates_members_when_outdir_omitted(
    tmp_path: Path,
) -> None:
    out_root = tmp_path / "output"
    out_root.mkdir()
    byron = tmp_path / "byron.vcf"
    ladan = tmp_path / "ladan.vcf"
    header = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\ts\n"
    byron.write_text(header, encoding="utf-8")
    ladan.write_text(header, encoding="utf-8")
    id_a = "aaaaaaaa-1111-4111-8111-111111111111"
    id_b = "bbbbbbbb-2222-4222-8222-222222222222"

    resp = plan_helper.handle_request(
        {
            "action": "prepare_analysis_batch",
            "body": {
                "op": "lineage/mt",
                "jobs": [
                    {"id": id_a, "params": {"input": str(byron)}},
                    {"id": id_b, "params": {"input": str(ladan)}},
                ],
            },
            "context": {
                "allowed": [str(tmp_path)],
                "default_outdir": str(out_root),
                "network": "off",
            },
        }
    )
    assert resp["ok"] is True, resp
    by_id = {m["id"]: m["outdir"] for m in resp["data"]["members"]}
    assert by_id[id_a] == str((out_root / f"batch-{id_a}").resolve())
    assert by_id[id_b] == str((out_root / f"batch-{id_b}").resolve())
    assert by_id[id_a] != by_id[id_b]


def test_estimate_and_prepare_match_isolation_explicit_outdir_and_folder_scope(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir()
    out_root = allowed_root / "output"
    out_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sample = allowed_root / "byron.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tbyron\n",
        encoding="utf-8",
    )
    job_id = "33333333-4444-4555-8666-777777777777"
    ctx = {
        "allowed": [str(allowed_root)],
        "default_outdir": str(out_root),
        "network": "off",
    }

    est = plan_helper.handle_request(
        {
            "action": "estimate",
            "op": "lineage/y",
            "params": {"input": str(sample)},
            "job_id": job_id,
            "origin": {"surface": "person", "people": ["Byron"]},
            "context": ctx,
        }
    )
    assert est["ok"] is True, est
    expected_dir = str((out_root / f"ancestry-{job_id}").resolve())
    assert est["data"]["params"]["outdir"] == expected_dir

    prep = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "lineage/y",
            "params": {"input": str(sample)},
            "job_id": job_id,
            "origin": {"surface": "person", "people": ["Byron"]},
            "context": ctx,
        }
    )
    assert prep["ok"] is True, prep
    assert prep["data"]["outdir"] == expected_dir
    assert prep["data"]["params"]["outdir"] == expected_dir

    # Explicit allowed outdir is preserved identically by estimate and prepare.
    custom = allowed_root / "custom"
    custom.mkdir()
    est_custom = plan_helper.handle_request(
        {
            "action": "estimate",
            "op": "lineage/y",
            "params": {"input": str(sample), "outdir": str(custom)},
            "job_id": job_id,
            "context": ctx,
        }
    )
    assert est_custom["ok"] is True, est_custom
    assert est_custom["data"]["params"]["outdir"] == str(custom.resolve())

    # Unallowed outdir is rejected by both estimate and prepare.
    est_outside = plan_helper.handle_request(
        {
            "action": "estimate",
            "op": "lineage/y",
            "params": {"input": str(sample), "outdir": str(outside)},
            "job_id": job_id,
            "context": ctx,
        }
    )
    assert (
        est_outside["ok"] is False
        and est_outside["error"]["code"] == "path_not_allowed"
    )

    prep_outside = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "lineage/y",
            "params": {"input": str(sample), "outdir": str(outside)},
            "job_id": job_id,
            "context": ctx,
        }
    )
    assert (
        prep_outside["ok"] is False
        and prep_outside["error"]["code"] == "path_not_allowed"
    )


def test_prepare_public_download_analysis_isolates_distinct_launches_without_plan_drift(
    tmp_path: Path,
) -> None:
    out_root = tmp_path / "output"
    out_root.mkdir()
    ref_lib = tmp_path / "reflib"
    ref_lib.mkdir()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"reference_library = {json.dumps(str(ref_lib))}\n"
        f"output_directory = {json.dumps(str(out_root))}\n",
        encoding="utf-8",
    )
    sample = tmp_path / "byron.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tbyron\n",
        encoding="utf-8",
    )
    ctx = {
        "allowed": [str(tmp_path)],
        "config_path": str(cfg),
        "default_outdir": str(out_root),
        "network": "full",
        "allow_large_download": False,
    }

    review = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(sample)},
            },
            "context": ctx,
        }
    )
    assert review["ok"] is True and review["data"]["review"] is True, review
    plan_hash = review["data"]["plan"]["plan"]

    id_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    id_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    launch_a = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "job_id": id_a,
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(sample)},
                "plan": plan_hash,
                "network": "full",
                "allow_large_download": False,
            },
            "context": ctx,
        }
    )
    launch_b = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "job_id": id_b,
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(sample)},
                "plan": plan_hash,
                "network": "full",
                "allow_large_download": False,
            },
            "context": ctx,
        }
    )
    assert launch_a["ok"] is True and launch_b["ok"] is True, (launch_a, launch_b)
    assert launch_a["data"]["submission"]["outdir"] == str(
        (out_root / f"ancestry-{id_a}").resolve()
    )
    assert launch_b["data"]["submission"]["outdir"] == str(
        (out_root / f"ancestry-{id_b}").resolve()
    )

    # Explicit outdir in options is preserved untouched.
    explicit_out = tmp_path / "explicit-mt"
    explicit_out.mkdir()
    review_exp = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(sample), "outdir": str(explicit_out)},
            },
            "context": ctx,
        }
    )
    assert review_exp["ok"] is True, review_exp
    launch_exp = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "job_id": id_a,
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(sample), "outdir": str(explicit_out)},
                "plan": review_exp["data"]["plan"]["plan"],
                "network": "full",
                "allow_large_download": False,
            },
            "context": ctx,
        }
    )
    assert launch_exp["ok"] is True, launch_exp
    assert launch_exp["data"]["submission"]["outdir"] == str(explicit_out.resolve())


def test_prepare_rerun_allocates_fresh_isolated_dir_and_preserves_explicit_and_resume(
    tmp_path: Path,
) -> None:
    out_root = tmp_path / "output"
    out_root.mkdir()
    sample = tmp_path / "byron.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tbyron\n",
        encoding="utf-8",
    )
    orig_id = "11111111-1111-4111-8111-111111111111"
    new_id = "22222222-2222-4222-8222-222222222222"
    orig_isolated = out_root / f"ancestry-{orig_id}"
    orig_isolated.mkdir()
    ctx = {
        "allowed": [str(tmp_path)],
        "default_outdir": str(out_root),
        "network": "off",
    }

    # 1. Fresh rerun of a defaulted (isolated_outdir=True) job allocates a new isolated folder.
    fresh = plan_helper.handle_request(
        {
            "action": "prepare_rerun",
            "job_id": new_id,
            "resume": False,
            "offline": True,
            "job": {
                "id": orig_id,
                "op": "lineage/y",
                "status": "succeeded",
                "isolated_outdir": True,
                "params": {"input": str(sample), "outdir": str(orig_isolated)},
            },
            "context": ctx,
        }
    )
    assert fresh["ok"] is True, fresh
    assert fresh["data"]["outdir"] == str((out_root / f"ancestry-{new_id}").resolve())
    assert fresh["data"]["outdir"] != str(orig_isolated.resolve())
    assert fresh["data"].get("isolated_outdir") is True

    # 2. Fresh rerun of an explicit caller-chosen outdir preserves that exact folder verbatim,
    #    even when the folder basename literally matches ancestry-<orig_id>!
    explicit_dir = tmp_path / "chosen" / f"ancestry-{orig_id}"
    explicit_dir.mkdir(parents=True)
    explicit = plan_helper.handle_request(
        {
            "action": "prepare_rerun",
            "job_id": new_id,
            "resume": False,
            "offline": True,
            "job": {
                "id": orig_id,
                "op": "lineage/y",
                "status": "succeeded",
                "params": {"input": str(sample), "outdir": str(explicit_dir)},
            },
            "context": ctx,
        }
    )
    assert explicit["ok"] is True, explicit
    assert explicit["data"]["outdir"] == str(explicit_dir.resolve())
    assert not explicit["data"].get("isolated_outdir")

    # 3. Genuine step-resume (resume=True) keeps the original isolated directory AND carries
    #    isolated_outdir=True forward so a subsequent fresh rerun allocates a new directory.
    resumable_dir = out_root / f"batch-{orig_id}"
    resumable_dir.mkdir()
    bam = tmp_path / "byron.bam"
    bam.write_bytes(b"bam")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    resumed = plan_helper.handle_request(
        {
            "action": "prepare_rerun",
            "job_id": new_id,
            "resume": True,
            "offline": True,
            "job": {
                "id": orig_id,
                "op": "reads/realign",
                "status": "interrupted",
                "isolated_outdir": True,
                "params": {
                    "input": str(bam),
                    "ref": str(ref),
                    "outdir": str(resumable_dir),
                    "restart": False,
                    "force_steps": [],
                },
            },
            "context": ctx,
        }
    )
    assert resumed["ok"] is True, resumed
    assert resumed["data"]["outdir"] == str(resumable_dir.resolve())
    assert resumed["data"].get("isolated_outdir") is True

    # 4. A later fresh rerun of that step-resumed job (whose ID is new_id, while its outdir
    #    is still batch-<orig_id>) allocates a fresh isolated directory batch-<third_id>.
    third_id = "33333333-3333-4333-8333-333333333333"
    fresh_after_resume = plan_helper.handle_request(
        {
            "action": "prepare_rerun",
            "job_id": third_id,
            "resume": False,
            "offline": True,
            "job": {
                "id": new_id,
                "op": "reads/realign",
                "status": "succeeded",
                "isolated_outdir": resumed["data"]["isolated_outdir"],
                "params": resumed["data"]["params"],
            },
            "context": ctx,
        }
    )
    assert fresh_after_resume["ok"] is True, fresh_after_resume
    assert fresh_after_resume["data"]["outdir"] == str(
        (out_root / f"batch-{third_id}").resolve()
    )
    assert fresh_after_resume["data"]["outdir"] != str(resumable_dir.resolve())
    assert fresh_after_resume["data"].get("isolated_outdir") is True


def test_prepare_info_chip_detailed_isolates_same_named_inputs(
    tmp_path: Path, packaged_templates: Context
) -> None:
    """Two people with identically named microarray files (genome.txt) must not overwrite
    each other's genome_raw_info.html or manifest when sharing a default output root."""
    from wgsextract_cli import api

    out_root = tmp_path / "output"
    out_root.mkdir()
    alice_dir = tmp_path / "alice"
    bob_dir = tmp_path / "bob"
    alice_dir.mkdir()
    bob_dir.mkdir()
    alice_raw = alice_dir / "genome.txt"
    bob_raw = bob_dir / "genome.txt"
    alice_raw.write_text(
        "# 23andMe raw data\n# build 37\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1000\tAA\n",
        encoding="utf-8",
    )
    bob_raw.write_text(
        "# 23andMe raw data\n# build 37\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1000\tGG\nrs2\t1\t2000\tCC\n",
        encoding="utf-8",
    )

    id_a = "aaaaaaaa-1111-4111-8111-111111111111"
    id_b = "bbbbbbbb-2222-4222-8222-222222222222"
    ctx = {
        "allowed": [str(tmp_path)],
        "default_outdir": str(out_root),
        "network": "off",
    }

    prep_a = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "microarray/identify",
            "params": {"input": str(alice_raw), "detailed": True},
            "job_id": id_a,
            "origin": {"surface": "person", "people": ["Alice"]},
            "context": ctx,
        }
    )
    prep_b = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "microarray/identify",
            "params": {"input": str(bob_raw), "detailed": True},
            "job_id": id_b,
            "origin": {"surface": "person", "people": ["Bob"]},
            "context": ctx,
        }
    )
    assert prep_a["ok"] is True, prep_a
    assert prep_b["ok"] is True, prep_b
    dir_a = (out_root / f"chip-{id_a}").resolve()
    dir_b = (out_root / f"chip-{id_b}").resolve()
    assert prep_a["data"]["outdir"] == str(dir_a)
    assert prep_b["data"]["outdir"] == str(dir_b)
    assert prep_a["data"].get("isolated_outdir") is True
    assert prep_b["data"].get("isolated_outdir") is True

    # Run both detailed microarray/identify jobs and confirm neither overwrites the other's HTML or manifest.
    res_a = packaged_templates.copy().run(
        api.microarray.identify,
        api.MicroarrayIdentifyParams(input=alice_raw, detailed=True, outdir=dir_a),
    )
    res_b = packaged_templates.copy().run(
        api.microarray.identify,
        api.MicroarrayIdentifyParams(input=bob_raw, detailed=True, outdir=dir_b),
    )
    assert res_a.status == "ok" and res_b.status == "ok"
    html_a = dir_a / "genome_raw_info.html"
    html_b = dir_b / "genome_raw_info.html"
    assert html_a.is_file() and html_b.is_file()
    assert (dir_a / "manifests" / "genome_raw_info.manifest.json").is_file()
    assert (dir_b / "manifests" / "genome_raw_info.manifest.json").is_file()
    assert res_a.metrics["probes"] == 1
    assert res_b.metrics["probes"] == 2

    # Explicit outdir stays untouched.
    explicit_dir = tmp_path / "explicit_chip_out"
    explicit_dir.mkdir()
    prep_explicit = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "microarray/identify",
            "params": {
                "input": str(alice_raw),
                "detailed": True,
                "outdir": str(explicit_dir),
            },
            "job_id": id_a,
            "origin": {"surface": "person", "people": ["Alice"]},
            "context": ctx,
        }
    )
    assert prep_explicit["ok"] is True, prep_explicit
    assert prep_explicit["data"]["outdir"] == str(explicit_dir.resolve())
    assert not prep_explicit["data"].get("isolated_outdir")

    # Non-detailed microarray/identify (quick detection) does not isolate outdir.
    prep_quick = plan_helper.handle_request(
        {
            "action": "prepare",
            "op": "microarray/identify",
            "params": {"input": str(alice_raw), "detailed": False},
            "job_id": id_a,
            "origin": {"surface": "tools"},
            "context": ctx,
        }
    )
    assert prep_quick["ok"] is True, prep_quick
    assert prep_quick["data"]["outdir"] == str(out_root.resolve())
    assert not prep_quick["data"].get("isolated_outdir")


def test_2181_prepare_public_download_binds_reference_library_distinct_from_fasta(
    tmp_path: Path,
) -> None:
    """#2181 P1: data/get public downloads bind reference_library, validate ref, and keep VEP/test-genome exceptions."""
    ref_lib = tmp_path / "configured_library"
    ref_lib.mkdir()
    fasta_lib = tmp_path / "fasta_library"
    (fasta_lib / "genomes").mkdir(parents=True)
    fasta = fasta_lib / "genomes" / "hs38.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    vep_cache = tmp_path / "vep_cache"
    vep_cache.mkdir()
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"reference_library = {json.dumps(str(ref_lib))}\n"
        f"reference_fasta = {json.dumps(str(fasta))}\n"
        f"vep_cache_directory = {json.dumps(str(vep_cache))}\n"
        f"mygenomes_library = {json.dumps(str(mygenomes))}\n",
        encoding="utf-8",
    )
    ctx = {
        "allowed": [str(tmp_path)],
        "config_path": str(config_file),
        "network": "full",
    }

    review = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {"kind": "resource", "id": "clinvar"},
            "context": ctx,
        }
    )
    assert review["ok"] is True, review
    folders = list(review["data"]["plan"]["folders"])
    assert folders
    assert all(
        Path(folder).resolve().is_relative_to(ref_lib.resolve()) for folder in folders
    ), folders
    assert not any(
        Path(folder).resolve().is_relative_to(fasta_lib.resolve()) for folder in folders
    )

    launch = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "resource",
                "id": "clinvar",
                "plan": review["data"]["plan"]["plan"],
                "network": "full",
                "allow_large_download": True,
            },
            "context": ctx,
        }
    )
    assert launch["ok"] is True, launch
    assert Path(launch["data"]["submission"]["params"]["ref"]).resolve() == (
        ref_lib.resolve()
    )

    # Explicit file passed as options.ref must be rejected by _set_public_download_library_ref.
    bad_ref = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "resource",
                "id": "clinvar",
                "options": {"ref": str(fasta)},
            },
            "context": ctx,
        }
    )
    assert bad_ref["ok"] is False
    assert bad_ref["error"]["status"] == 400

    # VEP keeps its exception (destinations stay in vep_cache, ref is not forced to reference_library).
    vep_review = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {"kind": "resource", "id": "vep"},
            "context": ctx,
        }
    )
    assert vep_review["ok"] is True, vep_review
    vep_launch = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "resource",
                "id": "vep",
                "plan": vep_review["data"]["plan"]["plan"],
                "network": "full",
                "allow_large_download": True,
            },
            "context": ctx,
        }
    )
    assert vep_launch["ok"] is True, vep_launch
    assert vep_launch["data"]["submission"]["params"].get("ref") is None

    # test-genome keeps its exception (targets mygenomes_library, no ref param).
    tg_review = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {"kind": "resource", "id": "test-genome"},
            "context": ctx,
        }
    )
    assert tg_review["ok"] is True, tg_review
    tg_folders = list(tg_review["data"]["plan"]["folders"])
    assert tg_folders and all(
        Path(folder).resolve().is_relative_to(mygenomes.resolve())
        for folder in tg_folders
    )


@pytest.mark.parametrize(
    "job,code",
    [
        ({"op": "qc/coverage"}, "coverage_source_unverified"),
        ({"op": {}}, "no_coverage_result"),
    ],
)
def test_3161_malformed_coverage_receipt(tmp_path, job, code):
    response = plan_helper.handle_request(
        {"action": "job_coverage", "job": job, "context": {"allowed": [str(tmp_path)]}}
    )
    assert response["error"]["code"] == code


def test_3161_restricted_action_is_not_hashable():
    output = io.StringIO()
    assert (
        plan_helper.run_stream(
            io.StringIO('{"action":[]}'),
            output,
            allowed_actions=frozenset({"library_import"}),
        )
        == 0
    )
    assert json.loads(output.getvalue())["error"]["code"] == "usage"


def test_3161_invalid_scan_context_emits_event():
    output = io.StringIO()
    assert plan_helper.run_scan_stream(io.StringIO('{"context":[]}\n'), output) == 0
    event = json.loads(output.getvalue())
    assert event["event"] == "error"
    assert event["error"]["code"] == "usage"


@pytest.mark.skipif(os.name == "nt", reason="POSIX trailing-space directory")
def test_3161_scan_preserves_trailing_space(tmp_path):
    from wgsextract_cli.server.library_scan_helper import _match_root_for_path

    for name in ("sample", "sample "):
        (tmp_path / name).mkdir()
    assert _match_root_for_path(str(tmp_path / "sample "), (tmp_path,), ()) == (
        tmp_path,
        ("sample ",),
    )
