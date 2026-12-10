"""Server preflight, job submission/rerun, and viewer-reference regressions for #2223."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import struct
import sys
import threading
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from typing import Any

import pytest

from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _CloudStatKey,
    _forbid_reads,
    _patch_cloud_stats,
    _write_minimal_bam,
)
from wgsextract_cli.core import quick_sex
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard
from wgsextract_cli.server.preflight import estimate


def _write_bam_with_m5(path: Path, contig: str, length: int, md5: str) -> Path:
    header = (
        f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:{contig}\tLN:{length}\tM5:{md5}\n"
    ).encode()
    cname = contig.encode() + b"\x00"
    raw = (
        b"BAM\x01"
        + struct.pack("<i", len(header))
        + header
        + struct.pack("<i", 1)
        + struct.pack("<i", len(cname))
        + cname
        + struct.pack("<i", length)
    )
    compressor = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
    cdata = compressor.compress(raw) + compressor.flush()
    bsize = 18 + len(cdata) + 8 - 1
    bgzf_header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(raw) & 0xFFFFFFFF, len(raw) & 0xFFFFFFFF)
    eof = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    path.write_bytes(bgzf_header + cdata + trailer + eof)
    return path


def _http_json(
    url: str,
    token: str,
    *,
    method: str = "POST",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_2223_y_lineage_preflight_skips_sex_probe_when_index_is_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2223: local BAM + online-only BAI must not invoke detect_sex during preflight."""
    bam = _write_minimal_bam(tmp_path / "local.bam")
    bai = tmp_path / "local.bam.bai"
    bai.write_bytes(b"BAI\x01offline-index")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(bai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {bai})

    called: list[Path] = []

    def fail_detect_sex(path: Path, **_kwargs: Any) -> quick_sex.SexEvidence:
        called.append(path)
        raise AssertionError(f"detect_sex must not run for online-only index: {path}")

    monkeypatch.setattr(quick_sex, "detect_sex", fail_detect_sex)

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        result = estimate(
            {
                "op": "lineage/y",
                "params": {"input": str(bam), "outdir": str(tmp_path / "out")},
            },
            guard,
            manager,
        )
        assert called == []
        assert any(
            d["code"] == "input_online_only"
            and d["severity"] == "warning"
            and d.get("path") == str(bai)
            for d in result["diagnostics"]
        )
    finally:
        manager.shutdown()
    assert attempts == []


def test_2223_y_lineage_preflight_skips_sex_probe_for_cram_with_online_only_ref_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2223: local CRAM with online-only reference .fai must not invoke detect_sex."""
    cram = tmp_path / "local.cram"
    cram.write_bytes(b"CRAM\x03\x00" + b"\0" * 32)
    crai = tmp_path / "local.cram.crai"
    crai.write_bytes(b"\x1f\x8b" + b"\0" * 16)
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    fai = tmp_path / "ref.fa.fai"
    fai.write_text("chr1\t4\t6\t4\t5\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(fai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {fai})

    def fail_detect_sex(path: Path, **_kwargs: Any) -> quick_sex.SexEvidence:
        raise AssertionError(f"detect_sex must not run for online-only .fai: {path}")

    monkeypatch.setattr(quick_sex, "detect_sex", fail_detect_sex)

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        estimate(
            {
                "op": "lineage/y",
                "params": {
                    "input": str(cram),
                    "ref": str(ref),
                    "outdir": str(tmp_path / "out"),
                },
            },
            guard,
            manager,
        )
    finally:
        manager.shutdown()
    assert attempts == []


def test_2223_preflight_relate_require_pair_does_not_block_with_online_only_vcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2223: one local single-sample VCF + one online-only VCF must stay runnable."""
    local_vcf = tmp_path / "local.vcf"
    local_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    cloud_vcf = tmp_path / "cloud.vcf"
    cloud_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS2\n",
        encoding="utf-8",
    )
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(cloud_vcf.stat()): (
                FILE_ATTRIBUTE_OFFLINE,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    attempts = _forbid_reads(monkeypatch, {cloud_vcf})

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        result = estimate(
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(local_vcf), str(cloud_vcf)],
                    "require_pair": True,
                    "outdir": str(tmp_path / "out"),
                },
            },
            guard,
            manager,
        )
        codes = {d["code"] for d in result["diagnostics"]}
        assert "input_online_only" in codes
        assert "relatedness_needs_pair" not in codes
        assert result["ready"] is True
    finally:
        manager.shutdown()
    assert attempts == []


