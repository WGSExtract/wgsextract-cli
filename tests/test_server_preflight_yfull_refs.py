"""Server preflight and reference-lookup tests for ``reads/extract`` (YFull T2T)."""

from __future__ import annotations

import builtins
import gzip
import hashlib
import os
import random
import struct
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.consent_worker import read_worker_access, recorded_worker
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.online_only_helpers import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from tests.server_contract_validation import validate
from tests.server_preflight_client import _serve
from tests.session_probe_cache import install_session_probe_cache
from wgsextract_cli.commands._extract_helpers import base_args
from wgsextract_cli.commands.reads import _yfull as _extract_yfull
from wgsextract_cli.core import config, yfull_realign
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import HeaderLimit, read_header
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.ref_library.assets import (
    reference_dict_path,
    sequence_signature,
)
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.reference_probe import (
    t2t_diagnostics,
    y_mt_reference,
)

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

CONTIGS = ("chr1", "chrY", "chrM")
OLD = {"chr1": "1", "chrY": "Y", "chrM": "MT"}
_METADATA_LIMIT = 8 << 20


@pytest.fixture(autouse=True)
def _fast_yfull_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)
    install_fast_samtools_collate(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


def _names(bam: Path | str) -> set[str]:
    if _pysam is not None:
        with _pysam.AlignmentFile(str(bam), "rb") as af:
            return {read.query_name for read in af if read.query_name is not None}
    out = run_command(["samtools", "view", str(bam)], capture_output=True).stdout
    return {line.split("\t")[0] for line in out.splitlines()}


def _bgzip_bytes(data: bytes, dest: Path) -> Path:
    if _pysam is not None:
        with _pysam.BGZFile(str(dest), "w") as out_fh:
            out_fh.write(data)
        return dest
    raw = dest.with_name(dest.name + ".raw.tmp")
    raw.write_bytes(data)
    try:
        with dest.open("wb") as out_fh:
            run_command(["bgzip", "-c", str(raw)], stdout=out_fh)
    finally:
        raw.unlink(missing_ok=True)
    return dest


def _faidx(fasta: Path) -> None:
    if _pysam is not None:
        _pysam.faidx(str(fasta))
    else:
        run_command(["samtools", "faidx", str(fasta)])


def _index_alignment(path: Path) -> None:
    if _pysam is not None:
        _pysam.index(str(path))
    else:
        run_command(["samtools", "index", str(path)])


def _write_dict_from_plain(plain: Path, target_fasta: Path) -> None:
    if _pysam is None:
        run_command(
            [
                "samtools",
                "dict",
                str(target_fasta),
                "-o",
                reference_dict_path(target_fasta),
            ]
        )
        return
    records: list[tuple[str, list[str]]] = []
    current_name: str | None = None
    current_chunks: list[str] = []
    for raw_line in plain.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if current_name is not None:
                records.append((current_name, current_chunks))
            current_name = line[1:].split()[0]
            current_chunks = []
        else:
            current_chunks.append(line)
    if current_name is not None:
        records.append((current_name, current_chunks))
    uri = target_fasta.resolve().as_uri()
    out_lines = ["@HD\tVN:1.0\tSO:unsorted"]
    for name, chunks in records:
        seq = "".join(chunks).upper().encode("ascii")
        md5 = hashlib.md5(seq).hexdigest()
        out_lines.append(f"@SQ\tSN:{name}\tLN:{len(seq)}\tM5:{md5}\tUR:{uri}")
    Path(reference_dict_path(target_fasta)).write_bytes(
        ("\n".join(out_lines) + "\n").encode("utf-8")
    )


def _sam_to_bam(lines: Iterable[str], bam_path: Path) -> str:
    if _pysam is None:
        return sam_to_bam(lines, bam_path)
    sam = bam_path.with_suffix(".sam")
    sam.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    _pysam.sort("-o", str(bam_path), str(sam))
    _pysam.index(str(bam_path))
    return str(bam_path)


def _encode_cram(bam: str | Path, source_fasta: Path, cram: Path) -> Path:
    if _pysam is not None:
        _pysam.view(
            "-C",
            "-T",
            str(source_fasta),
            "-o",
            str(cram),
            str(bam),
            catch_stdout=False,
        )
        _pysam.index(str(cram))
        return cram
    run_command(
        ["samtools", "view", "-C", "-T", str(source_fasta), "-o", str(cram), str(bam)]
    )
    run_command(["samtools", "index", str(cram)])
    return cram


def _write_bgzf_fasta(plain: Path, dest_gz: Path) -> Path:
    _bgzip_bytes(plain.read_bytes(), dest_gz)
    _faidx(dest_gz)
    _write_dict_from_plain(plain, dest_gz)
    return dest_gz


@contextmanager
def _forbid_open(monkeypatch: pytest.MonkeyPatch, forbidden: Path) -> Iterator[None]:
    """Fail if Python opens ``forbidden`` via ``Path.open`` or ``open``."""
    target = os.path.normcase(os.path.abspath(forbidden))
    real_path_open = Path.open
    real_builtin_open = builtins.open

    def _check(candidate: Any) -> None:
        if (
            isinstance(candidate, (str, os.PathLike))
            and os.path.normcase(os.path.abspath(candidate)) == target
        ):
            raise AssertionError(f"oversized index was opened: {candidate}")

    def guarded_path_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        _check(self)
        return real_path_open(self, *args, **kwargs)

    def guarded_builtin_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _check(file)
        return real_builtin_open(file, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", guarded_path_open)
        scoped.setattr(builtins, "open", guarded_builtin_open)
        yield


def _bind_default_library(ref_lib: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        yfull_realign,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )


def _setup_custom_t2t_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, seed: int
) -> tuple[Path, Path, Path, str]:
    """Create an empty default library, a custom library with source.fa + T2T, and a paired BAM."""
    default_lib = tmp_path / "default_lib"
    (default_lib / "genomes").mkdir(parents=True)
    _bind_default_library(default_lib, monkeypatch)

    custom_lib = tmp_path / "custom_lib"
    custom_genomes = custom_lib / "genomes"
    custom_genomes.mkdir(parents=True)

    rng = random.Random(seed)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    source_fasta = write_fasta(
        custom_genomes / "source.fa", {OLD[c]: seqs[c] for c in CONTIGS}
    )
    _faidx(source_fasta)
    _write_dict_from_plain(source_fasta, source_fasta)
    t2t_gz = _write_bgzf_fasta(
        write_fasta(tmp_path / "chm13v2.0.fa", seqs),
        custom_genomes / "chm13v2.0.fa.gz",
    )

    lines = ["@HD\tVN:1.6\tSO:coordinate"] + [
        f"@SQ\tSN:{OLD[c]}\tLN:3000" for c in CONTIGS
    ]
    for contig in CONTIGS:
        genome = seqs[contig]
        for i, start in enumerate(range(100, 1500, 300)):
            mate = start + 200
            name = f"{contig}_{i}"
            lines += [
                f"{name}\t99\t{OLD[contig]}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}",
                f"{name}\t147\t{OLD[contig]}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}",
            ]
    (tmp_path / "src").mkdir()
    sample = _sam_to_bam(lines, tmp_path / "src" / "old.bam")
    run_wgsextract("library", "facts", "set", "--input", sample, "--sex", "Male")
    return custom_lib, source_fasta, t2t_gz, sample


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_preflight_requires_t2t_reference_and_offers_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YFull T2T preflight refuses to silently use another build and offers T2Tv20 download."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    # Install a GRCh38 FASTA to prove preflight does not silently accept another build.
    other_fasta = genomes / "hs38.fa"
    other_fasta.write_bytes(b">chr1\n" + b"A" * 100 + b"\n")
    _bind_default_library(ref_lib, monkeypatch)

    grch38_bam = _sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_hg38.bam",
    )
    t2t_bam = _sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248387328",
            "@SQ\tSN:chrY\tLN:62460029",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_t2t.bam",
    )

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        # GRCh38 BAM with t2t=True and no T2T installed -> blocked with T2Tv20 download repair.
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(grch38_bam),
                    "ref": str(other_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not report["ready"], report
        validate(report, "Estimate")
        errors = [
            d for d in report["diagnostics"] if d["code"] == "reference_unconfirmed"
        ]
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"
        assert errors[0]["repair"] == {
            "op": "ref/get",
            "path": str(grch38_bam),
            "params": {"genome": "T2Tv20"},
            "requires_consent": True,
        }

        # Already-T2T BAM with t2t=True does not require T2T FASTA to realign.
        status, t2t_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(t2t_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and t2t_report["ready"], t2t_report

        # Installing T2T CHM13 v2.0 with .fai/.gzi but no .dict blocks preflight.
        plain_t2t = tmp_path / "chm13v2.0.fa"
        plain_t2t.write_bytes(b">chrY\n" + b"A" * 100 + b"\n")
        t2t_gz = genomes / "chm13v2.0.fa.gz"
        _bgzip_bytes(plain_t2t.read_bytes(), t2t_gz)
        _faidx(t2t_gz)
        status, missing_dict_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not missing_dict_report["ready"], missing_dict_report
        assert any(
            d["code"] == "reference_metadata_unavailable"
            and "chm13v2.0.dict" in d["message"]
            for d in missing_dict_report["diagnostics"]
        ), missing_dict_report

        # Adding the sequence dictionary makes GRCh38 BAM preflight ready.
        Path(reference_dict_path(t2t_gz)).write_text(
            "@HD\tVN:1.6\n@SQ\tSN:chrY\tLN:100\n", encoding="utf-8"
        )
        status, ready_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and ready_report["ready"], ready_report


@needs_tools("bwa", "samtools", "bgzip")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_2188_yfull_t2t_custom_ref_library_dir_shared_between_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When T2T is only in a reference-library dir passed via ref, preflight and execution both find it."""
    custom_lib, source_fasta, t2t_gz, sample = _setup_custom_t2t_sample(
        tmp_path, monkeypatch, seed=7
    )
    custom_genomes = custom_lib / "genomes"

    # Confirm base_args() resolves custom_lib to source.fa (a file, not the library dir).
    resolved = base_args(
        sample,
        ref=custom_lib,
        outdir=tmp_path / "out_check",
        threads=2,
        memory=None,
    )
    assert resolved.ref == str(source_fasta)

    # Preflight fails without --ref (default_lib has no T2T) and passes with --ref custom_lib.
    fai = Path(f"{t2t_gz}.fai")
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(
        trace,
        setup=(
            "from wgsextract_cli.core.alignment import memory\n"
            "memory.total_memory = lambda: 16 * 1024**3\n"
        ),
        online_only=[fai],
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, without_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(sample),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not without_ref["ready"], without_ref

        status, with_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(sample),
                    "ref": str(custom_lib),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and with_ref["ready"], with_ref

        _patch_cloud_stats(
            monkeypatch,
            {_cloud_stat_key(fai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
        )
        out = tmp_path / "out_with_source"
        route = "/ops/reads/extract"
        params = {
            "region": "ymt",
            "input": str(sample),
            "ref": str(custom_lib),
            "outdir": str(out),
            "t2t": True,
            "threads": 2,
        }
        status, refused = client.request("POST", route, params)
        assert (status, refused["error"]["code"]) == (409, "file_online_only"), refused
        review = refused["online_only"]
        assert review["files"] == [fai.name]
        assert not trace.exists()
        status, job = client.request(
            "POST",
            f"{route}?wait=45&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        access = read_worker_access(trace)
        access.assert_disclosed(paths=[fai.parent / name for name in review["files"]])
        assert access.opened_paths == {fai.resolve()}
        assert status == 200 and job["status"] == "succeeded", job

    final = out / "old_Y_MT_T2T.bam"
    assert final.is_file()
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}

    for sidecar in custom_genomes.glob("source.*"):
        sidecar.unlink()
    out_only_t2t = tmp_path / "out_only_t2t"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        sample,
        "--ref",
        str(custom_lib),
        "--outdir",
        str(out_only_t2t),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_only_t2t / "old_Y_MT_T2T.bam").is_file()


@needs_tools("samtools", "bgzip")
def test_2188_yfull_t2t_preflight_blocks_plain_gzip_and_unreadable_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain-gzip or unreadable chm13v2.0.fa.gz blocks YFull T2T preflight instead of passing."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    _bind_default_library(ref_lib, monkeypatch)

    grch38_bam = _sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_hg38.bam",
    )
    t2t_gz = genomes / "chm13v2.0.fa.gz"
    t2t_gz.write_bytes(gzip.compress(b">chrY\n" + b"A" * 100 + b"\n"))

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, plain_gz_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not plain_gz_report["ready"], plain_gz_report
        validate(plain_gz_report, "Estimate")
        errors = [
            d
            for d in plain_gz_report["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        ]
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"
        assert errors[0]["path"] == str(t2t_gz)
        assert "BGZF" in errors[0]["message"]
        assert "repair" not in errors[0] and "repair_op" not in errors[0]

        plain_t2t = tmp_path / "chm13v2.0.fa"
        plain_t2t.write_bytes(b">chrY\n" + b"A" * 100 + b"\n")
        _write_bgzf_fasta(plain_t2t, t2t_gz)

        def _unreadable(_path: str) -> bool:
            raise WGSExtractError("permission denied")

        monkeypatch.setattr(
            "wgsextract_cli.server.repair_hints.is_bgzf",
            _unreadable,
        )
        status, unreadable_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not unreadable_report["ready"], unreadable_report
        validate(unreadable_report, "Estimate")
        unreadable_errors = [
            d
            for d in unreadable_report["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        ]
        assert len(unreadable_errors) == 1
        assert unreadable_errors[0]["severity"] == "error"
        assert unreadable_errors[0]["path"] == str(t2t_gz)
        assert "repair" not in unreadable_errors[0]


@needs_tools("bwa", "samtools", "bgzip")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_2188_yfull_t2t_tilde_ref_library_expanded_in_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--ref '~/custom_lib' expands '~' before permission and directory checks in preflight and execution."""
    for env_var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(env_var, str(tmp_path))

    custom_lib, _source_fasta, t2t_gz, sample = _setup_custom_t2t_sample(
        tmp_path, monkeypatch, seed=11
    )
    custom_genomes = custom_lib / "genomes"

    assert _extract_yfull.find_t2t_reference(Path("~/custom_lib")) == t2t_gz
    assert _extract_yfull.t2t_reference("~/custom_lib") == str(t2t_gz)
    allowed_guard = PathGuard([tmp_path])
    assert (
        t2t_diagnostics(Path(sample), Path("~/custom_lib"), allowed_guard, set()) == []
    )

    other_root = tmp_path / "other_root"
    other_root.mkdir()
    denied_guard = PathGuard([other_root])
    assert (
        _extract_yfull.find_t2t_reference(
            Path("~/custom_lib"), allowed=denied_guard.allows
        )
        is None
    )

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(sample),
                    "ref": "~/custom_lib",
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report

    out_with_source = tmp_path / "out_tilde_with_source"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        sample,
        "--ref",
        "~/custom_lib",
        "--outdir",
        str(out_with_source),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_with_source / "old_Y_MT_T2T.bam").is_file()

    for sidecar in custom_genomes.glob("source.*"):
        sidecar.unlink()
    out_only_t2t = tmp_path / "out_tilde_only_t2t"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        sample,
        "--ref",
        "~/custom_lib",
        "--outdir",
        str(out_only_t2t),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_only_t2t / "old_Y_MT_T2T.bam").is_file()


