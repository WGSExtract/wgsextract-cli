"""Regression tests for online-only health/panel/audit submission and the library folder scan (#2253, #2309)."""

from __future__ import annotations

import gzip
import json
import os
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _forbid_reads,
    _patch_cloud_stats,
    _write_minimal_bam,
)
from wgsextract_cli.core import windows_no_reparse
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.mygenomes import walk as mygenomes_walk
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
from wgsextract_cli.core.pinned_folder import PinnedFolder
from wgsextract_cli.server import online_only_inputs
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.operations import (
    PathGuard,
    RequestError,
    find,
    params_from_json,
)
from wgsextract_cli.server.preflight import estimate

_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "wgsextract_cli"
    / "assets"
    / "schemas"
    / "wgsextract.server.responses.1.schema.json"
)


def _write_vcf(path: Path, *, sample: str = "SAMPLE1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    return path


def _write_vcf_gz(path: Path, *, sample: str = "SAMPLE1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
    )
    with gzip.open(path, "wb") as stream:
        stream.write(text.encode("utf-8"))
    return path


def _write_panel_with_calibration(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'name = "demo"\n'
        'genes = ["BRCA1"]\n'
        "[calibration]\n"
        'match_on = ["callable_cds_bp", "gnomad_expected_syn"]\n',
        encoding="utf-8",
    )
    return path


def _validate_scan_response(payload: dict[str, Any]) -> None:
    schema_doc = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(
        {
            "$schema": schema_doc["$schema"],
            "$defs": schema_doc["$defs"],
            "$ref": "#/$defs/LibraryQuickScan"
            if "scan_id" in payload
            else "#/$defs/LibraryScanResult",
        }
    )
    validator.validate(payload)


def test_2253_panel_audit_submission_and_estimate_check_online_only_before_implied_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: health/panel/audit with calibration on must never open an online-only panel."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside_ref = tmp_path / "outside_ref"
    monkeypatch.setitem(settings, "reference_library", str(outside_ref))

    vcf = _write_vcf(allowed / "sample.vcf")
    panel = _write_panel_with_calibration(allowed / "research.toml")
    outdir = allowed / "out"

    panel_resolved = panel.resolve()
    monkeypatch.setattr(
        online_only_inputs,
        "is_cloud_offline_path",
        lambda candidate: Path(candidate).resolve() == panel_resolved,
    )
    attempts = _forbid_reads(monkeypatch, {panel})

    guard = PathGuard([allowed])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    payload = {
        "vcf_input": str(vcf),
        "panel": str(panel),
        "research_panel": True,
        "outdir": str(outdir),
    }
    try:
        result = estimate(
            {"op": "health/panel/audit", "params": payload}, guard, manager
        )
        assert any(
            d["code"] == "input_online_only"
            and d["field"] == "panel"
            and d["severity"] == "warning"
            and d.get("path") == str(panel)
            for d in result["diagnostics"]
        )

        with pytest.raises(RequestError) as exc_info:
            manager.submit(find("health/panel/audit"), payload, guard=guard)
        assert exc_info.value.status == 409
        assert exc_info.value.code == "file_online_only"
        assert panel.name in str(exc_info.value)
    finally:
        manager.shutdown()

    assert attempts == []


def test_2253_panel_audit_approved_submission_and_guard_do_not_read_online_only_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: approved submission and PathGuard checks still avoid reading an online-only panel."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setitem(settings, "reference_library", str(outside))

    vcf = _write_vcf(allowed / "sample.vcf")
    panel = _write_panel_with_calibration(allowed / "research.toml")
    outside_panel = _write_panel_with_calibration(outside / "secret.toml")
    outdir = allowed / "out"

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(panel.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG),
            _cloud_stat_key(outside_panel.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            ),
        },
    )
    attempts = _forbid_reads(monkeypatch, {panel, outside_panel})

    guard = PathGuard([allowed])
    op = find("health/panel/audit")
    base_request = {
        "vcf_input": str(vcf),
        "panel": str(panel),
        "research_panel": True,
        "outdir": str(outdir),
    }

    # Direct PathGuard check with calibration on must not open the online-only panel.
    guard.check(params_from_json(op, base_request))

    # Explicit calibration override still enforces PathGuard on implied reference paths.
    with pytest.raises(RequestError) as ref_err:
        guard.check(params_from_json(op, {**base_request, "download": True}))
    assert ref_err.value.code == "path_not_allowed"

    # Disallowed explicit online-only panel is rejected with 403 before cloud checks.
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        with pytest.raises(RequestError) as denied_err:
            manager.prepare_submission(
                op, {**base_request, "panel": str(outside_panel)}, guard
            )
        assert denied_err.value.status == 403
        assert denied_err.value.code == "path_not_allowed"

        # Approved submission checks implied paths without opening the online-only panel.
        prepared = manager.prepare_submission(
            op, base_request, guard, allow_online_only=True
        )
        assert panel in prepared.online_only
    finally:
        manager.shutdown()

    assert attempts == []


