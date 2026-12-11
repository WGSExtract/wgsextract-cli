"""Regression tests for the remaining Windows online-only read paths (#2253)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.consent_disclosure import record_consent_access
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _CloudStatKey,
    _forbid_reads,
    _patch_cloud_stats,
    _write_minimal_bam,
)
from tests.test_online_only_files_jobs import _write_bam_with_m5
from wgsextract_cli.core import (
    calling_reference,
    execution_context,
    quick_sex,
    vcf_reference,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
from wgsextract_cli.core.ref_library.assets import (
    read_fai_lengths,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server import worker as server_worker
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.library import file_stamp
from wgsextract_cli.server.library_sex import LibrarySexScreen, LibrarySexSnapshot
from wgsextract_cli.server.operations import PathGuard, RequestError, find
from wgsextract_cli.server.preflight import estimate
from wgsextract_cli.server.transport import LibraryFile


def _load_viewer_script_module(script_name: str, module_name: str) -> Any:
    script = (
        Path(__file__).resolve().parents[1]
        / "gui"
        / "examples"
        / "WGSExtract"
        / "scripts"
        / script_name
    )
    scripts_dir = str(script.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec = importlib.util.spec_from_file_location(module_name, script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_viewer_reference_module(name: str) -> Any:
    return _load_viewer_script_module("viewer_reference.py", name)


def _write_download_manifest(fasta: Path, *, sha256: str | None = None) -> Path:
    data = fasta.read_bytes()
    digest = sha256 or hashlib.sha256(data).hexdigest()
    record = {
        "verification": "trust-on-first-use",
        "url_sha256": hashlib.sha256(b"https://example.invalid/ref.fa").hexdigest(),
        "sha256": digest,
        "size": len(data),
        "etag": '"abc123"',
    }
    path = manifest_path(fasta)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_2253_viewer_region_skips_online_only_cytobands_and_genes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: viewer_region must not open online-only cytobands or gene tables."""
    region_mod = _load_viewer_script_module("viewer_region.py", "viewer_region_2253")
    reflib = tmp_path / "reference"
    downloads = reflib / "downloads"
    downloads.mkdir(parents=True)

    cyto = downloads / "cytobands_hg38.tsv"
    cyto.write_text("chr1\t10000000\t20000000\tp11\tacen\n", encoding="utf-8")
    genes = downloads / "genes_hg38.tsv"
    genes.write_text(
        "symbol\tchrom\tstart\tend\nGENE1\tchr1\t50000000\t50010000\n",
        encoding="utf-8",
    )

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(cyto.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            ),
            _cloud_stat_key(genes.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG),
        },
    )
    chrom_len = 248_956_422
    with monkeypatch.context() as mp:
        attempts = _forbid_reads(mp, {cyto, genes})
        intervals = region_mod.safe_intervals("chr1", chrom_len, str(reflib), "hg38")
        assert intervals
        centers = region_mod._gene_probe_centers(
            str(reflib), "hg38", "chr1", intervals, chrom_len
        )
        assert isinstance(centers, list)
        assert attempts == []

    # With allow_online_only=True, the cytoband exclusion is read and applied.
    exclusions = region_mod._cytoband_exclusions(
        str(reflib), "hg38", "chr1", chrom_len, allow_online_only=True
    )
    assert exclusions


# ---------------------------------------------------------------------------
# Item 3: viewer_reference.py:105 / vcf_reference.py candidate FASTA sampling
# ---------------------------------------------------------------------------