def _subset_y_mt_cram(
    tmp_path: Path,
    seqs: dict[str, str],
    source_fasta: Path,
    name: str = "subset.cram",
    *,
    signature: str | None = None,
    signature_record: str = "@CO",
) -> Path:
    """Build a Y/MT-only CRAM whose @SQ is a strict subset of ``source_fasta``."""
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chrY\tLN:{len(seqs['chrY'])}",
        f"@SQ\tSN:chrM\tLN:{len(seqs['chrM'])}",
        "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
    ]
    if signature:
        if signature_record == "@RG":
            lines[-1] += f"\tDS:MD5:{signature}"
        else:
            lines.append(f"@CO\tMD5:{signature}")
    for contig in ("chrY", "chrM"):
        genome = seqs[contig]
        for i, start in enumerate(range(100, 1500, 300)):
            mate = start + 200
            qname = f"{contig}_{i}"
            lines += [
                f"{qname}\t99\t{contig}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}\tRG:Z:rg1",
                f"{qname}\t147\t{contig}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}\tRG:Z:rg1",
            ]
    bam = _sam_to_bam(lines, tmp_path / f"{Path(name).stem}.bam")
    return _encode_cram(bam, source_fasta, tmp_path / name)


@needs_tools("bwa", "samtools", "bgzip")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_2228_yfull_subset_cram_with_library_reference_passes_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Y/MT-only subset CRAM decoded by a full library FASTA passes preflight, tools ready, and execution."""
    ref_lib = tmp_path / "ref_lib"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)

    rng = random.Random(2228)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    hs38_plain = write_fasta(tmp_path / "hs38.fa", seqs)
    hs38_gz = _write_bgzf_fasta(hs38_plain, genomes / "hs38.fa.gz")

    t2t_seqs = {**seqs, "chrY": seqs["chrY"] + "A" * 200}
    t2t_plain = write_fasta(tmp_path / "chm13v2.0.fa", t2t_seqs)
    _write_bgzf_fasta(t2t_plain, genomes / "chm13v2.0.fa.gz")

    work = tmp_path / "work"
    work.mkdir()
    subset_cram = _subset_y_mt_cram(work, seqs, hs38_gz)
    run_wgsextract(
        "library", "facts", "set", "--input", str(subset_cram), "--sex", "Male"
    )

    _bind_default_library(ref_lib, monkeypatch)
    monkeypatch.setitem(config.settings, "reference_library", str(ref_lib))

    assert yfull_realign.yfull_realign_mappers(subset_cram, ref=ref_lib) == ("bwa",)
    assert yfull_realign.yfull_realign_mappers(subset_cram) == ("bwa",)

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        for extra in ({"ref": str(ref_lib)}, {}):
            for route in ("/estimate", "/estimate?check_dependencies=1"):
                status, report = client.request(
                    "POST",
                    route,
                    {
                        "op": "reads/extract",
                        "params": {
                            "region": "ymt",
                            "input": str(subset_cram),
                            "outdir": str(work),
                            "t2t": True,
                            **extra,
                        },
                    },
                )
                assert status == 200 and report["ready"], (extra, route, report)
                validate(report, "Estimate")
                assert not any(
                    d["code"] == "reference_unconfirmed" for d in report["diagnostics"]
                ), report

    out = tmp_path / "out_subset"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        str(subset_cram),
        "--ref",
        str(ref_lib),
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "subset_Y_MT_T2T.bam"
    assert final.is_file()
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_subset_cram_unsuitable_library_references_still_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unsuitable library FASTAs (wrong build, wrong M5, missing contig, or clashing default) still block."""
    rng = random.Random(2229)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    source_fa = write_fasta(tmp_path / "src.fa", seqs)
    _faidx(source_fa)

    work = tmp_path / "work"
    work.mkdir()
    subset_cram = _subset_y_mt_cram(work, seqs, source_fa)

    # CRAM with an extra contig missing from the library FASTA.
    extra_fa = write_fasta(
        tmp_path / "extra_src.fa", {**seqs, "chrUn_extra": "G" * 500}
    )
    _faidx(extra_fa)
    extra_bam = _sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chrY\tLN:3000",
            "@SQ\tSN:chrM\tLN:3000",
            "@SQ\tSN:chrUn_extra\tLN:500",
        ],
        work / "extra.bam",
    )
    extra_cram = _encode_cram(extra_bam, extra_fa, work / "extra.cram")

    def _make_lib(name: str) -> Path:
        lib = tmp_path / name
        genomes = lib / "genomes"
        genomes.mkdir(parents=True)
        t2t_plain = write_fasta(
            tmp_path / f"{name}_t2t.fa", {**seqs, "chrY": seqs["chrY"] + "A" * 200}
        )
        _write_bgzf_fasta(t2t_plain, genomes / "chm13v2.0.fa.gz")
        return lib

    # 1. Library has only T2T (chrY length differs).
    only_t2t_lib = _make_lib("lib_only_t2t")

    # 2. Library hs38.fa.gz has matching lengths but different sequence content (M5 differs).
    wrong_m5_lib = _make_lib("lib_wrong_m5")
    wrong_seqs = {**seqs, "chrY": "T" * 3000}
    _write_bgzf_fasta(
        write_fasta(tmp_path / "wrong_m5.fa", wrong_seqs),
        wrong_m5_lib / "genomes" / "hs38.fa.gz",
    )

    # 3. Library hs38.fa.gz lacks chrUn_extra present in extra_cram.
    missing_contig_lib = _make_lib("lib_missing_contig")
    _write_bgzf_fasta(source_fa, missing_contig_lib / "genomes" / "hs38.fa.gz")

    # 4. Multi-build library where base_args() selects hg19.fa.gz before hs38.fa.gz and rejects it.
    multi_build_lib = _make_lib("lib_multi_build")
    hg19_seqs = {**seqs, "chrY": seqs["chrY"] + "C" * 100}
    _write_bgzf_fasta(
        write_fasta(tmp_path / "hg19.fa", hg19_seqs),
        multi_build_lib / "genomes" / "hg19.fa.gz",
    )
    _write_bgzf_fasta(source_fa, multi_build_lib / "genomes" / "hs38.fa.gz")

    # Confirm execution parity for case 4: base_args() drops the clashing hg19.fa.gz to None.
    assert (
        base_args(
            str(subset_cram),
            ref=multi_build_lib,
            outdir=tmp_path / "out_multi",
            threads=1,
            memory=None,
            y_mt_reference=True,
        ).ref
        is None
    )

    _bind_default_library(only_t2t_lib, monkeypatch)

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        for label, cram, lib in (
            ("only_t2t", subset_cram, only_t2t_lib),
            ("wrong_m5", subset_cram, wrong_m5_lib),
            ("missing_contig", extra_cram, missing_contig_lib),
            ("multi_build_clashing_default", subset_cram, multi_build_lib),
        ):
            status, report = client.request(
                "POST",
                "/estimate",
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": str(cram),
                        "ref": str(lib),
                        "outdir": str(work),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not report["ready"], (label, report)
            assert any(
                d["code"] == "reference_unconfirmed" and d["severity"] == "error"
                for d in report["diagnostics"]
            ), (label, report)


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_preflight_enforces_8mib_metadata_guard_on_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized (>8 MiB) .fai indexes are refused by preflight without scanning to EOF."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    plain_t2t = tmp_path / "chm13v2.0.fa"
    plain_t2t.write_bytes(b">chrY\n" + b"A" * 200 + b"\n")
    _write_bgzf_fasta(plain_t2t, genomes / "chm13v2.0.fa.gz")
    _bind_default_library(ref_lib, monkeypatch)

    bam = _sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "hg38.bam",
    )
    wrong_fasta = write_fasta(tmp_path / "wrong.fa", {"chr1": "A" * 500})
    _faidx(wrong_fasta)
    wrong_fai = Path(f"{wrong_fasta}.fai")

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        # Within 8 MiB: clashing .fai is inspected and blocks with reference_mismatch.
        status, small_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": bam,
                    "ref": str(wrong_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not small_report["ready"], small_report
        with pytest.raises(WGSExtractError, match="chr1 is 500 bp there") as clash:
            run_wgsextract(
                "reads",
                "extract",
                "--region",
                "ymt",
                "--input",
                bam,
                "--ref",
                str(wrong_fasta),
            )
        assert any(
            d["code"] == "reference_mismatch" and d["message"] == str(clash.value)
            for d in small_report["diagnostics"]
        )

        # Above 8 MiB: .fai is not opened and blocks with reference_metadata_unavailable
        # instead of silently reporting no clash.
        os.truncate(wrong_fai, _METADATA_LIMIT + 1)
        with _forbid_open(monkeypatch, wrong_fai):
            status, huge_report = client.request(
                "POST",
                "/estimate",
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": bam,
                        "ref": str(wrong_fasta),
                        "outdir": str(tmp_path),
                        "t2t": True,
                    },
                },
            )
        assert status == 200 and not huge_report["ready"], huge_report
        validate(huge_report, "Estimate")
        assert any(
            d["code"] == "reference_metadata_unavailable"
            and d["severity"] == "error"
            and wrong_fai.name in d["message"]
            for d in huge_report["diagnostics"]
        ), huge_report
        assert not any(
            d["code"] == "reference_mismatch" for d in huge_report["diagnostics"]
        )

        # Execution still reads the full .fai and applies the same length check.
        with pytest.raises(WGSExtractError, match="chr1 is 500 bp there"):
            run_wgsextract(
                "reads",
                "extract",
                "--region",
                "ymt",
                "--input",
                bam,
                "--ref",
                str(wrong_fasta),
            )

        # Subset CRAM with a library FASTA whose .fai exceeds 8 MiB (and no .dict) stays unconfirmed.
        rng = random.Random(2230)
        seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
        hs38_gz = _write_bgzf_fasta(
            write_fasta(tmp_path / "hs38_huge.fa", seqs), genomes / "hs38.fa.gz"
        )
        cram = _subset_y_mt_cram(tmp_path, seqs, hs38_gz, name="huge_fai_subset.cram")
        Path(reference_dict_path(hs38_gz)).unlink()
        os.truncate(Path(f"{hs38_gz}.fai"), _METADATA_LIMIT + 1)

        # Preflight stops at the same bound for configured, directory and explicit FASTAs.
        hs38_fai = Path(f"{hs38_gz}.fai")
        monkeypatch.setitem(config.settings, "reference_library", str(ref_lib))
        with _forbid_open(monkeypatch, hs38_fai):
            for ref in (None, ref_lib, hs38_gz):
                assert yfull_realign.yfull_realign_mappers(cram, ref=ref) == ("bwa",)
                status, cram_report = client.request(
                    "POST",
                    "/estimate",
                    {
                        "op": "reads/extract",
                        "params": {
                            "region": "ymt",
                            "input": str(cram),
                            "outdir": str(tmp_path),
                            "t2t": True,
                            **({"ref": str(ref)} if ref is not None else {}),
                        },
                    },
                )
                assert status == 200 and not cram_report["ready"], (ref, cram_report)
                assert any(
                    d["code"] == "reference_unconfirmed"
                    and d["severity"] == "error"
                    and hs38_fai.name in d["message"]
                    for d in cram_report["diagnostics"]
                ), (ref, cram_report)
        for ref in (None, ref_lib, hs38_gz):
            assert base_args(
                cram,
                ref=ref,
                outdir=tmp_path,
                threads=1,
                memory=None,
                y_mt_reference=True,
            ).ref == str(hs38_gz)