@pytest.mark.parametrize("path_based", [False, True], ids=["native", "path-based"])
def test_2253_library_scan_lists_online_only_genomic_files_without_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_based: bool
) -> None:
    """#2253/#2309: quick and deep scans list online-only BAM/CRAM/VCF/gVCF/FASTQ
    without reading them, unticked so an import can't ask for them."""
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    intake = tmp_path / "intake"
    person_dir = intake / "Alice"
    person_dir.mkdir(parents=True)

    bam = _write_minimal_bam(person_dir / "LAB1234_align.bam")
    cram = person_dir / "LAB1234_align.cram"
    cram.write_bytes(b"CRAM\x03\x00" + b"\0" * 32)
    vcf = _write_vcf_gz(person_dir / "LAB1234_calls.vcf.gz", sample="LAB1234")
    gvcf = _write_vcf_gz(person_dir / "LAB1234_calls.g.vcf.gz", sample="LAB1234")
    fq1 = person_dir / "LAB1234_R1.fastq.gz"
    with gzip.open(fq1, "wb") as stream:
        stream.write(b"@r1\nACGT\n+\nIIII\n")
    fq2 = person_dir / "LAB1234_R2.fastq"
    fq2.write_text("@r2\nACGT\n+\nIIII\n", encoding="utf-8")

    online_files = {bam, cram, vcf, gvcf, fq1, fq2}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in online_files
        },
    )
    attempts = _forbid_reads(monkeypatch, online_files)
    if sys.platform == "win32":
        if path_based:
            monkeypatch.setattr(windows_no_reparse, "on_local_drive", lambda _: False)
        real_open_file = windows_no_reparse.open_file

        def guard_open_file(folder: int, name: str, flags: int, mode: int) -> int:
            assert name not in online_names, f"Opened an online-only file: {name}"
            return real_open_file(folder, name, flags, mode)

        online_names = {path.name for path in online_files}
        monkeypatch.setattr(windows_no_reparse, "open_file", guard_open_file)
    elif path_based:
        monkeypatch.setattr(
            mygenomes_walk,
            "pin_folder",
            lambda folder, *, resolve=True: PinnedFolder(
                Path(os.path.realpath(folder) if resolve else os.fspath(folder)), None
            ),
        )

    with _serve(
        tmp_path, [mygenomes], browse_roots=[intake], mygenomes_root=mygenomes
    ) as client:
        status, quick = client.request("POST", "/library/scan", {"path": str(intake)})
        assert status == 200, quick
        status, started = client.request(
            "POST", "/library/scan", {"path": str(intake), "depth": "deep"}
        )
        assert status == 202, started
        deep = _deep_scan_plan(client, started["scan_id"])

        for result in (quick, deep):
            _validate_scan_response(result)
            assert "limited" not in result
            listed = {
                item["name"]: item
                for p in [*result["entries"], *result["singlets"]]
                for item in p["files"]
            }
            assert set(listed) == {path.name for path in online_files}
            assert listed[bam.name]["role"] == "alignment"
            assert listed[cram.name]["role"] == "alignment"
            assert listed[vcf.name]["role"] == "vcf"
            assert listed[gvcf.name]["role"] == "vcf"
            assert listed[fq1.name]["role"] == "fastq"
            assert listed[fq2.name]["role"] == "fastq"
            for item in listed.values():
                assert item["online_only"] is True
                assert item["include"] is False

    assert attempts == []


def test_2253_library_import_refuses_online_only_file_by_scan_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    intake = tmp_path / "intake"
    vcf = _write_vcf(intake / "Alice" / "LAB1234_calls.vcf", sample="LAB1234")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(vcf.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {vcf})

    with _serve(
        tmp_path, [mygenomes], browse_roots=[intake], mygenomes_root=mygenomes
    ) as client:
        status, started = client.request(
            "POST", "/library/scan", {"path": str(intake), "depth": "deep"}
        )
        assert status == 202, started
        deep = _deep_scan_plan(client, started["scan_id"])
        # An online-only file's ID, sent though unticked, is refused.
        status, library = client.request("GET", "/library")
        assert status == 200, library
        [proposal] = deep["entries"]
        status, refused = client.request(
            "POST",
            "/library/import",
            {
                "version": library["version"],
                "scan_id": started["scan_id"],
                "decisions": [
                    {
                        "key": proposal["key"],
                        "name": "Alice",
                        "lab": [f["id"] for f in proposal["files"]],
                    }
                ],
            },
        )
        assert (status, refused["error"]["code"]) == (409, "online_only")

    assert attempts == []