def test_2253_vcf_reference_skips_online_only_fasta_and_retains_local_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: identify_vcf_reference must not sample online-only FASTAs via samtools faidx."""
    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)

    # Online-only hg38 FASTA (sorts before local_hg38.fa) with a local .fai.
    online_fa = genomes / "a_online_hg38.fa"
    online_fa.write_text(">chr1\nACGTACGTACGTACGT\n", encoding="utf-8")
    (genomes / "a_online_hg38.fa.fai").write_text(
        "chr1\t248956422\t6\t50\t51\n", encoding="utf-8"
    )

    # Local hg38 FASTA with a local .fai.
    local_fa = genomes / "z_local_hg38.fa"
    local_fa.write_text(">chr1\nACGTACGTACGTACGT\n", encoding="utf-8")
    (genomes / "z_local_hg38.fa.fai").write_text(
        "chr1\t248956422\t6\t50\t51\n", encoding="utf-8"
    )

    # Headerless/buildless VCF with 12 SNVs so body sampling runs.
    vcf = tmp_path / "unannotated.vcf"
    vcf_lines = [
        "##fileformat=VCFv4.2",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
        *(f"chr1\t{pos}\t.\tA\tG\t.\tPASS\t." for pos in range(1, 13)),
    ]
    vcf.write_text("\n".join(vcf_lines) + "\n", encoding="utf-8")

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(online_fa.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    attempts = _forbid_reads(monkeypatch, {online_fa})
    faidx_targets: list[str] = []

    def fake_run_command(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 3 and cmd[1] == "faidx":
            target = cmd[2]
            faidx_targets.append(target)
            assert Path(target).resolve() != online_fa.resolve(), (
                f"samtools faidx must not run on online-only FASTA: {target}"
            )
            stdout = "".join(f">{region}\nA\n" for region in cmd[3:])
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(vcf_reference, "get_tool_path", lambda name: name)
    monkeypatch.setattr(vcf_reference, "run_command", fake_run_command)

    detection = vcf_reference.identify_vcf_reference(vcf, ref_lib_dir=str(reflib))
    assert detection.build == "hg38"
    assert faidx_targets == [str(local_fa)]
    assert attempts == []

    # When only the online-only FASTA exists, viewer_reference returns trackOnlineOnly
    # without invoking samtools faidx or reading the online-only FASTA.
    local_fa.unlink()
    (genomes / "z_local_hg38.fa.fai").unlink()
    faidx_targets.clear()

    config = tmp_path / "config.toml"
    config.write_text(f'reference_library = "{reflib.as_posix()}"\n', encoding="utf-8")
    module = _load_viewer_reference_module("viewer_reference_2253_vcf")

    def fake_viewer_run(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 2 and cmd[1] == "view":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
                stderr="",
            )
        raise AssertionError(f"Unexpected command in viewer_reference: {cmd}")

    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda name: name
    )
    monkeypatch.setattr("wgsextract_cli.core.utils.run_command", fake_viewer_run)

    result = module.resolve_reference(str(vcf), str(config))
    assert result == {
        "problem": "trackOnlineOnly",
        "fileName": online_fa.name,
        "onlineOnlyPaths": [str(online_fa)],
    }
    assert faidx_targets == []
    assert attempts == []


def test_2253_vcf_reference_skips_online_only_dbsnp_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: _match_rsids skips an online-only dbSNP SQLite and falls back to bundled rsIDs."""
    reflib = tmp_path / "reference"
    downloads = reflib / "downloads"
    downloads.mkdir(parents=True)
    db_path = downloads / "dbsnp_common_hg38.rsid.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    conn.close()

    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(db_path.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    attempts = _forbid_reads(monkeypatch, {db_path})

    real_connect = sqlite3.connect

    def fail_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        # sqlite3 is shared process-wide (coverage.py writes its data file
        # through it too), so refuse only the online-only database.
        if Path(str(database).removeprefix("file:").split("?")[0]) == db_path:
            raise AssertionError(
                f"sqlite3.connect must not open online-only db: {database}"
            )
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(vcf_reference.sqlite3, "connect", fail_connect)

    sites = [
        vcf_reference.SampledVcfSite("19", 44908684, "rs429358", "T"),
        vcf_reference.SampledVcfSite("19", 44908822, "rs7412", "C"),
        vcf_reference.SampledVcfSite("15", 28120472, "rs12913832", "A"),
    ]
    matched = vcf_reference._match_rsids(sites, str(reflib), allow_online_only=False)
    assert matched is not None
    assert matched[1] == "hg38"
    assert attempts == []


# ---------------------------------------------------------------------------
# Item 4: viewer_reference.py:206 deferred managed-download manifest verification
# ---------------------------------------------------------------------------


def test_2253_viewer_reference_defers_manifest_verification_until_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: managed FASTA manifest verification must not hash an online-only FASTA
    or read an online-only .download.json before availability checks, while still
    enforcing integrity for local or explicitly confirmed files."""
    module = _load_viewer_reference_module("viewer_reference_2253_manifest")

    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    seq = "ACGT" * 25
    md5 = hashlib.md5(seq.encode()).hexdigest()
    fasta = genomes / "managed.fa"
    fasta.write_text(f">chr1\n{seq}\n", encoding="utf-8")
    fai = genomes / "managed.fa.fai"
    fai.write_text(
        f"chr1\t{len(seq)}\t6\t{len(seq)}\t{len(seq) + 1}\n", encoding="utf-8"
    )
    dict_file = genomes / "managed.dict"
    dict_file.write_text(
        f"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:{len(seq)}\tM5:{md5}\n", encoding="utf-8"
    )
    manifest = _write_download_manifest(fasta)
    config = tmp_path / "config.toml"
    config.write_text(f'reference_library = "{reflib.as_posix()}"\n', encoding="utf-8")

    bam = _write_bam_with_m5(tmp_path / "sample.bam", "chr1", len(seq), md5)
    (tmp_path / "sample.bam.bai").write_bytes(b"BAI\x01")

    # 1. Online-only FASTA with local .fai/.dict/.download.json: must NOT read FASTA or manifest.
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
        attempts = _forbid_reads(mp, {fasta, manifest})
        assert module.resolve_reference(str(bam), str(config)) == {
            "problem": "trackOnlineOnly",
            "fileName": fasta.name,
            "onlineOnlyPaths": [str(fasta)],
        }
        assert attempts == []

    # 2. Local FASTA with online-only .download.json manifest: must NOT read manifest.
    with monkeypatch.context() as mp:
        _patch_cloud_stats(
            mp,
            {
                _cloud_stat_key(manifest.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        attempts = _forbid_reads(mp, {manifest})
        assert module.resolve_reference(str(bam), str(config)) == {
            "problem": "trackOnlineOnly",
            "fileName": manifest.name,
            "onlineOnlyPaths": [str(manifest)],
        }
        assert attempts == []

    # 3. Tampered local FASTA (and explicitly approved online-only FASTA) still fails verification.
    _write_download_manifest(fasta, sha256="0" * 64)
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        module.resolve_reference(str(bam), str(config))

    with monkeypatch.context() as mp:
        _patch_cloud_stats(
            mp,
            {
                _cloud_stat_key(fasta.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
            module.resolve_reference(
                str(bam), str(config), approved_online_only=[str(fasta)]
            )


# ---------------------------------------------------------------------------
# Item 5: job_paths.py:144 bam/to-cram metadata-resolved online-only FASTA
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ref_mode", ["directory", "omitted"])
def test_2253_bam_to_cram_blocks_metadata_resolved_online_only_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref_mode: str
) -> None:
    """#2253: bam/to-cram with ref as a library directory or omitted must catch
    a metadata-resolved online-only FASTA during preflight and submission admission."""
    bam = _write_minimal_bam(tmp_path / "sample.bam")
    (tmp_path / "sample.bam.bai").write_bytes(b"BAI\x01")
    reflib = tmp_path / "reflib"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    fasta = genomes / "hg38.fa"
    fasta.write_text(">chr1\n" + "A" * 50 + "\n", encoding="utf-8")
    (genomes / "hg38.fa.fai").write_text("chr1\t1000\t6\t50\t51\n", encoding="utf-8")
    outdir = tmp_path / "out"
    outdir.mkdir()

    monkeypatch.setitem(settings, "reference_library", str(reflib))
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(fasta.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    attempts = _forbid_reads(monkeypatch, {fasta})

    params: dict[str, Any] = {"input": str(bam), "outdir": str(outdir)}
    if ref_mode == "directory":
        params["ref"] = str(reflib)

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        est = estimate(
            {"op": "bam/to-cram", "params": params},
            guard,
            manager,
        )
        matching = [
            d
            for d in est["diagnostics"]
            if d["code"] == "input_online_only" and d.get("path") == str(fasta)
        ]
        assert len(matching) == 1
        assert matching[0]["field"] == "ref"
        assert matching[0]["severity"] == "warning"

        op = find("bam/to-cram")
        with pytest.raises(RequestError) as exc_info:
            manager.submit(op, params, guard=guard)
        assert exc_info.value.status == 409
        assert exc_info.value.code == "file_online_only"
        assert fasta.name in str(exc_info.value)

        submission = manager.prepare_submission(op, params, guard)
        assert fasta in submission.online_only
        submission.require_admissible(
            allow_online_only=True,
            online_only_digest=submission.online_only_digest,
        )
    finally:
        manager.shutdown()

    assert attempts == []


# ---------------------------------------------------------------------------
# Item 6: library_sex.py:113 CRAM @SQ UR online-only reference in read-scope
# ---------------------------------------------------------------------------


def test_2253_library_sex_excludes_online_only_cram_ur_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: library sex screening must exclude online-only paths from the read_scope
    predicate so a local CRAM's @SQ UR reference cannot reach samtools coverage."""
    cram = tmp_path / "local.cram"
    cram.write_bytes(b"CRAM\x03\x00" + b"\0" * 32)
    crai = tmp_path / "local.cram.crai"
    crai.write_bytes(b"\x1f\x8b\x08\x00")
    ref = tmp_path / "cloud_ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    fai = tmp_path / "cloud_ref.fa.fai"
    fai.write_text("chr1\t1000\t6\t4\t5\n", encoding="utf-8")

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(ref.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    attempts = _forbid_reads(monkeypatch, {ref})

    coverage_called: list[list[str]] = []

    def fake_run_captured(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["samtools", "view"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "@HD\tVN:1.6\tSO:coordinate\n"
                    f"@SQ\tSN:chr1\tLN:1000\tUR:file://{ref.as_posix()}\n"
                    f"@SQ\tSN:chrX\tLN:1000\tUR:file://{ref.as_posix()}\n"
                    f"@SQ\tSN:chrY\tLN:1000\tUR:file://{ref.as_posix()}\n"
                ),
                stderr="",
            )
        if command[:2] == ["samtools", "coverage"]:
            coverage_called.append(command)
            raise AssertionError(
                f"samtools coverage must not run with online-only UR reference: {command}"
            )
        raise AssertionError(f"Unexpected samtools command: {command}")

    monkeypatch.setattr(quick_sex, "get_tool_path", lambda name: name)
    monkeypatch.setattr(quick_sex, "run_captured", fake_run_captured)

    screen = LibrarySexScreen(tmp_path / "sex_cache")
    try:
        file_entry: LibraryFile = {
            "id": "a" * 64,
            "name": cram.name,
            "kind": "CRAM",
            "status": "ready",
            "size_bytes": cram.stat().st_size,
        }
        snapshot = LibrarySexSnapshot()
        guard = PathGuard([tmp_path])
        screen.add(
            file_entry,
            cram,
            file_stamp(cram.lstat()),
            guard,
            snapshot=snapshot,
            scanned_workspace=None,
        )
        # Wait for the background _inspect future to finish and collect its verdict.
        for future in list(screen._pending.values()):
            evidence = future.result(timeout=5)
            assert not evidence.supported
            assert "outside the allowed folders" in evidence.method
    finally:
        screen.close()

    assert coverage_called == []
    assert attempts == []


# ---------------------------------------------------------------------------
# Item 7: preflight_readiness.py:761 online-only .fa.gz must not call is_bgzf
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("explicit_ref", [True, False])
def test_2253_preflight_does_not_open_online_only_fa_gz_before_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_ref: bool
) -> None:
    """#2253: preflight_readiness must check resolved .fa.gz cloud attributes and emit
    input_online_only before calling fasta_sidecars/is_bgzf."""
    bam = _write_minimal_bam(tmp_path / "sample.bam")
    (tmp_path / "sample.bam.bai").write_bytes(b"BAI\x01")
    reflib = tmp_path / "reflib"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    ref_gz = genomes / "hg38.fa.gz"
    ref_gz.write_bytes(b"\x1f\x8b\x08\x04placeholder-cloud-bytes")
    (genomes / "hg38.fa.gz.fai").write_text("chr1\t1000\t6\t50\t51\n", encoding="utf-8")
    outdir = tmp_path / "out"
    outdir.mkdir()

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(ref_gz.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
        },
    )
    attempts = _forbid_reads(monkeypatch, {ref_gz})

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        result = estimate(
            {
                "op": "bam/to-cram",
                "params": {
                    "input": str(bam),
                    "ref": str(ref_gz if explicit_ref else reflib),
                    "outdir": str(outdir),
                },
            },
            guard,
            manager,
        )
        matching = [
            d
            for d in result["diagnostics"]
            if d["code"] == "input_online_only" and d.get("path") == str(ref_gz)
        ]
        assert len(matching) == 1
        assert matching[0]["severity"] == "warning"
        assert matching[0]["field"] == "ref"
    finally:
        manager.shutdown()

    assert attempts == []