@pytest.mark.parametrize("signature_record", ["@CO", "@RG"])
@needs_tools("samtools", "bgzip", "bwa")
def test_2270_yfull_subset_cram_uses_header_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signature_record: str
) -> None:
    library = tmp_path / "refs"
    genomes = library / "genomes"
    genomes.mkdir(parents=True)
    _bind_default_library(library, monkeypatch)
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    rng = random.Random(2270)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    plain = write_fasta(tmp_path / "full.fa", seqs)
    if signature_record == "@CO":
        # Find a full FASTA by its signature, not the wrong-M5 subset FASTA.
        full = _write_bgzf_fasta(plain, genomes / "full.fa.gz")
        signature = sequence_signature({c: len(s) for c, s in seqs.items()})
    else:
        # A catalog signature can also re-resolve a wrong default build
        # without a FASTA with that exact sequence-dictionary signature.
        full = _write_bgzf_fasta(plain, genomes / "hg38.fa.gz")
        _write_bgzf_fasta(plain, genomes / "hg19.fa.gz")
        signature = next(
            sig for sig, model in REFERENCE_MODELS.items() if model[0] == "hg38"
        )
    _write_bgzf_fasta(
        write_fasta(tmp_path / "wrong.fa", {"chrY": "T" * 3000, "chrM": seqs["chrM"]}),
        genomes / "subset.fa.gz",
    )
    _write_bgzf_fasta(
        write_fasta(tmp_path / "chm13.fa", {**seqs, "chrY": seqs["chrY"] + "A"}),
        genomes / _extract_yfull.T2T_FASTA,
    )
    cram = _subset_y_mt_cram(
        tmp_path, seqs, full, signature=signature, signature_record=signature_record
    )
    header = read_cram_header(cram)
    assert header is not None
    selection = y_mt_reference(library, header, PathGuard([tmp_path]), cram=True)
    assert selection.cram_source(header).fasta == full
    base = base_args(
        cram, ref=library, outdir=tmp_path, threads=1, memory=None, y_mt_reference=True
    )
    assert base.ref == str(full)
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, estimate = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(cram),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
    assert status == 200 and estimate["ready"], estimate
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        str(cram),
        "--outdir",
        str(tmp_path),
        "--threads",
        "1",
    )
    assert {name.split("_")[0] for name in _names(tmp_path / "subset_Y_MT.bam")} == {
        "chrY",
        "chrM",
    }


