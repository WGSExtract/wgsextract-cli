"""Focused server lifecycle regressions."""

import contextlib
import gzip
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import psutil
import pytest

from tests.consent_worker import read_worker_access, recorded_worker
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.server_data import fake_data as fake_data
from tests.server_data import slow_coverage as slow_coverage
from tests.server_helpers import (
    FAKE_DIR,
    HTTP_TOKEN,
    TOKEN,
    Client,
    _serve,
    interrupt_serve_announcement,
)
from tests.server_helpers import client as client
from tests.server_helpers import work as work

# The loadgroup scheduler recognizes this import for shared fake_30x fixtures.
from tests.smoke_utils import get_cli_command
from tests.test_realign import _old_alignment, _write_realign_reference
from wgsextract_cli.core import users_workspace
from wgsextract_cli.core.last_run import state_directory
from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry
from wgsextract_cli.core.output_location import fallback_output_directory
from wgsextract_cli.core.steps import JOURNAL_SUFFIX
from wgsextract_cli.core.workspace_activity import desktop_data_dir
from wgsextract_cli.server.job_record import Job, save_record
from wgsextract_cli.server.jobs import JobManager, write_private_json

pytestmark = pytest.mark.shared_fake_data


def _job_logs(tmp_path: Path) -> str:
    """The workers' logs, to show why a job got stuck."""
    return "\n".join(
        f"== {log.name}\n{log.read_text(encoding='utf-8', errors='replace')}"
        for log in sorted((tmp_path / "state" / "jobs").glob("*.log"))
    )


