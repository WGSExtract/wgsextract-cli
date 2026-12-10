"""Offline estimate and download review never open cloud placeholders."""

import gzip
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_library_online_only_macos import _SF_DATALESS, _patch_macos_stat_flags
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _forbid_reads,
    _patch_cloud_stats,
)
from wgsextract_cli.commands.ref import library_commands
from wgsextract_cli.core import ancestry_reference, gtex_data, pgs_reference
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.microarray import raw_liftover_chains, targets, templates
from wgsextract_cli.core.microarray.resource_identity import resource_identity
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_RECALL_ON_OPEN
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.server.job_record import Job, save_record


def _online_only(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> list[str]:
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_OPEN,
                _CLOUD_REPARSE_TAG,
            )
            for path in paths
        },
    )
    return _forbid_reads(monkeypatch, set(paths))


def _library(path: Path) -> None:
    get_config_path().write_text(
        f"reference_library = {json.dumps(str(path))}\n", encoding="utf-8"
    )
    reload_settings()


def _vcf(path: Path) -> Path:
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    return path


def test_online_only_catalog_size_is_unknown_in_estimate_and_download_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _library(tmp_path)
    source = "https://example.invalid/genome.fa.gz"
    monkeypatch.setattr(
        library_commands,
        "get_available_genomes",
        lambda: [{"code": "test-ref", "url": source, "final": "genome.fa.gz"}],
    )
    cache = tmp_path / CACHE_FILE
    cache.write_text(
        json.dumps({source: {"bytes": 12345, "fetched_at": 1}}), encoding="utf-8"
    )
    selection = {"kind": "reference", "id": "test-ref"}
    estimate = {
        "op": "ref/library",
        "params": {"install": "test-ref", "ref": str(tmp_path)},
    }
    with _serve(tmp_path, [tmp_path], network="off") as client:
        assert (
            client.request("POST", "/downloads", selection)[1]["download_bytes"]
            == 12345
        )
        assert (
            client.request("POST", "/estimate", estimate)[1]["download_bytes"] == 12345
        )

        attempts = _online_only(monkeypatch, cache)
        status, review = client.request("POST", "/downloads", selection)
        assert status == 200 and review["download_bytes"] is None
        assert review["files"] == ["genome.fa.gz"]
        status, result = client.request("POST", "/estimate", estimate)
        assert status == 200 and result["download_bytes"] is None
        assert "download_bytes" in result["unknown"]
        assert attempts == []


def test_online_only_liftover_chain_is_missing_in_preflight_and_target_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _library(tmp_path)
    chain = tmp_path / targets.HG38_TO_HG19_CHAIN.name
    chain.write_bytes(b"not a pinned chain")
    vcf = _vcf(tmp_path / "calls.vcf")
    attempts = _online_only(monkeypatch, chain)
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, result = client.request(
            "POST", "/estimate", {"op": "microarray", "params": {"input": str(vcf)}}
        )
        assert status == 200
        missing = next(
            d for d in result["diagnostics"] if d["code"] == "analysis_data_missing"
        )
        assert chain.name in missing["message"]
    listing = raw_liftover_chains.all_target_statuses("hg38", [str(tmp_path)])
    hg19 = next(target for target in listing if target.target == "hg19")
    assert hg19.state == "download" and hg19.missing == (targets.HG38_TO_HG19_CHAIN,)
    assert attempts == []


def test_online_only_pgs_scoring_file_warns_in_estimate_and_review_overdiscloses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _library(tmp_path)
    vcf = _vcf(tmp_path / "calls.vcf")
    score = tmp_path / "score.tsv.gz"
    score.write_bytes(
        gzip.compress(
            b"chr_name\tchr_position\teffect_allele\teffect_weight\n1\t2\tG\t0.1\n"
        )
    )
    params = {
        "input": str(vcf),
        "scoring_file": str(score),
        "build": "GRCh38",
        "outdir": str(tmp_path),
    }
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    job = Job(
        id="interrupted-pgs",
        op="health/pgs",
        kind="job",
        status="interrupted",
        params=params,
    )
    save_record(records, job.record())
    attempts = _online_only(monkeypatch, score)
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, result = client.request(
            "POST", "/estimate", {"op": "health/pgs", "params": params}
        )
        assert status == 200 and result["ready"]
        assert any(
            row["code"] == "input_online_only"
            and row["field"] == "scoring_file"
            and row["severity"] == "warning"
            for row in result["diagnostics"]
        )
        calibration = next(
            row
            for row in result["diagnostics"]
            if row["code"] == "analysis_data_missing"
        )
        assert calibration["severity"] == "warning"
        assert "PGS calibration reference" in calibration["message"]
        assert "HGDP+1KG ancestry reference" in calibration["message"]
        status, review = client.request("GET", f"/jobs/{job.id}/rerun?download=1")
        assert status == 200 and review["kind"] == "public-download"
        assert set(review["files"]) == {
            pgs_reference.path(str(tmp_path)).name,
            ancestry_reference.path(str(tmp_path)).name,
        }
    assert attempts == []