@needs_tools("samtools", "bgzip")
def test_2270_yfull_blocks_truncated_reference_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "refs"
    genomes = library / "genomes"
    genomes.mkdir(parents=True)
    _bind_default_library(library, monkeypatch)
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    seqs = {"chrY": "A" * 3000, "chrM": "C" * 3000}
    right = _write_bgzf_fasta(
        write_fasta(tmp_path / "right.fa", seqs), genomes / "z-right.fa.gz"
    )
    cram = _subset_y_mt_cram(tmp_path, seqs, right)
    for index in range(257):
        (genomes / f"not-a-reference-{index}").touch()
    wrong = _write_bgzf_fasta(
        write_fasta(tmp_path / "wrong.fa", {**seqs, "chrY": "T" * 3000}),
        genomes / "a-wrong.fa.gz",
    )
    # The same signature can match both FASTAs; a full sort picks the wrong
    # one's bytes, so a partial scan must not confirm the earlier-created one.
    assert base_args(
        cram, ref=library, outdir=tmp_path, threads=1, memory=None
    ).ref == str(wrong)
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, estimate = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(cram),
                    "outdir": str(tmp_path),
                },
            },
        )
    assert status == 200 and not estimate["ready"], estimate
    assert any(
        d["code"] == "reference_unconfirmed"
        and d["severity"] == "error"
        and genomes.name in d["message"]
        for d in estimate["diagnostics"]
    )
    assert base_args(
        cram, ref=None, outdir=tmp_path, threads=1, memory=None, y_mt_reference=True
    ).ref == str(wrong)