def test_2223_server_refuses_online_only_submit_and_rerun_without_explicit_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2223: POST /v1/ops/{op} and POST /v1/jobs/{id}/rerun refuse online-only inputs unless allow_online_only=1."""
    bam = _write_minimal_bam(tmp_path / "sample.bam")
    bai = tmp_path / "sample.bam.bai"
    bai.write_bytes(b"BAI\x01")
    outdir = tmp_path / "out"
    outdir.mkdir()

    offline: dict[_CloudStatKey, tuple[int, int]] = {}
    _patch_cloud_stats(monkeypatch, offline)

    # Use a fast no-op worker so admitted jobs finish immediately without running tools.
    fake_worker = tmp_path / "fake_worker.py"
    fake_worker.write_text(
        "import json, sys\n"
        "sys.stdin.readline()\n"
        'print(json.dumps({"type": "result", "ok": False, "error": {"code": "failed", "message": "stopped"}}), flush=True)\n',
        encoding="utf-8",
    )
    guard = PathGuard([tmp_path])
    manager = JobManager(
        tmp_path / "state",
        config_path=tmp_path / "config.toml",
        allowed=[tmp_path],
        worker_command=[sys.executable, str(fake_worker)],
    )
    token = "test-online-only-token"
    server = Server(0, token, manager, guard)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = server.bind_url

        # 1. Direct submission with an online-only BAM is refused with 409 file_online_only.
        offline[_cloud_stat_key(bam.stat())] = (
            FILE_ATTRIBUTE_OFFLINE,
            _CLOUD_REPARSE_TAG,
        )
        status, body = _http_json(
            f"{base}/v1/ops/info",
            token,
            body={"input": str(bam), "outdir": str(outdir)},
        )
        assert status == 409
        assert body["error"]["code"] == "file_online_only"
        assert "sample.bam" in body["error"]["message"]

        # 2. Local BAM with an online-only .bai sidecar is also refused without allow_online_only=1.
        offline.clear()
        offline[_cloud_stat_key(bai.stat())] = (
            FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
            _CLOUD_REPARSE_TAG,
        )
        status, body = _http_json(
            f"{base}/v1/ops/info",
            token,
            body={"input": str(bam), "outdir": str(outdir)},
        )
        assert status == 409
        assert body["error"]["code"] == "file_online_only"
        assert "sample.bam.bai" in body["error"]["message"]

        # 3. Direct submission approving the listed files is admitted.
        status, submitted = _http_json(
            f"{base}/v1/ops/info?allow_online_only=1&wait=5"
            f"&online_only_digest={body['online_only']['digest']}",
            token,
            body={"input": str(bam), "outdir": str(outdir)},
        )
        assert status in (200, 202)
        job_id = submitted["id"]
        finished = manager.wait(job_id, 5.0)
        assert finished is not None and finished.done

        # 4. Rerun while input is online-only is refused with 409 unless allow_online_only=1.
        offline.clear()
        offline[_cloud_stat_key(bam.stat())] = (
            FILE_ATTRIBUTE_OFFLINE,
            _CLOUD_REPARSE_TAG,
        )
        status, rerun_err = _http_json(
            f"{base}/v1/jobs/{job_id}/rerun?offline=1",
            token,
        )
        assert status == 409
        assert rerun_err["error"]["code"] == "file_online_only"
        assert "sample.bam" in rerun_err["error"]["message"]

        # 5. Rerun approving the listed files succeeds.
        status, rerun_ok = _http_json(
            f"{base}/v1/jobs/{job_id}/rerun?offline=1&allow_online_only=1"
            f"&online_only_digest={rerun_err['online_only']['digest']}",
            token,
        )
        assert status == 202
        assert rerun_ok["rerun_of"] == job_id
        assert manager.wait(rerun_ok["id"], 5.0) is not None
    finally:
        server.shutdown()
        server.server_close()
        manager.shutdown()


def test_2223_viewer_reference_checks_reference_and_sidecars_before_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2223: local BAM + online-only reference .dict/.fa/.fai returns trackOnlineOnly without reading bytes."""
    script = (
        Path(__file__).resolve().parents[1]
        / "gui"
        / "examples"
        / "WGSExtract"
        / "scripts"
        / "viewer_reference.py"
    )
    spec = importlib.util.spec_from_file_location("viewer_reference_ref_test", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    seq = "ACGT" * 25
    md5 = hashlib.md5(seq.encode()).hexdigest()
    fasta = genomes / "ref.fa"
    fasta.write_text(f">chr1\n{seq}\n", encoding="utf-8")
    fai = genomes / "ref.fa.fai"
    fai.write_text(
        f"chr1\t{len(seq)}\t6\t{len(seq)}\t{len(seq) + 1}\n", encoding="utf-8"
    )
    dict_file = genomes / "ref.dict"
    dict_file.write_text(
        f"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:{len(seq)}\tM5:{md5}\n", encoding="utf-8"
    )
    config = tmp_path / "config.toml"
    config.write_text(f'reference_library = "{reflib.as_posix()}"\n', encoding="utf-8")

    bam = _write_bam_with_m5(tmp_path / "track.bam", "chr1", len(seq), md5)
    bai = tmp_path / "track.bam.bai"
    bai.write_bytes(b"BAI\x01")

    # Online-only .dict must not be read by dictionary.read_text().
    with monkeypatch.context() as mp:
        _patch_cloud_stats(
            mp,
            {
                _cloud_stat_key(dict_file.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        dict_attempts = _forbid_reads(mp, {dict_file})
        assert module.resolve_reference(str(bam), str(config)) == {
            "problem": "trackOnlineOnly",
            "fileName": "ref.dict",
            "onlineOnlyPaths": [str(dict_file)],
        }
        assert dict_attempts == []

    # Online-only FASTA itself (with local .fai and .dict) must not be read.
    with monkeypatch.context() as mp:
        _patch_cloud_stats(
            mp,
            {
                _cloud_stat_key(fasta.stat()): (
                    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        fasta_attempts = _forbid_reads(mp, {fasta})
        assert module.resolve_reference(str(bam), str(config)) == {
            "problem": "trackOnlineOnly",
            "fileName": "ref.fa",
            "onlineOnlyPaths": [str(fasta)],
        }
        assert fasta_attempts == []

    # Online-only .fai (even when the whole reference bundle is online-only) must not
    # be read; the problem names all three so one approval covers them.
    with monkeypatch.context() as mp:
        _patch_cloud_stats(
            mp,
            {
                _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
                for p in (fai, dict_file, fasta)
            },
        )
        fai_attempts = _forbid_reads(mp, {fai, dict_file, fasta})
        assert module.resolve_reference(str(bam), str(config)) == {
            "problem": "trackOnlineOnly",
            "fileName": "ref.fa.fai, ref.fa, ref.dict",
            "onlineOnlyPaths": [str(fai), str(fasta), str(dict_file)],
        }
        assert fai_attempts == []
