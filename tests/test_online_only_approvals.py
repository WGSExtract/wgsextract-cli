"""An approved job reads only the online-only files its admission disclosed (#2274, #2351)."""

from __future__ import annotations

import hashlib
import io
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _forbid_reads,
    _patch_cloud_stats,
)
from tests.test_online_only_files_jobs import _write_bam_with_m5
from wgsextract_cli.core import vcf_reference
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.server import worker as server_worker
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard, find
from wgsextract_cli.server.reference_probe import read_bounded_fai_lengths

_HG38_CHR1 = 248_956_422
_HG19_CHR1 = 249_250_621


def _offline(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    _patch_cloud_stats(
        monkeypatch,
        {
            path.stat().st_ino: (
                FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
            for path in paths
        },
    )


def _fasta(folder: Path, name: str, chr1: int) -> Path:
    fasta = folder / name
    fasta.write_text(">chr1\n" + "A" * 50 + "\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text(f"chr1\t{chr1}\t6\t50\t51\n", encoding="utf-8")
    return fasta


def _use_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reflib: Path) -> None:
    """The reference library for admission (these settings) and the worker
    (its config.toml)."""
    monkeypatch.setitem(settings, "reference_library", str(reflib))
    (tmp_path / "config.toml").write_text(
        f"reference_library = {str(reflib)!r}\n", encoding="utf-8"
    )


def run_approved_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    params: dict[str, Any],
    body: Callable[[], object],
) -> tuple[tuple[Path, ...], object]:
    """Admit ``params`` with online-only files allowed, then run ``body`` in
    the worker as that job: the files admission disclosed, and ``body``'s
    result."""
    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        op = find(op_name)
        submission = manager.prepare_submission(op, params, guard)
        monkeypatch.setattr(manager, "_pump", lambda: None)
        snapshot = manager.submit_prepared(op, submission, allow_online_only=True)
        request = manager._jobs[snapshot.id].worker_request(
            "lease",
            tmp_path / "config.toml",
            False,
            [str(tmp_path)],
            None,
            working_copy_overrides={},
        )
    finally:
        manager.shutdown()
    observed: list[object] = []

    class _Outcome:
        error = None
        failure_artifact = None

        def to_dict(self) -> dict[str, Any]:
            return {"status": "ok"}

    class _Operation:
        name = op_name
        command = op_name.replace("/", " ")

        def run(self, *_args: Any, **_kwargs: Any) -> _Outcome:
            observed.append(body())
            return _Outcome()

    with monkeypatch.context() as patch:
        patch.setattr(
            "wgsextract_cli.server.operations.find", lambda _name: _Operation()
        )
        patch.setattr(
            "wgsextract_cli.server.operations.params_from_json", lambda _op, p: p
        )
        patch.setattr(
            "wgsextract_cli.server.job_invocation.recorded_invocation",
            lambda *_a, **_kw: None,
        )
        assert (
            server_worker._run(
                {key: request[key] for key in request if key != "workspace_lease"},
                io.StringIO(""),
                io.StringIO(),
            )
            == 0
        )
    return submission.online_only, observed[0]


def test_2274_approved_bam_index_does_not_let_signature_search_read_other_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approving a BAM's online-only index doesn't approve an unrelated library
    FASTA's online-only .fai for find_fasta_by_signature or, for vcf/pharmcat,
    matching_alignment_fastas."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    other = _fasta(genomes, "a_other.fa", _HG19_CHR1)
    match = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    sample = tmp_path / "sample"
    sample.mkdir()
    bam = _write_bam_with_m5(
        sample / "sample.bam", "chr1", _HG38_CHR1, hashlib.md5(b"A" * 50).hexdigest()
    )
    bai = sample / "sample.bam.bai"
    bai.write_bytes(b"BAI\x01")
    other_fai = Path(f"{other}.fai")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, bai, other_fai)
    attempts = _forbid_reads(monkeypatch, {other_fai})

    def select() -> tuple[str | None, list[str]]:
        library = ReferenceLibrary(
            None,
            sequence_signature({"chr1": _HG38_CHR1}),
            skip_full_search=True,
            verify_download=False,
        )
        return library.fasta, library.matching_alignment_fastas({"chr1": _HG38_CHR1})

    disclosed, selected = run_approved_job(
        tmp_path,
        monkeypatch,
        "bam/to-cram",
        {"input": str(bam), "outdir": str(tmp_path / "out")},
        select,
    )

    assert disclosed == (bai,)
    assert selected == (str(match), [str(match)])
    assert attempts == []


def test_2274_approved_vcf_does_not_let_body_sampling_read_other_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirming a buildless online-only VCF approves only the VCF: REF-base
    sampling skips an online-only hg19 FASTA and uses the local hg38 one."""
    reflib = tmp_path / "reflib"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    online = _fasta(genomes, "a_hg19.fa", _HG19_CHR1)
    local = _fasta(genomes, "z_hg38.fa", _HG38_CHR1)
    vcf = tmp_path / "sample" / "sample.vcf"
    vcf.parent.mkdir()
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr1\t{pos}\t.\tA\tG\t.\tPASS\t.\n" for pos in range(1, 13)),
        encoding="utf-8",
    )
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, vcf, online)
    attempts = _forbid_reads(monkeypatch, {online})
    faidx: list[str] = []

    def fake_run_command(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        assert cmd[1] == "faidx", cmd
        faidx.append(cmd[2])
        stdout = "".join(f">{region}\nA\n" for region in cmd[3:])
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(vcf_reference, "get_tool_path", lambda name: name)
    monkeypatch.setattr(vcf_reference, "run_command", fake_run_command)

    disclosed, detection = run_approved_job(
        tmp_path,
        monkeypatch,
        "microarray",
        {"input": str(vcf), "outdir": str(tmp_path / "out")},
        lambda: vcf_reference.identify_vcf_reference(vcf, ref_lib_dir=str(reflib)),
    )

    assert disclosed == (vcf,)
    assert faidx == [str(local)]
    assert isinstance(detection, vcf_reference.VcfReferenceDetection)
    assert detection.build == "hg38"
    assert attempts == []


def test_2274_yfull_preflight_does_not_open_an_online_only_ref_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """y-mt-extract's explicit --ref check (read_bounded_fai_lengths) treats an
    online-only .fai as absent instead of downloading it."""
    fasta = _fasta(tmp_path, "hg38.fa", _HG38_CHR1)
    fai = Path(f"{fasta}.fai")
    _offline(monkeypatch, fai)
    attempts = _forbid_reads(monkeypatch, {fai})

    assert read_bounded_fai_lengths(fasta, PathGuard([tmp_path])) == ("missing", {})
    assert attempts == []