@needs_tools("samtools", "bgzip")
def test_2270_y_mt_worker_accepts_unreadable_cram_sampling_dictionary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    genomes = tmp_path / "refs" / "genomes"
    genomes.mkdir(parents=True)
    seqs = {"chrY": "A" * 3000, "chrM": "C" * 3000}
    fasta = _write_bgzf_fasta(
        write_fasta(tmp_path / "source.fa", seqs), genomes / "source.fa.gz"
    )
    cram = _subset_y_mt_cram(tmp_path, seqs, fasta)
    dictionary = Path(reference_dict_path(fasta))
    real_open = Path.open

    def deny_dictionary(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == dictionary:
            raise PermissionError(f"Cannot open {path}")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_dictionary)
    selection = y_mt_reference(
        genomes.parent, read_cram_header(cram) or "", PathGuard([tmp_path]), cram=True
    )
    assert selection.reference.unconfirmed == dictionary
    assert base_args(
        cram,
        ref=genomes.parent,
        outdir=tmp_path,
        threads=1,
        memory=None,
        y_mt_reference=True,
    ).ref == str(fasta)


@needs_tools("samtools", "bgzip")
def test_2270_y_mt_uses_binary_bam_sequences_when_text_lacks_sq(tmp_path: Path) -> None:
    bam = Path(
        _sam_to_bam(
            ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chrY\tLN:20"],
            tmp_path / "binary-sq.bam",
        )
    )
    # Remove @SQ only from the BAM text, leaving the binary reference list intact.
    packed = gzip.decompress(bam.read_bytes())
    (text_length,) = struct.unpack_from("<i", packed, 4)
    text = b"@HD\tVN:1.6\tSO:coordinate\n"
    raw_bytes = (
        packed[:4] + struct.pack("<i", len(text)) + text + packed[8 + text_length :]
    )
    _bgzip_bytes(raw_bytes, bam)
    assert read_header(bam, "bam") == text.decode()
    _index_alignment(bam)

    library = tmp_path / "refs"
    library.mkdir()
    wrong = write_fasta(library / "a-wrong.fa", {"chrY": "A" * 10})
    right = write_fasta(library / "z-right.fa", {"chrY": "A" * 20})
    for fasta in (wrong, right):
        _faidx(fasta)
    assert base_args(
        bam, ref=library, outdir=tmp_path, threads=1, memory=None, y_mt_reference=True
    ).ref == str(right)
    with pytest.raises(WGSExtractError, match="chrY is 10 bp there and 20 bp") as clash:
        base_args(
            bam, ref=wrong, outdir=tmp_path, threads=1, memory=None, y_mt_reference=True
        )
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(bam),
                    "ref": str(wrong),
                    "outdir": str(tmp_path),
                },
            },
        )
    assert status == 200 and not report["ready"], report
    assert any(
        d["code"] == "reference_mismatch" and d["message"] == str(clash.value)
        for d in report["diagnostics"]
    ), report