@pytest.mark.parametrize("placeholder", ["delta", "base_delta", "base_body"])
@pytest.mark.parametrize(
    "platform",
    [
        "win32",
        pytest.param(
            "darwin",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Simulates macOS on POSIX"
            ),
        ),
    ],
)
def test_online_only_template_and_delta_bases_are_not_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, placeholder: str, platform: str
) -> None:
    body = tmp_path / "raw_file_templates" / "body"
    body.mkdir(parents=True)
    delta = body / "23andMe_V2.txt.delta.gz"
    delta.write_bytes(gzip.compress(b"#base\t23andMe_V3\n=1\n"))
    base_delta = body / "23andMe_V3.txt.delta.gz"
    base_delta.write_bytes(gzip.compress(b"#base\t23andMe_V4\n=1\n"))
    base_body = body / "23andMe_V4.txt"
    base_body.write_text("rs1\t1\t1000\n", encoding="utf-8")
    assert templates.delta_bases(delta) == [base_delta, base_body]
    assert delta in templates.template_resource_paths(tmp_path, "23andMe_V2")

    files = {"delta": delta, "base_delta": base_delta, "base_body": base_body}
    cloud = files[placeholder]
    if platform == "darwin":
        _patch_macos_stat_flags(monkeypatch, {cloud: _SF_DATALESS})
        attempts = _forbid_reads(monkeypatch, {cloud})
    else:
        attempts = _online_only(monkeypatch, cloud)
    with local_reads_only():
        assert templates.template_resource_paths(tmp_path, "23andMe_V2") == []
        assert resource_identity(cloud) is None
        expected_bases = {
            "delta": [],
            "base_delta": [base_delta],
            "base_body": [base_delta, base_body],
        }
        assert templates.delta_bases(delta) == expected_bases[placeholder]
    assert attempts == []


@pytest.mark.parametrize("placeholder", ["target", "index", "sidecar"])
def test_online_only_target_or_sidecar_is_not_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, placeholder: str
) -> None:
    target = tmp_path / "target.tab.gz"
    target.write_bytes(
        gzip.compress(
            f"##wgsextract_microarray_target_version={targets.TARGET_VERSION}\n".encode()
        )
    )
    index = Path(f"{target}.tbi")
    index.touch()
    sidecar = Path(f"{target}.inputs.json")
    sidecar.write_text("{}", encoding="utf-8")
    with local_reads_only():
        assert targets._is_current(str(target), {})
    attempts = _online_only(
        monkeypatch, {"target": target, "index": index, "sidecar": sidecar}[placeholder]
    )
    with local_reads_only():
        assert not targets._is_current(str(target), {})
    assert attempts == []


def test_online_only_gtex_readiness_does_not_open_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = gtex_data.path(str(tmp_path))
    table.parent.mkdir()
    table.touch()
    receipt = gtex_data.receipt_path(table)
    receipt.write_text(
        json.dumps({**gtex_data._source(None), "database_sha256": "0" * 64}),
        encoding="utf-8",
    )
    real_connect = sqlite3.connect

    def connect(database: str | Path, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        assert table.name not in str(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    attempts = _online_only(monkeypatch, table)
    with _serve(tmp_path, [tmp_path]) as client:
        status, result = client.request(
            "POST",
            "/estimate",
            {"op": "ref/gtex", "params": {"ref": str(tmp_path), "download": True}},
        )
        assert status == 200 and "download_bytes" in result["unknown"]
    assert attempts == []
