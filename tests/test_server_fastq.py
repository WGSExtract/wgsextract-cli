"""Server scheduling for the offline FASTQ archive commands."""

import contextlib
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.fake_tool_launchers import python_tool
from tests.home_isolation import state_directory_setting
from tests.server_data import SLOW_SAMTOOLS
from tests.server_helpers import FAKE_DIR, _serve
from tests.smoke_utils import ensure_fake_data
from wgsextract_cli.api.reads import ReadsArchiveParams, archive
from wgsextract_cli.core import config

pytestmark = pytest.mark.shared_fake_data


@pytest.fixture(scope="module")
def _busy_fastq_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Any, Path, Path, str]]:
    """Module-scoped native ``wgsextractd`` with one hanging coverage job holding ``busy_work``."""
    if sys.platform == "win32":
        pytest.skip(
            "Windows starts a bare 'samtools' with CreateProcess, which finds "
            "only .exe files, so a scripted fake can't replace it"
        )
    real_samtools = shutil.which("samtools")
    if not real_samtools or not shutil.which("bcftools"):
        pytest.skip("samtools/bcftools not found in PATH")

    ensure_fake_data(str(FAKE_DIR))
    bam, ref = FAKE_DIR / "fake.bam", FAKE_DIR / "fake_ref.fa"

    shared_root = tmp_path_factory.mktemp("server_fastq_daemon")
    daemon_state = shared_root / "state"
    daemon_state.mkdir()
    busy_work = shared_root / "work"
    busy_work.mkdir()
    cases_root = shared_root / "cases"
    cases_root.mkdir()
    pids = shared_root / "pids"
    pids.mkdir()
    bindir = python_tool(
        shared_root / "bin",
        "samtools",
        SLOW_SAMTOOLS.format(pids=str(pids), real=real_samtools),
    ).parent
    shared_config = shared_root / "config.toml"
    shared_config.write_text(state_directory_setting(shared_root), encoding="utf-8")

    with contextlib.ExitStack() as stack:
        prev_path = os.environ.get("PATH")
        os.environ["PATH"] = (
            f"{bindir}{os.pathsep}{prev_path}" if prev_path else str(bindir)
        )
        try:
            with config.scoped_config(shared_config):
                client = stack.enter_context(
                    _serve(
                        daemon_state,
                        [busy_work, cases_root, FAKE_DIR],
                        max_jobs=2,
                    )
                )
        finally:
            if prev_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = prev_path
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(busy_work)}
        status, first = client.request("POST", "/ops/qc/coverage", busy)
        assert status == 202 and first["status"] == "running", first
        first_id = str(first["id"])
        yield client, cases_root, busy_work, first_id


@pytest.mark.parametrize("destination", ["archive", "restore-r1", "restore-r2"])
def test_1447_fastq_job_waits_for_each_busy_destination(
    _busy_fastq_daemon: tuple[Any, Path, Path, str],
    destination: str,
) -> None:
    client, cases_root, busy_work, first_id = _busy_fastq_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    with contextlib.ExitStack() as stack:
        case_dir.mkdir()

        def _cleanup_dir() -> None:
            try:
                shutil.rmtree(case_dir)
            except FileNotFoundError:
                pass

        stack.callback(_cleanup_dir)
        other = case_dir / "other"
        other.mkdir()
        source = other / "reads.fq"
        source.write_bytes(b"@read\nA\n+\n!\n")
        if destination == "archive":
            op = "archive"
            request = {"r1": str(source), "output": str(busy_work / "reads.wgfq")}
        else:
            archived = other / "reads.wgfq"
            mate = other / "mate.fq"
            mate.write_bytes(b"@read\nT\n+\n!\n")
            archive(ReadsArchiveParams(r1=source, r2=mate, output=archived))
            op = "restore"
            request = {
                "input": str(archived),
                "output": str(
                    (busy_work if destination == "restore-r1" else other) / "r1.fq"
                ),
                "output_r2": str(
                    (busy_work if destination == "restore-r2" else other) / "r2.fq"
                ),
            }
        _, first = client.request("GET", f"/jobs/{first_id}")
        status, second = client.request("POST", f"/ops/reads/{op}", request)
        if status == 202 and isinstance(second, dict) and second.get("id"):
            second_id = str(second["id"])

            def _cancel_second() -> None:
                client.request("POST", f"/jobs/{second_id}/cancel", {})
                client.events(second_id)

            stack.callback(_cancel_second)
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")