@needs_tools("samtools")
def test_2270_y_mt_preflight_keeps_an_oversized_bam_header_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A header the bounded reader gave up on stays unavailable; preflight
    doesn't fall back to an unbounded samtools read."""
    from wgsextract_cli.server import preflight_readiness

    bam = Path(
        _sam_to_bam(
            ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chrY\tLN:20"],
            tmp_path / "large-header.bam",
        )
    )
    monkeypatch.setattr(
        preflight_readiness, "read_header", partial(read_header, limit=8)
    )
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {"region": "ymt", "input": str(bam), "outdir": str(tmp_path)},
            },
        )
    assert status == 200, report
    assert any(
        d["code"] == "alignment_header_unavailable" for d in report["diagnostics"]
    ), report


@needs_tools("samtools", "bgzip")
def test_2533_y_mt_preflight_rejects_bam_truncated_inside_text_header(
    tmp_path: Path,
) -> None:
    bam = _bgzip_bytes(
        b"BAM\x01" + struct.pack("<i", 24) + b"@HD\tVN:",
        tmp_path / "truncated.bam",
    )

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {"region": "ymt", "input": str(bam), "outdir": str(tmp_path)},
            },
        )
    assert status == 200 and not report["ready"], report
    assert any(
        d["code"] == "alignment_quickcheck_failed" and d["severity"] == "error"
        for d in report["diagnostics"]
    ), report


