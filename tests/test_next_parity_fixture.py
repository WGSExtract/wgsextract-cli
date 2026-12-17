"""The offline review workspace can be restored by the shipped job server."""

from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from scripts.next_parity_fixture import build, missing_tools
from wgsextract_cli.core.results import load_schema
from wgsextract_cli.server.job_record import read_record
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import params_from_json


@pytest.mark.skipif(
    bool(missing_tools()), reason="samtools, bcftools and bgzip required"
)
def test_2084_parity_fixture_saved_jobs_follow_server_contracts(tmp_path: Path) -> None:
    build(tmp_path, "wgs-extract")
    directory = tmp_path / "home/wgs-extract/state/server/jobs"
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