# ---------------------------------------------------------------------------
# Item 8: core/ref_library/assets.py:309 confirmed run with online-only .fai
# ---------------------------------------------------------------------------


def test_2253_confirmed_run_propagates_allow_online_only_to_fai_reader_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: local uncompressed FASTA + online-only .fai is blocked by default,
    and succeeds when execution_context / worker propagates the approved .fai."""
    fasta = tmp_path / "local.fa"
    fasta.write_text(">chr1\n" + "A" * 50 + "\n", encoding="utf-8")
    fai = tmp_path / "local.fa.fai"
    fai.write_text("chr1\t248956422\t6\t50\t51\n", encoding="utf-8")
    bam = _write_bam_with_m5(
        tmp_path / "sample.bam", "chr1", 248956422, hashlib.md5(b"A" * 50).hexdigest()
    )

    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(fai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )

    # 1. Without allow_online_only, read_fai_lengths does NOT open the online-only .fai.
    with record_consent_access() as access:
        assert read_fai_lengths(fasta) == {}
    access.assert_disclosed()

    # 2. With the .fai approved in ExecutionContext, read_fai_lengths and
    # validate_calling_reference succeed on the local FASTA + online-only .fai.
    monkeypatch.setattr(
        calling_reference,
        "get_bam_header",
        lambda _p: "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n",
    )
    approved = frozenset({execution_context.online_only_key(fai)})
    with execution_context.bound(approved_online_only=approved):
        assert read_fai_lengths(fasta) == {"chr1": 248956422}
        build = calling_reference.validate_calling_reference(str(bam), str(fasta))
        assert build == "hg38"

    # 3. Job worker_request propagates the approved paths transiently (never
    # persisted in job.record()), and worker._run binds them into execution_context.
    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        op = find("bam/to-cram")
        params = {
            "input": str(bam),
            "ref": str(fasta),
            "outdir": str(tmp_path / "out"),
        }
        submission = manager.prepare_submission(op, params, guard)
        assert fai in submission.online_only
        with pytest.raises(RequestError) as exc_info:
            submission.require_admissible(allow_online_only=False)
        assert exc_info.value.status == 409

        # Prevent spawning a real subprocess so we can inspect the queued Job record.
        monkeypatch.setattr(manager, "_pump", lambda: None)
        snap = manager.submit_prepared(
            op,
            submission,
            approved_online_only=submission.require_admissible(
                allow_online_only=True,
                online_only_digest=submission.online_only_digest,
            ),
        )
        job = manager._jobs[snap.id]
        worker_req = job.worker_request(
            "lease",
            tmp_path / "config.toml",
            False,
            [str(tmp_path)],
            None,
            working_copy_overrides={},
        )
        assert worker_req["approved_online_only"] == sorted(approved)
        assert "approved_online_only" not in job.record()
    finally:
        manager.shutdown()

    # Verify worker._run binds the approved paths into execution_context for op.run().
    observed: dict[str, Any] = {}

    class _FakeOutcome:
        error = None
        failure_artifact = None

        def to_dict(self) -> dict[str, Any]:
            return {"status": "ok"}

    class _FakeOp:
        name = "bam/to-cram"
        command = "bam to-cram"

        def run(self, *_args: Any, **_kwargs: Any) -> _FakeOutcome:
            observed["approved_online_only"] = (
                execution_context.current().approved_online_only
            )
            observed["lengths"] = read_fai_lengths(fasta)
            return _FakeOutcome()

    monkeypatch.setattr(
        "wgsextract_cli.server.operation_lookup.find", lambda _name: _FakeOp()
    )
    monkeypatch.setattr(
        "wgsextract_cli.server.operation_lookup.params_from_json", lambda _op, p: p
    )
    monkeypatch.setattr(
        "wgsextract_cli.server.job_invocation.recorded_invocation",
        lambda *_a, **_kw: None,
    )

    with record_consent_access() as access:
        exit_code = server_worker._run(worker_req, io.StringIO(""), io.StringIO())
    assert exit_code == 0
    access.assert_disclosed(paths=submission.online_only)
    assert access.opened_paths == {fai.resolve()}
    assert observed == {
        "approved_online_only": approved,
        "lengths": {"chr1": 248956422},
    }


# ---------------------------------------------------------------------------
# Item 9: preflight.py:189 ancestry/roh af_file warning, field mapping & dedup
# ---------------------------------------------------------------------------


def test_2253_ancestry_roh_online_only_af_file_gets_preflight_warning_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: an online-only ancestry/roh af_file (and companion index) outside the Library
    must appear in preflight input_online_only diagnostics mapped to af_file, without
    duplicates and without reading either file."""
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t100\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    outside_library = tmp_path / "external_af"
    outside_library.mkdir()
    af_file = outside_library / "gnomad_sites.vcf.gz"
    af_file.write_bytes(b"\x1f\x8b\x08\x04placeholder-af")
    af_tbi = outside_library / "gnomad_sites.vcf.gz.tbi"
    af_tbi.write_bytes(b"\x1f\x8b\x08\x04placeholder-tbi")
    outdir = tmp_path / "out"
    outdir.mkdir()

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(af_file.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            ),
            _cloud_stat_key(af_tbi.stat()): (
                FILE_ATTRIBUTE_OFFLINE,
                _CLOUD_REPARSE_TAG,
            ),
        },
    )
    attempts = _forbid_reads(monkeypatch, {af_file, af_tbi})

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        params = {
            "input": str(vcf),
            "af_file": str(af_file),
            "outdir": str(outdir),
        }
        est = estimate({"op": "ancestry/roh", "params": params}, guard, manager)
        online_diags = [
            d for d in est["diagnostics"] if d["code"] == "input_online_only"
        ]
        paths = [d.get("path") for d in online_diags]
        assert str(af_file) in paths
        assert str(af_tbi) in paths
        assert len(paths) == len(set(paths)), f"Duplicate online-only warnings: {paths}"
        for d in online_diags:
            if d.get("path") in {str(af_file), str(af_tbi)}:
                assert d["field"] == "af_file"
                assert d["severity"] == "warning"

        op = find("ancestry/roh")
        with pytest.raises(RequestError) as exc_info:
            manager.submit(op, params, guard=guard)
        assert exc_info.value.status == 409
        assert exc_info.value.code == "file_online_only"
        assert af_file.name in str(exc_info.value)

        submission = manager.prepare_submission(op, params, guard)
        submission.require_admissible(
            allow_online_only=True,
            online_only_digest=submission.online_only_digest,
        )
    finally:
        manager.shutdown()

    assert attempts == []