@needs_tools("samtools", "bgzip")
def test_2533_y_mt_preflight_reports_oversized_binary_bam_dictionary_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server import preflight_readiness

    text = b"@HD\tVN:1.6\tSO:coordinate\n"
    names = [b"chrY\0", b"chrM\0", b"other_contig_" + b"x" * 60 + b"\0"]
    dictionary = struct.pack("<i", len(names)) + b"".join(
        struct.pack("<i", len(name)) + name + struct.pack("<i", 20) for name in names
    )
    raw_bytes = b"BAM\x01" + struct.pack("<i", len(text)) + text + dictionary
    bam = _bgzip_bytes(raw_bytes, tmp_path / "binary-dictionary.bam")
    _index_alignment(bam)

    limit = 72  # Exercise the budget without writing a 64 MiB fixture.
    assert len(text) < limit < len(dictionary)
    assert read_header(bam, "bam", limit=limit) == text.decode()
    header_size = len(raw_bytes)
    assert read_header(bam, "bam", bam_sequences=True, limit=header_size) == (
        text.decode()
        + "".join(f"@SQ\tSN:{name[:-1].decode()}\tLN:20\n" for name in names)
    )
    assert read_header(bam, "bam", bam_sequences=True, limit=header_size - 1) is None
    with pytest.raises(HeaderLimit):
        read_header(
            bam, "bam", bam_sequences=True, limit=header_size - 1, raise_on_limit=True
        )

    monkeypatch.setattr(
        preflight_readiness, "read_header", partial(read_header, limit=limit)
    )
    real_run = preflight_readiness.subprocess.run

    def no_quickcheck(command: Any, *args: Any, **options: Any) -> Any:
        # Quickcheck reads the whole dictionary too, so preflight must not
        # reach it once the bounded reader has given up.
        assert "quickcheck" not in command, "quickcheck ran past the header budget"
        return real_run(command, *args, **options)

    monkeypatch.setattr(preflight_readiness.subprocess, "run", no_quickcheck)
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {"region": "ymt", "input": str(bam), "outdir": str(tmp_path)},
            },
        )
    assert status == 200, report
    assert any(
        d["code"] == "alignment_header_unavailable" for d in report["diagnostics"]
    ), report


