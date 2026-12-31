"""The offline review workspace can be restored by the shipped job server."""

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from scripts.next_parity_fixture import build, missing_tools
from tests.home_isolation import isolated_home_env
from tests.server_helpers import TOKEN, Client, ensure_wgsextractd_binary
from wgsextract_cli.commands.serve import _terminate_process
from wgsextract_cli.core.results import load_schema
from wgsextract_cli.server.job_record import read_record
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import params_from_json


@pytest.mark.skipif(
    bool(missing_tools()), reason="samtools, bcftools and bgzip required"
)
def test_2084_parity_fixture_saved_jobs_follow_server_contracts(tmp_path: Path) -> None:
    build(tmp_path, "wgs-extract")
    directory = tmp_path / "home/wgs-extract/server/jobs"
    records = sorted(directory.glob("*.json"))
    assert records
    validator = Draft202012Validator(
        load_schema(), format_checker=Draft202012Validator.FORMAT_CHECKER
    )
    for path in records:
        job = read_record(path)
        assert job is not None, path.name
        params_from_json(find(job.op), job.params)
        if job.status == "succeeded":
            assert job.result is not None, job.id
        if job.result is not None:
            validator.validate(job.result)

    realign = read_record(directory / "parity-realign.json")
    assert realign is not None
    assert realign.detail()["supports_step_resume"]
    (kit,) = tmp_path.rglob("*_CombinedKit.txt")
    assert "rs1\t1\t101\tAG" in kit.read_text(encoding="utf-8")


@pytest.mark.skipif(
    bool(missing_tools()), reason="samtools, bcftools and bgzip required"
)
def test_next_parity_fixture_daemon_workspace_defaults_restore_jobs_and_people(
    tmp_path: Path,
) -> None:
    binary = ensure_wgsextractd_binary()
    build(tmp_path, "wgs-extract-dev")
    home = tmp_path / "home"
    workspace = home / "wgs-extract-dev"
    port_file = tmp_path / "backend.port"
    # Exercise desktop storage defaults, not explicit jobs/registry overrides.
    command = [
        str(binary),
        "--cli-only",
        "--watch-parent-stdin",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--workspace-dir",
        str(workspace),
        "--config-file",
        str(workspace / "config.toml"),
        "--app-support-dir",
        str(tmp_path / "app-support"),
        "--native-jobs",
        "--native-library",
        "--network",
        "off",
        "--prewarm-python=false",
        "--python",
        sys.executable,
    ]
    with (tmp_path / "daemon.log").open("w+b") as log:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log,
            env={
                **os.environ,
                **isolated_home_env(home),
                "GFC_API_TOKEN": TOKEN,
                "GFC_PORT_FILE": str(port_file),
            },
        )
        try:
            deadline = time.monotonic() + 15
            port = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    log.seek(0)
                    pytest.fail(log.read().decode("utf-8", "replace"))
                with contextlib.suppress(OSError, ValueError):
                    port = int(port_file.read_text(encoding="utf-8").strip())
                    if 0 < port <= 65535:
                        break
                time.sleep(0.015)
            else:
                pytest.fail("Timed out waiting for parity fixture daemon")
            client = Client(f"http://127.0.0.1:{port}")
            status, history = client.request("GET", "/jobs")
            assert status == 200, history
            assert {job["id"]: job["status"] for job in history["jobs"]} == {
                "parity-export": "succeeded",
                "parity-failed": "failed",
                "parity-realign": "interrupted",
                "parity-son-y": "succeeded",
                "parity-son-mt": "succeeded",
                "parity-son-ancestry": "succeeded",
                "parity-alex-ancestry": "succeeded",
            }
            status, inventory = client.request("GET", "/library")
            assert status == 200, inventory
            people = {person["name"]: person for person in inventory["people"]}
            reginald = people["Reginald"]
            assert reginald["relationship"] == "son"
            assert "reginald-mcdonald.GRCh38.30x.cram" in {
                file["name"] for file in reginald["files"]
            }
            assert people["Gordon"]["relationship"] == "father"
            assert people["Helen"]["relationship"] == "mother"
        finally:
            _terminate_process(process)