def _wait_for(predicate: Any, tmp_path: Path, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out\n{_job_logs(tmp_path)}"
        time.sleep(0.2)


def test_cancel_stops_running_jobs_and_drops_queued_ones(
    tmp_path, client, work, fake_data, slow_coverage
):
    desktop_data_dir().mkdir(parents=True, exist_ok=True)
    bam, ref = fake_data
    params = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
    _, running = client.request("POST", "/ops/info/calculate-coverage", params)
    _, queued = client.request("POST", "/ops/vcf/snp", {**params, "region": "chrM"})
    assert queued["status"] == "queued"

    status, cancelled = client.request("DELETE", f"/jobs/{queued['id']}")
    assert (status, cancelled["status"], cancelled["exit_code"]) == (
        200,
        "cancelled",
        130,
    )

    _wait_for(lambda: any(slow_coverage.iterdir()), tmp_path)
    tool_pid = int(next(slow_coverage.iterdir()).name)
    status, job = client.request("DELETE", f"/jobs/{running['id']}")
    assert status == 202 and job["cancel_requested"]
    _, job = client.request("GET", f"/jobs/{running['id']}?wait=60")
    assert (job["status"], job["exit_code"]) == ("cancelled", 130)
    assert job["result"]["status"] == "cancelled"
    events = client.events(running["id"])
    assert events[-1]["status"] == "cancelled"
    assert not any(
        event.get("fraction_scope") == "job" and event.get("fraction") == 1
        for event in events
    )
    assert not psutil.pid_exists(tool_pid) or (
        psutil.Process(tool_pid).status() == psutil.STATUS_ZOMBIE
    )
    status, body = client.request("DELETE", f"/jobs/{running['id']}")
    assert (status, body["error"]["code"]) == (409, "finished")
    assert not (work / "snps.vcf.gz").exists()


def test_jobs_outlive_the_server_and_can_be_rerun(
    tmp_path, work, fake_data, slow_coverage
):
    bam, ref = fake_data
    params = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
    with _serve(tmp_path, [work, FAKE_DIR]) as client:
        _, done = client.request(
            "POST", "/ops/info?wait=100", {"input": str(bam), "outdir": str(work)}
        )
        assert done["status"] == "succeeded", _job_logs(tmp_path)
        _, running = client.request("POST", "/ops/info/calculate-coverage", params)
        _wait_for(lambda: any(slow_coverage.iterdir()), tmp_path)
    # The server stopped, as on Ctrl-C, with the coverage job still running.

    with _serve(tmp_path, [work, FAKE_DIR]) as client:
        _, listed = client.request("GET", "/jobs")
        statuses = {job["id"]: job["status"] for job in listed["jobs"]}
        assert statuses == {done["id"]: "succeeded", running["id"]: "interrupted"}
        _, log = client.request("GET", f"/jobs/{running['id']}/log")
        assert "Stopped because WGS Extract shut down or restarted" in log
        _, job = client.request("GET", f"/jobs/{done['id']}")
        assert job["result"]["metrics"]["sorted"] is True

        path = f"/jobs/{running['id']}/rerun"
        url = urlsplit(client.url)
        with contextlib.closing(
            http.client.HTTPConnection(url.hostname, url.port, timeout=5)
        ) as connection:
            connection.request(
                "POST",
                "/v1" + path,
                headers={"Authorization": f"Bearer {TOKEN}", "Content-Length": "2"},
            )
            # #1711: rerun has no body; it must refuse without waiting for one.
            with connection.getresponse() as refused:
                assert refused.status == 400
                assert refused.headers["Connection"] == "close"
                assert json.load(refused)["error"]["code"] == "bad_length"
        _, listed = client.request("GET", "/jobs")
        assert len(listed["jobs"]) == 2
        status, refusal = client.request("POST", f"{path}?resume=1")
        assert (status, refusal["error"]["code"]) == (409, "resume_unavailable")
        status, rerun = client.request("POST", f"/jobs/{running['id']}/rerun")
        assert status == 202 and rerun["id"] != running["id"]
        assert rerun["rerun_of"] == running["id"]
        _, rerun = client.request("GET", f"/jobs/{rerun['id']}?wait=1")
        assert rerun["status"] == "running"
        status, refusal = client.request("POST", f"/jobs/{rerun['id']}/rerun")
        assert (status, refusal["error"]["code"]) == (409, "active_job")


def test_2000_offline_rerun_checks_current_guards_and_preserves_original(
    tmp_path, work
):
    with _serve(tmp_path, [work]) as client:
        status, original = client.request(
            "POST",
            "/ops/example-genome/list?wait=15",
            {"target_root": str(work), "network": "full"},
        )
        assert status == 200 and original["status"] == "succeeded"
        path = f"/jobs/{original['id']}"
        status, again = client.request("POST", f"{path}/rerun?offline=1&full=1")
        assert status == 202 and again["rerun_of"] == original["id"]
        assert again["params"]["network"] == "off"
        _, original = client.request("GET", f"{path}?full=1")
        assert original["params"]["network"] == "full"
        _, done = client.request("GET", f"/jobs/{again['id']}?wait=15")
        assert done["status"] == "succeeded"

    other = tmp_path / "other"
    other.mkdir()
    with _serve(tmp_path, [other]) as client:
        _, saved = client.request("GET", f"/jobs/{again['id']}")
        assert saved["rerun_of"] == original["id"]
        status, refusal = client.request("POST", f"{path}/rerun?offline=1")
        assert (status, refusal["error"]["code"]) == (403, "path_not_allowed")
    # Older CLI versions can still read the attempt after a rollback.
    saved_path = tmp_path / "state" / "jobs" / f"{again['id']}.json"
    assert "rerun_of" not in json.loads(saved_path.read_text(encoding="utf-8"))


@needs_tools("samtools")
def test_2053_alternate_output_rechecks_folder_aliases_before_start(
    tmp_path: Path, work: Path, fake_data: tuple[Path, Path]
) -> None:
    bam, _ = fake_data
    original = work / "original"
    original.mkdir()
    existing = original / "keep.txt"
    existing.write_text("original data", encoding="utf-8")
    interrupted = Job(
        id="interrupted-sort",
        op="reads/sort",
        kind="job",
        params={
            "input": str(bam),
            "outdir": str(original),
            "network": "full",
            "allow_large_download": True,
            "threads": 1,
        },
        status="running",
    )
    saved = tmp_path / "state" / "jobs"
    saved.mkdir(parents=True)
    save_record(saved, interrupted.record())
    with _serve(tmp_path, [work, bam.parent]) as http:
        route = f"/jobs/{interrupted.id}/alternate-output"
        headers = {"X-WGSE-Job-ID": str(uuid4())}
        body = {"outdir": f"{original}{os.sep}."}
        for suffix in ("?check=1", ""):
            status, refused = http.request(
                "POST", route + suffix, body, headers=headers
            )
            assert (status, refused["error"]["code"]) == (409, "same_output_folder")

        outside = tmp_path / "outside"
        outside.mkdir()
        status, refused = http.request(
            "POST", route, {"outdir": str(work / ".." / outside.name)}, headers=headers
        )
        assert (status, refused["error"]["code"]) == (403, "path_not_allowed")

        alternate = work / "alternate"
        alternate.mkdir()
        alias = work / "selected"
        try:
            alias.symlink_to(alternate, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        else:
            status, estimate = http.request(
                "POST", route + "?check=1", {"outdir": str(alias)}
            )
            assert status == 200 and estimate["ready"]
            alias.unlink()
            alias.symlink_to(original, target_is_directory=True)
            status, refused = http.request(
                "POST", route, {"outdir": str(alias)}, headers=headers
            )
            assert (status, refused["error"]["code"]) == (409, "same_output_folder")
            alias.unlink()
            alias.symlink_to(outside, target_is_directory=True)
            status, refused = http.request(
                "POST", route + "?check=1", {"outdir": str(alias)}
            )
            assert (status, refused["error"]["code"]) == (403, "path_not_allowed")

        assert [row["id"] for row in http.request("GET", "/jobs")[1]["jobs"]] == [
            interrupted.id
        ]
        body = {"outdir": str(alternate)}
        status, accepted = http.request("POST", route, body, headers=headers)
        assert status == 202 and accepted["id"] == headers["X-WGSE-Job-ID"]
        assert accepted["rerun_of"] == interrupted.id
        status, finished = http.request("GET", f"/jobs/{accepted['id']}?wait=30&full=1")
        assert (status, finished["status"], finished["params"]["network"]) == (
            200,
            "succeeded",
            "off",
        )
        assert not finished["params"]["allow_large_download"]
        assert any(alternate.glob("*.bam"))
        other = work / "another"
        status, refused = http.request(
            "POST", route, {"outdir": str(other)}, headers=headers
        )
        assert (status, refused["error"]["code"]) == (409, "job_id_in_use")
        status, refused = http.request(
            "POST", route, body, headers={"X-WGSE-Job-ID": str(uuid4())}
        )
        assert (status, refused["error"]["code"]) == (409, "output_folder_not_empty")
        assert existing.read_text(encoding="utf-8") == "original data"
        assert not other.exists()
    with _serve(tmp_path, [work, bam.parent]) as http:
        _, listing = http.request("GET", "/jobs?detail=1")
        rows = {row["id"]: row for row in listing["jobs"]}
        assert rows[interrupted.id]["status"] == "interrupted"
        assert rows[accepted["id"]]["rerun_of"] == interrupted.id


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    "fallback", [False, True], ids=["explicit", "workspace-fallback"]
)
def test_2000_resume_reuses_outputs_of_an_interrupted_realign(
    tmp_path, work, monkeypatch, fallback
):
    data = tmp_path / "synthetic"
    data.mkdir()
    genome, ref = _write_realign_reference(data)
    bam, _ = _old_alignment(data, genome, pairs=12)
    params = {
        "input": str(bam),
        "ref": str(ref),
        "outdir": str(work),
        "aligner": "bwa",
        "platform": "illumina",
        "threads": 1,
        "memory": "100M",
        "no_preflight": True,
        "native_aligners": "off",
    }
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    library = workspace / "MyGenomes"
    entry = library / "sample"
    entry.mkdir(parents=True)
    Entry(
        "sample", entry, "Sample", files=[CatalogFile(Path(bam), "alignment", "lab")]
    ).save()
    destination = work
    roots = [work, data]
    if fallback:
        params.pop("outdir")
        destination = fallback_output_directory(Path(bam), workspace / "output")
        roots = [library, Path(ref).parent]
    with _serve(
        tmp_path, roots, mygenomes_root=library, desktop_session=fallback
    ) as client:
        status, first = client.request(
            "POST", "/ops/reads/realign?wait=30&full=1", params
        )
        assert status == 200 and first["status"] == "succeeded", _job_logs(tmp_path)
    alignment = next(destination.glob("*_aligned.bam"))
    journal = Path(str(alignment) + JOURNAL_SUFFIX)
    assert journal.is_file()
    modified = alignment.stat().st_mtime_ns
    interrupted = Job(
        id="interrupted-realign",
        op="reads/realign",
        kind="job",
        params={**first["params"], "restart": True, "force_steps": ["align"]},
        output_fallback=first.get("output_fallback"),
        status="running",
    )
    save_record(tmp_path / "state" / "jobs", interrupted.record())
    with _serve(
        tmp_path, roots, mygenomes_root=library, desktop_session=fallback
    ) as client:
        if fallback:
            _, library_view = client.request("GET", "/library?include_unlisted=1")
            outputs = [
                file
                for file in library_view["unassigned"]
                + [
                    file
                    for person in library_view["people"]
                    for file in person["files"]
                ]
                if file.get("location") == str(alignment)
            ]
            (output,) = outputs
            assert output["job"] == first["id"]
            assert output["source_ids"] and output["sources_complete"]
            _, ordinary = client.request(
                "GET", "/library?include_unlisted=1", token=HTTP_TOKEN
            )
            assert str(alignment) not in json.dumps(ordinary)
        _, listing = client.request("GET", "/jobs?detail=1&status=interrupted")
        (row,) = listing["jobs"]
        assert row["id"] == interrupted.id and row["supports_step_resume"]
        status, resumed = client.request(
            "POST", f"/jobs/{interrupted.id}/rerun?resume=1&offline=1"
        )
        assert status == 202
        events = client.events(resumed["id"])
        assert any(
            event.get("step") == "align" and event.get("step_status") == "skipped"
            for event in events
        )
        _, done = client.request("GET", f"/jobs/{resumed['id']}?wait=30&full=1")
        assert done["status"] == "succeeded", _job_logs(tmp_path)
        assert done["rerun_of"] == interrupted.id
        assert Path(done["params"]["outdir"]) == destination
        assert done.get("output_fallback") == first.get("output_fallback")
        assert alignment.stat().st_mtime_ns == modified


@pytest.mark.usefixtures("slow_coverage")
def test_1711_event_stream_and_wait_share_budget_leave_cancel_and_health(
    tmp_path: Path, work: Path, fake_data: tuple[Path, Path]
) -> None:
    bam, ref = fake_data
    params = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
    with _serve(tmp_path, [work, FAKE_DIR], max_connections=3) as client:
        url = urlsplit(client.url)
        assert url.hostname is not None
        auth = {"Authorization": f"Bearer {TOKEN}"}
        with (
            contextlib.closing(
                http.client.HTTPConnection(url.hostname, url.port, timeout=5)
            ) as connection,
            contextlib.closing(
                http.client.HTTPConnection(url.hostname, url.port, timeout=5)
            ) as control,
        ):
            control.request(
                "POST",
                "/v1/ops/info/calculate-coverage",
                body=json.dumps(params),
                headers={**auth, "Content-Type": "application/json"},
            )
            with control.getresponse() as submitted:
                assert submitted.status == 202
                path = f"/jobs/{json.load(submitted)['id']}"
            connection.request(
                "GET",
                "/v1" + path + "/events",
                headers=auth,
            )
            with connection.getresponse() as stream:
                assert stream.status == 200
                # #1935: don't count on a new socket being admitted before the
                # rejected wait's handler has released its connection slot.
                control.request("GET", "/v1/health")
                with control.getresponse() as health:
                    assert health.status == 200
                    assert not health.will_close
                    health.read()
                status, body = client.request("GET", path + "?wait=1")
                assert (status, body["error"]["code"]) == (503, "busy")
                control.request("DELETE", "/v1" + path, headers=auth)
                with control.getresponse() as cancelled:
                    assert cancelled.status in (200, 202)
                assert b'"status":"cancelled"' in stream.read()


def test_1711_single_connection_server_supports_job_wait(tmp_path, work):
    with _serve(tmp_path, [work], max_connections=1) as client:
        status, job = client.request(
            "POST", "/ops/example-genome/list?wait=30", {"target_root": str(work)}
        )
        assert status == 200 and job.get("status") == "succeeded", job


@pytest.mark.parametrize("reference_removal", [False, True])
def test_serve_command_publishes_its_address_and_cleans_up(
    tmp_path: Path, work: Path, reference_removal: bool
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + ("[server]\nallow_reference_removal = true\n" if reference_removal else ""),
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [
            *get_cli_command(),
            "--config",
            str(config),
            "serve",
            "--allow",
            str(work),
            "--ready-json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    discovery = tmp_path / "home" / "missing"
    try:
        assert proc.stderr is not None
        banner = ""
        while "Stop with Ctrl-C" not in banner:
            line = proc.stderr.readline()
            assert line, f"serve exited: {banner}"
            banner += line
        discovery = Path(banner.split("(also in ")[1].split(",")[0])
        info = json.loads(discovery.read_text(encoding="utf-8"))
        assert info["url"] in banner and info["token"] in banner
        # --ready-json: the program that started the server reads it from stdout.
        assert proc.stdout is not None
        assert json.loads(proc.stdout.readline()) == info
        assert info["client_job_ids"] is True
        assert info.get("reference_removal", False) is reference_removal
        assert info["concurrent_job_events"] is True
        if sys.platform != "win32":
            assert discovery.stat().st_mode & 0o777 == 0o600
        client = Client(info["url"].removesuffix("/v1"))
        status, index = client.request("GET", "", token=info["token"])
        assert status == 200 and str(work.resolve()) in index["allowed_paths"]
        genomes = work / "genomes"
        genomes.mkdir()
        fasta = genomes / "hs38.fa.gz"
        fasta.write_bytes(b"reference")
        status, listed = client.request(
            "POST",
            "/ops/ref/library-list?wait=30",
            {"ref": str(work)},
            token=info["token"],
        )
        assert (status, listed["status"]) == (200, "succeeded"), listed
        expected = next(
            row["removal_token"]
            for row in listed["result"]["details"]["genomes"]
            if row["code"] == "hs38"
        )
        removal = {"ref": str(work), "genome": "hs38"}
        if reference_removal:
            status, refused = client.request(
                "POST",
                "/ops/ref/library-delete",
                removal,
                token=info["token"],
            )
            assert (status, refused["error"]["code"]) == (400, "usage")
            assert fasta.is_file()
        status, result = client.request(
            "POST",
            "/ops/ref/library-delete?wait=30",
            {**removal, "expected": expected},
            token=info["token"],
        )
        if reference_removal:
            assert (status, result["status"]) == (200, "succeeded"), result
            assert not fasta.exists()
        else:
            assert (status, result["error"]["code"]) == (403, "destructive")
            assert fasta.is_file()
        status, result = client.request(
            "POST",
            "/ops/reads/unindex",
            {"input": str(work / "sample.bam")},
            token=info["token"],
        )
        assert (status, result["error"]["code"]) == (403, "destructive")
    finally:
        proc.send_signal(signal.SIGINT if sys.platform != "win32" else signal.SIGTERM)
        proc.wait(30)
    if sys.platform != "win32":
        assert proc.returncode == 0
        assert not discovery.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
def test_1735_standalone_serve_exits_with_an_unresponsive_workspace_marker(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WGSEXTRACT_GUI_APP_DATA", raising=False)
    appdata = desktop_data_dir()
    appdata.mkdir(parents=True, exist_ok=True)
    blocked = tmp_path / "workspace-delete"
    code = """
import sys, threading
from pathlib import Path
from wgsextract_cli.main import main
from wgsextract_cli.server import jobs

blocked = Path(sys.argv.pop(1))
unlink = Path.unlink
def delete(path, *args, **kwargs):
    if path.parent.name == "workspace-activity" and path.name.startswith("use-"):
        blocked.write_text(path.name)
        threading.Event().wait()
    return unlink(path, *args, **kwargs)

Path.unlink = delete
jobs.CANCEL_GRACE_SECONDS = 0.1
jobs.SHUTDOWN_FLUSH_SECONDS = 0.9
main()
"""
    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")
    args = ["--config", str(config), "serve", "--allow", str(work), "--ready-json"]
    with subprocess.Popen(
        [sys.executable, "-c", code, str(blocked), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        try:
            assert proc.stdout is not None
            info = json.loads(proc.stdout.readline())
            reply = Client(info["url"].removesuffix("/v1")).request(
                "GET", "/health", token=None
            )
            assert reply[0] == 200
            markers = appdata / "workspace-activity"
            (marker,) = markers.glob(f"use-{proc.pid}-*")
            proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0
            assert "Workspace lease cleanup timed out" in stderr
            assert blocked.read_text(encoding="utf-8") == marker.name
            assert marker.is_file()
        finally:
            if proc.poll() is None:
                proc.kill()

    subprocess.run([*get_cli_command(), "--version"], check=True, capture_output=True)
    assert not marker.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
def test_1735_serve_exits_with_an_unresponsive_terminal_write(
    tmp_path: Path, work: Path
) -> None:
    blocked = tmp_path / "terminal-write"
    code = """
import json, os, sys, threading
from pathlib import Path
from wgsextract_cli.main import main
from wgsextract_cli.server import jobs

blocked = Path(sys.argv.pop(1))
replace = os.replace
def publish(source, dest, *args, **kwargs):
    dest = Path(dest)
    if dest.parent.name == "jobs" and dest.suffix == ".json":
        if json.loads(Path(source).read_text())["status"] == "succeeded":
            blocked.touch()
            threading.Event().wait()
    return replace(source, dest, *args, **kwargs)

os.replace = publish
jobs.CANCEL_GRACE_SECONDS = 0.1
jobs.SHUTDOWN_FLUSH_SECONDS = 0.1
main()
"""
    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")
    args = ["--config", str(config), "serve", "--allow", str(work), "--ready-json"]
    with subprocess.Popen(
        [sys.executable, "-c", code, str(blocked), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        try:
            assert proc.stdout is not None
            info = json.loads(proc.stdout.readline())
            client = Client(info["url"].removesuffix("/v1"))
            status, job = client.request(
                "POST",
                "/ops/example-genome/list?wait=10",
                {"target_root": str(work)},
                token=info["token"],
            )
            assert (status, job["status"]) == (200, "succeeded")
            _wait_for(blocked.exists, tmp_path, timeout=10)
            proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0
            assert "shutdown timed out" in stderr
        finally:
            if proc.poll() is None:
                proc.kill()

    restarted = JobManager(tmp_path / "state" / "server" / "jobs", config_path=None)
    try:
        recovered = restarted.get(job["id"])
        assert recovered is not None and recovered.status == "interrupted"
    finally:
        restarted.shutdown()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize(
    ("stop_signal", "remote"),
    [(signal.SIGINT, False), (signal.SIGTERM, True)],
    ids=["loopback-sigint", "wildcard-sigterm"],
)
def test_1254_signal_during_http_request_dispatch_exits_cleanly(
    tmp_path: Path, work: Path, stop_signal: int, remote: bool
) -> None:
    # Let the actual HTTP request finish before returning from the OS thread
    # startup boundary, then deliver the stop signal before the accept loop resumes.
    code = f"""
import os, socket, sys, threading
from wgsextract_cli.main import main

request_port = int(sys.argv.pop(1))
peer_port = None
accept = socket.socket.accept
def accept_peer(listener):
    global peer_port
    connection, address = accept(listener)
    if threading.current_thread() is threading.main_thread():
        peer_port = address[1]
    return connection, address

start = threading.Thread.start
def interrupt_start(thread):
    start(thread)
    if threading.current_thread() is threading.main_thread() and peer_port == request_port:
        thread.join(timeout=10)
        assert not thread.is_alive()
        os.kill(os.getpid(), {stop_signal})

socket.socket.accept = accept_peer
threading.Thread.start = interrupt_start
main()
"""
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + '[server]\nallowed_hosts=["genomes.example"]\n',
        encoding="utf-8",
    )
    args = ["--config", str(config), "serve", "--allow", str(work), "--ready-json"]
    if remote:
        args += ["--listen", "0.0.0.0", "--public-url", "https://genomes.example"]
    # Reserve the authenticated client's source port so the hook can ignore
    # unrelated connections, even if a probe beats the test to the listener.
    with socket.socket() as peer:
        peer.bind(("127.0.0.1", 0))
        with subprocess.Popen(
            [sys.executable, "-c", code, str(peer.getsockname()[1]), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        ) as proc:
            try:
                assert proc.stdout is not None
                info = json.loads(proc.stdout.readline())
                bind = urlsplit(info.get("bind_url", info["url"]))
                assert bind.port is not None
                url = f"http://127.0.0.1:{bind.port}"
                headers = {"Host": "genomes.example"} if remote else {}
                status, _ = Client(url).request("GET", "", token=None, headers=headers)
                assert status == 401

                peer.settimeout(10)
                peer.connect(("127.0.0.1", bind.port))
                with contextlib.closing(
                    http.client.HTTPConnection("127.0.0.1", bind.port)
                ) as conn:
                    conn.sock = peer
                    conn.request(
                        "GET",
                        "/v1",
                        headers={
                            **headers,
                            "Authorization": f"Bearer {info['token']}",
                            "Connection": "close",
                        },
                    )
                    with conn.getresponse() as response:
                        assert response.status == 200
                        assert (
                            str(work.resolve()) in json.load(response)["allowed_paths"]
                        )
                assert proc.wait(timeout=10) == 0
                assert not (tmp_path / "state" / "server" / "server.json").exists()
            finally:
                if proc.poll() is None:
                    proc.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_799_interrupting_http_discovery_announcement_exits_cleanly(
    work: Path, stop_signal: int
) -> None:
    proc = interrupt_serve_announcement(work, stop_signal)
    assert json.loads(proc.stdout)["url"].startswith("http://127.0.0.1:")
    assert proc.returncode == 0
    assert not (state_directory() / "server" / "server.json").exists()


@pytest.mark.parametrize("existing", [False, True])
def test_799_interrupted_private_json_never_publishes_partial_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    path = tmp_path / "server.json"
    previous = {"pid": 123, "token": "previous"}
    if existing:
        write_private_json(path, previous)
    visible: list[str | None] = []
    modes: list[int] = []
    fdopen = os.fdopen

    @contextlib.contextmanager
    def interrupted_fdopen(fd: int, *args: Any, **kwargs: Any) -> Iterator[Any]:
        with fdopen(fd, *args, **kwargs) as stream:

            class InterruptedWriter:
                def write(self, text: str) -> int:
                    stream.write(text)
                    stream.flush()
                    visible.append(
                        path.read_text(encoding="utf-8") if path.exists() else None
                    )
                    modes.append(os.fstat(stream.fileno()).st_mode & 0o777)
                    raise KeyboardInterrupt

            yield InterruptedWriter()

    # OS file-stream boundary: interrupt after the first real JSON write.
    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    with pytest.raises(KeyboardInterrupt):
        write_private_json(path, {"pid": 456, "token": "replacement"})
    assert len(visible) == 1
    if existing:
        assert json.loads(visible[0] or "") == previous
        assert json.loads(path.read_text(encoding="utf-8")) == previous
    else:
        assert visible == [None]
        assert not path.exists()
    if sys.platform != "win32":
        assert modes == [0o600]
    assert set(tmp_path.iterdir()) == ({path} if existing else set())


def test_serve_exits_with_its_parent_and_frees_the_state_folder(work):
    # #523 review: a server orphaned by a hard-killed GUI kept the jobs folder's
    # lock, so every later server refused to start.
    def serve() -> subprocess.Popen[str]:
        return subprocess.Popen(
            [*get_cli_command(), "--parent-pid", str(parent.pid), "serve"]
            + ["--allow", str(work), "--ready-json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )

    def ready_line(proc: subprocess.Popen[str]) -> dict[str, Any]:
        assert proc.stdout is not None
        return json.loads(proc.stdout.readline())

    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    first = serve()
    try:
        assert "url" in ready_line(first)
        second = serve()
        refused = ready_line(second)
        assert "Another wgsextract server" in refused["error"]["message"]
        assert second.wait(60) != 0

        parent.kill()
        parent.wait(10)
        first.wait(30)
        parent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)"]
        )
        third = serve()
        try:
            assert "url" in ready_line(third)
        finally:
            third.kill()
            third.wait(30)
    finally:
        for proc in (first, parent):
            proc.kill()
            proc.wait(30)


def test_2195_destructive_job_reruns_require_fresh_confirmation(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    bam = work / "sample.bam"
    bam.write_bytes(gzip.compress(b"BAM\x01" + b"\x00" * 32))
    bai = Path(f"{bam}.bai")
    bai.write_bytes(b"BAI\x01")
    vcf = work / "sample.vcf.gz"
    vcf.write_bytes(gzip.compress(b"##fileformat=VCFv4.2\n"))
    tbi = Path(f"{vcf}.tbi")
    tbi.write_bytes(b"TBI\x01")
    sample_ws = work / "sample-ws"
    sample_ws.mkdir()

    saved = tmp_path / "state" / "jobs"
    saved.mkdir(parents=True)
    for job in (
        Job(
            id="ref-delete-done",
            op="ref/gene-map",
            kind="job",
            status="succeeded",
            params={"ref": str(work), "delete": True},
        ),
        Job(
            id="ref-download-failed",
            op="ref/gene-map",
            kind="job",
            status="failed",
            started="2026-12-06T00:00:00Z",
            params={"ref": str(work)},
        ),
        Job(
            id="mygenomes-delete-outputs",
            op="mygenomes/remove",
            kind="job",
            status="succeeded",
            params={"entry": "alice", "delete_outputs": True},
        ),
    ):
        save_record(saved, job.record())

    with _serve(tmp_path, [work], allow_destructive=True) as client:
        status, unindex = client.request(
            "POST", "/ops/reads/unindex?wait=20", {"input": str(bam)}
        )
        assert status == 200 and unindex["status"] == "succeeded", unindex
        assert unindex["destructive"] is True
        assert not bai.exists()
        # Recreate the index and prove a rerun cannot silently delete it.
        bai.write_bytes(b"BAI\x01")
        for method in ("GET", "POST"):
            code, refusal = client.request(method, f"/jobs/{unindex['id']}/rerun")
            assert (code, refusal["error"]["code"]) == (409, "confirmation_required")
        assert bai.is_file()

        status, unset = client.request(
            "POST",
            "/ops/sample/unset?wait=20",
            {"workspace": str(sample_ws), "sex": True},
        )
        assert status == 200 and unset["status"] == "succeeded", unset
        assert unset["destructive"] is True
        code, refusal = client.request("POST", f"/jobs/{unset['id']}/rerun")
        assert (code, refusal["error"]["code"]) == (409, "confirmation_required")

        status, vcf_unindex = client.request(
            "POST", "/ops/vcf/unindex?wait=20", {"vcf_input": str(vcf)}
        )
        assert status == 200 and vcf_unindex["status"] == "succeeded", vcf_unindex
        assert vcf_unindex["destructive"] is True
        assert not tbi.exists()
        tbi.write_bytes(b"TBI\x01")
        code, refusal = client.request("POST", f"/jobs/{vcf_unindex['id']}/rerun")
        assert (code, refusal["error"]["code"]) == (409, "confirmation_required")
        assert tbi.is_file()

        for saved_id in ("ref-delete-done", "mygenomes-delete-outputs"):
            code, refusal = client.request("POST", f"/jobs/{saved_id}/rerun")
            assert (code, refusal["error"]["code"]) == (409, "confirmation_required")

        # A failed non-delete ref/gene-map download stays resumable.
        code, plan = client.request("GET", "/jobs/ref-download-failed/rerun")
        assert code == 200 and plan["kind"] == "public-download"

        _, listed = client.request("GET", "/jobs?detail=1")
        by_id = {row["id"]: row for row in listed["jobs"]}
        assert by_id[unindex["id"]].get("destructive") is True
        assert by_id[unset["id"]].get("destructive") is True
        assert by_id["ref-delete-done"].get("destructive") is True
        assert by_id["mygenomes-delete-outputs"].get("destructive") is True
        assert "destructive" not in by_id["ref-download-failed"]


@needs_tools("samtools")
def test_2195_estimate_removal_targets_follow_detected_content(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    ref = write_fasta(work / "ref.fa", {"chr1": "A" * 200})
    real_bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:200",
                "read\t0\tchr1\t11\t60\t5M\t*\t0\t0\tAAAAA\tIIIII",
            ],
            work / "source.bam",
        )
    )
    cram_as_bam = work / "sample.bam"
    subprocess.run(
        [
            "samtools",
            "view",
            "-C",
            "-T",
            str(ref),
            "-o",
            str(cram_as_bam),
            str(real_bam),
        ],
        check=True,
    )
    cram_as_aln = work / "renamed.aln"
    cram_as_aln.write_bytes(cram_as_bam.read_bytes())
    short_crai = work / "renamed.crai"
    short_crai.write_bytes(b"crai")
    unrelated_bai = work / "renamed.bai"
    unrelated_bai.write_bytes(b"bai")

    bam_as_cram = work / "other.cram"
    bam_as_cram.write_bytes(real_bam.read_bytes())

    vcf = work / "variants.vcf.gz"
    vcf.write_bytes(
        gzip.compress(
            b"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        )
    )

    tbi = Path(f"{vcf}.tbi")
    tbi.write_bytes(b"tbi")
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, deletion_roots=[work])
    with _serve(
        tmp_path, [work], network="off", allow_destructive=True, worker_command=worker
    ) as client:

        def remove(
            op: str, params: dict[str, str], targets: list[str], index: Path
        ) -> None:
            status, done = client.request("POST", f"/ops/{op}?wait=20", params)
            assert status == 200 and done["status"] == "succeeded", done
            access = read_worker_access(trace)
            access.assert_disclosed(deletions=[work / name for name in targets])
            assert access.deleted_paths == {index.resolve()}
            assert not index.exists()
            trace.unlink()

        status, est = client.request(
            "POST",
            "/estimate",
            {"op": "reads/unindex", "params": {"input": str(cram_as_bam)}},
        )
        assert status == 200 and est["ready"] is True
        assert est["removal_targets"] == [
            "sample.bam.crai",
            "sample.crai",
            "sample.bam.bai",
            "sample.bam.csi",
        ]

        status, aln_est = client.request(
            "POST",
            "/estimate",
            {"op": "reads/unindex", "params": {"input": str(cram_as_aln)}},
        )
        assert status == 200 and aln_est["ready"] is True
        assert aln_est["removal_targets"] == [
            "renamed.aln.crai",
            "renamed.crai",
            "renamed.aln.bai",
            "renamed.aln.csi",
        ]
        remove(
            "reads/unindex",
            {"input": str(cram_as_aln)},
            aln_est["removal_targets"],
            short_crai,
        )
        assert unrelated_bai.is_file()

        status, bam_est = client.request(
            "POST",
            "/estimate",
            {"op": "reads/unindex", "params": {"input": str(bam_as_cram)}},
        )
        assert status == 200 and bam_est["ready"] is True
        assert bam_est["removal_targets"] == [
            "other.cram.csi",
            "other.csi",
            "other.cram.bai",
            "other.bai",
            "other.cram.crai",
        ]

        status, vcf_est = client.request(
            "POST",
            "/estimate",
            {"op": "vcf/unindex", "params": {"vcf_input": str(vcf)}},
        )
        assert status == 200 and vcf_est["ready"] is True
        assert vcf_est["removal_targets"] == [
            "variants.vcf.gz.tbi",
            "variants.vcf.gz.csi",
            "variants.vcf.tbi",
            "variants.vcf.csi",
        ]
        remove("vcf/unindex", {"vcf_input": str(vcf)}, vcf_est["removal_targets"], tbi)