def test_2533_read_header_reports_the_raw_bam_budget(tmp_path: Path) -> None:
    bam = tmp_path / "gzip-name.bam"
    # The gzip name has no NUL before the raw-byte budget is exhausted.
    prefix = b"\x1f\x8b\x08\x08" + bytes(6)
    bam.write_bytes(prefix + b"x" * ((1 << 20) + 128))
    with pytest.raises(HeaderLimit):
        read_header(bam, "bam", limit=72, bam_sequences=True, raise_on_limit=True)


@needs_tools("samtools")
def test_2270_y_mt_worker_logs_build_mismatch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    signature = next(
        md5 for md5, model in REFERENCE_MODELS.items() if model[0] == "hg38"
    )
    bam = _sam_to_bam(
        ["@SQ\tSN:chrY\tLN:20", f"@CO\tMD5:{signature}"], tmp_path / "hg38.bam"
    )
    library = tmp_path / "refs"
    library.mkdir()
    fasta = write_fasta(library / "hg19.fa", {"chrY": "A" * 20})
    _faidx(fasta)
    assert (
        base_args(
            bam,
            ref=library,
            outdir=tmp_path,
            threads=1,
            memory=None,
            y_mt_reference=True,
        ).ref
        is None
    )
    assert (
        "The input is hg38, but the reference library has no hg38 genome" in caplog.text
    )
    assert base_args(
        bam, ref=fasta, outdir=tmp_path, threads=1, memory=None, y_mt_reference=True
    ).ref == str(fasta)
    assert "looks like hg19, but the input is hg38; using it as given" in caplog.text