# ---------------------------------------------------------------------------
# PR #2267 review regressions
# ---------------------------------------------------------------------------


def test_2253_viewer_reference_primary_confirmation_keeps_optional_tables_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: approving the primary file in viewer_reference
    must not implicitly approve reads of optional online-only cytoband/gene tables
    during initial locus selection (both alignment and VCF fallback paths)."""
    module = _load_viewer_reference_module("viewer_reference_2253_optional_tables")
    import viewer_region

    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    downloads = reflib / "downloads"
    genomes.mkdir(parents=True)
    downloads.mkdir(parents=True)

    chrom_len = 248_956_422
    fasta = genomes / "hg38.fa"
    fasta.write_text(">chr1\n" + "ACGT" * 25 + "\n", encoding="utf-8")
    (genomes / "hg38.fa.fai").write_text(
        f"chr1\t{chrom_len}\t6\t50\t51\n", encoding="utf-8"
    )
    cyto = downloads / "cytobands_hg38.tsv"
    cyto.write_text("chr1\t10000000\t20000000\tp11\tacen\n", encoding="utf-8")
    genes = downloads / "genes_hg38.tsv"
    genes.write_text(
        "symbol\tchrom\tstart\tend\nGENE1\tchr1\t50000000\t50010000\n",
        encoding="utf-8",
    )

    config = tmp_path / "config.toml"
    config.write_text(f'reference_library = "{reflib.as_posix()}"\n', encoding="utf-8")

    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"placeholder-bam")
    (tmp_path / "sample.bam.bai").write_bytes(b"BAI\x01")
    vcf = tmp_path / "sample.vcf.gz"
    vcf.write_bytes(b"placeholder-vcf")
    (tmp_path / "sample.vcf.gz.tbi").write_bytes(b"TBI\x01")

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(bam.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            ),
            _cloud_stat_key(vcf.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            ),
            _cloud_stat_key(cyto.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            ),
            _cloud_stat_key(genes.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG),
        },
    )
    attempts = _forbid_reads(monkeypatch, {cyto, genes})

    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda name: name
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.metadata.get_bam_header",
        lambda _p: f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:{chrom_len}\n",
    )
    monkeypatch.setattr(
        viewer_region,
        "_score_probe",
        lambda *_a, **_kw: ((1, 1, 1, 1, 1, 0.0, 20, 20, 200), 1000, 1099),
    )
    monkeypatch.setattr(viewer_region, "_first_mapped_position", lambda *_a: 1000)

    # Path 1 (viewer_reference.py:277): alignment primary confirmation.
    bam_result = module.resolve_reference(
        str(bam), str(config), approved_online_only=[str(bam)]
    )
    assert bam_result["fasta"] == str(fasta)
    assert bam_result["locus"].startswith("chr1:")

    # Path 2 (viewer_reference.py:310): VCF fallback primary confirmation.
    def fake_vcf_run(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 2 and cmd[1] == "view":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "##fileformat=VCFv4.2\n"
                    "##assembly=GRCh38\n"
                    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
                ),
                stderr="",
            )
        if len(cmd) >= 2 and cmd[1] == "-l":
            return subprocess.CompletedProcess(cmd, 0, stdout="chr1\n", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr("wgsextract_cli.core.utils.run_command", fake_vcf_run)
    monkeypatch.setattr(viewer_region, "_vcf_present_contigs", lambda *_a: ["chr1"])
    monkeypatch.setattr(
        viewer_region, "_first_variant_position", lambda *_a: 50_000_000
    )
    monkeypatch.setattr(
        viewer_region, "_first_variant_record", lambda *_a: ("chr1", 50_000_000)
    )

    vcf_result = module.resolve_reference(
        str(vcf), str(config), approved_online_only=[str(vcf)]
    )
    assert vcf_result["fasta"] == str(fasta)
    assert vcf_result["locus"].startswith("chr1:")
    assert attempts == []


def test_2253_identify_vcf_reference_checks_online_only_before_header_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2253: identify_vcf_reference must check online-only availability before
    vcf_detection_header() so an online-only VCF is never opened when unapproved,
    and uses only a supplied header when one is provided."""
    vcf = tmp_path / "cloud.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=249250621>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )

    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(vcf.stat()): (
                FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
        },
    )

    with monkeypatch.context() as mp:
        attempts = _forbid_reads(mp, {vcf})

        # Without a supplied header, returns unknown without opening the VCF.
        no_header = vcf_reference.identify_vcf_reference(vcf)
        assert no_header.build is None
        assert no_header.model is None

        # With a supplied header declaring GRCh38, uses ONLY the supplied header
        # (never calling vcf_detection_header to open the on-disk hg19 placeholder).
        supplied = (
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr1,length=248956422>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        )
        from_supplied = vcf_reference.identify_vcf_reference(vcf, header=supplied)
        assert from_supplied.build == "hg38"

        # With a supplied header that lacks build metadata, still never opens the VCF.
        minimal_header = (
            "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        )
        unresolved = vcf_reference.identify_vcf_reference(vcf, header=minimal_header)
        assert unresolved.build is None
        assert attempts == []

    # When explicitly approved, on-disk header detection proceeds normally.
    approved = vcf_reference.identify_vcf_reference(vcf, allow_online_only=True)
    assert approved.build == "hg19"


@pytest.mark.parametrize("fai_online_only", [False, True])
def test_2253_admission_and_preflight_prefer_library_reference_over_beside_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fai_online_only: bool
) -> None:
    """#2253: with a matching local FASTA beside the BAM AND a matching online-only
    FASTA in the reference library, admission and preflight must use the same
    library-first rules as base_args()/ReferenceLibrary and report the online-only
    library dependency without reading it."""
    chrom_len = 248_956_422
    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    bam = _write_bam_with_m5(
        sample_dir / "sample.bam", "chr1", chrom_len, hashlib.md5(b"A" * 50).hexdigest()
    )
    (sample_dir / "sample.bam.bai").write_bytes(b"BAI\x01")

    # Local matching FASTA beside the BAM.
    local_fasta = sample_dir / "local_hg38.fa"
    local_fasta.write_text(">chr1\n" + "A" * 50 + "\n", encoding="utf-8")
    (sample_dir / "local_hg38.fa.fai").write_text(
        f"chr1\t{chrom_len}\t6\t50\t51\n", encoding="utf-8"
    )

    # Matching online-only FASTA in the configured reference library.
    reflib = tmp_path / "reflib"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    library_fasta = genomes / "hg38.fa"
    library_fasta.write_text(">chr1\n" + "A" * 50 + "\n", encoding="utf-8")
    library_fai = genomes / "hg38.fa.fai"
    library_fai.write_text(f"chr1\t{chrom_len}\t6\t50\t51\n", encoding="utf-8")

    outdir = tmp_path / "out"
    outdir.mkdir()

    monkeypatch.setitem(settings, "reference_library", str(reflib))
    offline: dict[_CloudStatKey, tuple[int, int]] = {
        _cloud_stat_key(library_fasta.stat()): (
            FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
            _CLOUD_REPARSE_TAG,
        )
    }
    forbidden = {library_fasta}
    if fai_online_only:
        offline[_cloud_stat_key(library_fai.stat())] = (
            FILE_ATTRIBUTE_OFFLINE,
            _CLOUD_REPARSE_TAG,
        )
        forbidden.add(library_fai)
    _patch_cloud_stats(monkeypatch, offline)
    attempts = _forbid_reads(monkeypatch, forbidden)

    # Verify the worker's ReferenceLibrary (called by base_args) actually selects the
    # library FASTA rather than the local FASTA beside the BAM.
    md5_sig = sequence_signature({"chr1": chrom_len})
    worker_lib = ReferenceLibrary(
        None, md5_sig, skip_full_search=True, verify_download=False
    )
    assert worker_lib.fasta == str(library_fasta)

    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        params = {"input": str(bam), "outdir": str(outdir)}
        est = estimate({"op": "bam/to-cram", "params": params}, guard, manager)
        matching = [
            d
            for d in est["diagnostics"]
            if d["code"] == "input_online_only" and d.get("path") == str(library_fasta)
        ]
        assert len(matching) == 1
        assert matching[0]["field"] == "ref"
        assert matching[0]["severity"] == "warning"

        op = find("bam/to-cram")
        with pytest.raises(RequestError) as exc_info:
            manager.submit(op, params, guard=guard)
        assert exc_info.value.status == 409
        assert exc_info.value.code == "file_online_only"
        assert library_fasta.name in str(exc_info.value)

        submission = manager.prepare_submission(op, params, guard)
        assert library_fasta in submission.online_only
        if fai_online_only:
            assert library_fai in submission.online_only
    finally:
        manager.shutdown()

    assert attempts == []


def test_2269_cloud_stat_patch_keeps_windows_tree_removal_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest removes tmp_path while a test's patches are still active. Windows
    removes trees through os.walk, which iterates os.scandir's result itself
    and calls DirEntry.is_junction(), so the patched scandir must keep both."""
    tree = tmp_path / "tree"
    cloud = tree / "Alice" / "cloud.bam"
    cloud.parent.mkdir(parents=True)
    cloud.write_bytes(b"bam")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(cloud.stat()): (FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS, 0)},
        windows_entry_ids=True,
    )
    # shutil.rmtree's descriptor-free path, the only one Windows has.
    monkeypatch.setattr(shutil, "_use_fd_functions", False)

    shutil.rmtree(tree)

    assert not tree.exists()