def test_2253_library_scan_never_opens_online_only_text_and_zip_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253/#2309: online-only text/ZIP candidates are never opened or
    proposed as microarray data; local files in the same scan still are."""
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    intake = tmp_path / "intake"

    kits_dir = intake / "Kits"
    kits_dir.mkdir(parents=True)
    txt_kit = kits_dir / "genome_Carol_Smith_v5_Full.txt"
    txt_kit.write_text(
        "# 23andMe\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n",
        encoding="utf-8",
    )
    csv_kit = kits_dir / "export.csv"
    csv_kit.write_text(
        "rsid,chromosome,position,genotype\nrs1,1,100,AA\n", encoding="utf-8"
    )
    zip_kit = kits_dir / "23andme_Carol.zip"
    with zipfile.ZipFile(zip_kit, "w") as archive:
        archive.writestr("genome.txt", "# 23andMe\nrs1\t1\t100\tAA\n")

    alice_dir = intake / "Alice"
    local_vcf = _write_vcf(alice_dir / "LAB9999_local.vcf", sample="LAB9999")
    tsv_candidate = alice_dir / "LAB9999_extra.tsv"
    tsv_candidate.write_text("rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8")

    online_candidates = {txt_kit, csv_kit, zip_kit, tsv_candidate}
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in online_candidates
        },
    )
    attempts = _forbid_reads(monkeypatch, online_candidates)

    with _serve(
        tmp_path, [mygenomes], browse_roots=[intake], mygenomes_root=mygenomes
    ) as client:
        status, result = client.request("POST", "/library/scan", {"path": str(intake)})
        assert status == 200, result
        _validate_scan_response(result)
        assert result["singlets"] == []

        listed = {
            item["name"]: item
            for p in [*result["entries"], *result["singlets"]]
            for item in p["files"]
        }
        # Online-only candidates are never classified as microarray data: the
        # kits make no proposal, and the TSV joins Alice's test as an unticked
        # other file.
        assert set(listed) == {local_vcf.name, tsv_candidate.name}
        assert listed[tsv_candidate.name]["role"] == "other"
        assert listed[tsv_candidate.name]["online_only"] is True
        assert listed[tsv_candidate.name]["include"] is False

        # Local files in the same scan are still read and proposed.
        local_item = listed[local_vcf.name]
        assert local_item["role"] == "vcf"
        assert "online_only" not in local_item
        assert local_item["include"] is True

    assert attempts == []


def test_2309_library_scan_with_origin_marks_never_opens_online_only_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2309: with origin marks in library.json, which a scan looks every file
    up in, online-only files are still listed without being opened."""
    mygenomes = tmp_path / "mygenomes"
    mygenomes.mkdir()
    intake = tmp_path / "intake"
    marked = _write_vcf(intake / "Alice" / "LAB1234_local.vcf", sample="LAB1234")
    cloud = _write_vcf(intake / "Alice" / "LAB1234_calls.vcf", sample="LAB1234")
    state = tmp_path / "state"
    state.mkdir()
    (state / "library.json").write_text(
        json.dumps(
            {
                "revision": "r1",
                "assignments": {},
                "people": {},
                "visibility": {},
                "origins": {_id(marked.resolve()): "generated"},
            }
        ),
        encoding="utf-8",
    )
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(cloud.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {cloud})

    with _serve(
        tmp_path, [mygenomes], browse_roots=[intake], mygenomes_root=mygenomes
    ) as client:
        status, quick = client.request("POST", "/library/scan", {"path": str(intake)})
        assert status == 200, quick
        status, started = client.request(
            "POST", "/library/scan", {"path": str(intake), "depth": "deep"}
        )
        assert status == 202, started
        deep = _deep_scan_plan(client, started["scan_id"])

        for result in (quick, deep):
            _validate_scan_response(result)
            listed = {
                item["name"]: item
                for p in [*result["entries"], *result["singlets"]]
                for item in p["files"]
            }
            assert listed[marked.name]["origin"] == "generated"
            assert listed[cloud.name]["online_only"] is True
            assert listed[cloud.name]["include"] is False

    assert attempts == []


def _deep_scan_plan(client: Any, scan_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status, view = client.request("GET", f"/library/scan/{scan_id}")
        assert status == 200, view
        if view["state"] != "running":
            assert view["state"] == "done", view
            return dict(view["plan"])
        time.sleep(0.02)
    raise AssertionError("the deep scan did not finish")
