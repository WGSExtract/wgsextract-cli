"""Regression tests for online-only health/panel/audit submission and recursive folder scan (#2253)."""

from __future__ import annotations

import gzip
import json
import zipfile
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _forbid_reads,
    _patch_cloud_stats,
    _write_minimal_bam,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
from wgsextract_cli.server import job_paths, library_scan
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.library_registry import LibraryRegistry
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
            "$ref": "#/$defs/LibraryFolderScanResult",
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
        job_paths,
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
            panel.stat().st_ino: (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG),
            outside_panel.stat().st_ino: (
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


def test_2253_library_scan_lists_online_only_genomic_files_without_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: recursive folder scan lists online-only BAM/CRAM/VCF/gVCF/FASTQ without reading."""
    managed = tmp_path / "managed"
    managed.mkdir()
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
    online_inodes = {path.stat().st_ino for path in online_files}
    monkeypatch.setattr(
        library_scan,
        "is_cloud_offline",
        lambda info: getattr(info, "st_ino", None) in online_inodes,
    )
    attempts = _forbid_reads(monkeypatch, online_files)

    guard = PathGuard([managed])
    browse_guard = PathGuard([intake])
    registry = LibraryRegistry(tmp_path / "registry.json")
    result = library_scan.scan_folder(
        guard, browse_guard, registry, _id(intake.resolve()), ""
    )

    assert attempts == []
    assert result["truncated"] is False
    assert result["file_count"] == 6
    _validate_scan_response(dict(result))

    listed = {item["name"]: item for p in result["proposals"] for item in p["files"]}
    assert set(listed) == {path.name for path in online_files}
    assert listed[bam.name]["kind"] == "BAM"
    assert listed[cram.name]["kind"] == "CRAM"
    assert listed[vcf.name]["kind"] == "VCF"
    assert listed[gvcf.name]["kind"] == "gVCF"
    assert listed[fq1.name]["kind"] == "FASTQ"
    assert listed[fq2.name]["kind"] == "FASTQ"
    for item in listed.values():
        assert item.get("online_only") is True
        assert "file_version" not in item
        assert "build" not in item
        assert "vendor" not in item


def test_2253_library_scan_lists_online_only_text_and_zip_as_unknown_not_importable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_catalog: bool
) -> None:
    """#2253: online-only text/ZIP candidates list as unknown without crashing or importing."""
    managed = tmp_path / "managed"
    managed.mkdir()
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
            path.stat().st_ino: (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for path in online_candidates
        },
    )
    attempts = _forbid_reads(monkeypatch, online_candidates)

    with _serve(
        tmp_path,
        [managed],
        browse_roots=[intake],
        mygenomes_root=managed if shared_catalog else None,
    ) as client:
        status, browse_data = client.request("GET", "/browse")
        assert status == 200
        root = next(
            entry["root"]
            for entry in browse_data["entries"]
            if entry["name"] == "intake"
        )

        status, result = client.request(
            "POST", "/library/folder-scan", {"root": root, "path": ""}
        )
        assert status == 200
        _validate_scan_response(result)

        listed = {
            item["name"]: item for p in result["proposals"] for item in p["files"]
        }
        assert set(listed) == {path.name for path in online_candidates} | {
            local_vcf.name
        }

        # Online-only text/ZIP candidates are listed as unknown and carry no file_version.
        for path in online_candidates:
            item = listed[path.name]
            assert item["kind"] == "unknown"
            assert item.get("online_only") is True
            assert "file_version" not in item

        # Local files in the same scan are still fingerprinted and importable.
        local_item = listed[local_vcf.name]
        assert local_item["kind"] == "VCF"
        assert "online_only" not in local_item
        assert len(local_item["file_version"]) == 64
        assert local_item.get("build") == "hg38"

        # Online-only candidates are not importable via /v1/library/register.
        status, lib = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        txt_item = listed[txt_kit.name]

        reg_status, reg_err = client.request(
            "POST",
            "/library/register",
            {
                "root": txt_item["root"],
                "path": txt_item["path"],
                "name": "Carol",
                "version": lib["version"],
            },
        )
        assert reg_status == 400
        assert reg_err["error"]["code"] == "usage"

        reg_status, reg_err = client.request(
            "POST",
            "/library/register",
            {
                "root": txt_item["root"],
                "path": txt_item["path"],
                "file_version": "0" * 64,
                "name": "Carol",
                "version": lib["version"],
            },
        )
        assert reg_status == 409
        assert reg_err["error"]["code"] == "file_online_only"

    assert attempts == []
