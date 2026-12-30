"""--region lists as the variant callers read them."""

from __future__ import annotations

import csv
import hashlib
import os
import random
import shutil
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import (
    bgzip_index,
    needs_htslib,
    require_runnable,
    vcf_calls,
)
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.call import structural
from wgsextract_cli.commands.inspect import metrics, render
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.reference_evidence import ReferenceEvidence
from wgsextract_cli.core.region_selection import (
    alignment_intervals,
    region_items,
    selected_intervals,
)
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _run_region_pysam_op(
    cmd: Sequence[Any],
    *,
    samtools_expected: Path | None,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    if _matches_tool(exe, samtools_expected, path_env):
        # Intercept explicit `--no-PG` header reads only (delegate plain `view -H`).
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
        ):
            target = str_args[3]
            if not target or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(target, "rb") as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        if (
            len(str_args) == 6
            and str_args[0] == "view"
            and str_args[1:3] in (["--no-PG", "-H"], ["-H", "--no-PG"])
            and str_args[3] == "-T"
        ):
            ref_path, target = str_args[4], str_args[5]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not Path(ref_path).is_file()
            ):
                return None
            mode = "rc" if target.endswith(".cram") else "rb"
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.AlignmentFile(
                        target, mode, reference_filename=ref_path
                    ) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `samtools index <path>`
        if len(str_args) == 2 and str_args[0] == "index":
            target = str_args[1]
            if not target or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.index(target)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, bcftools_expected, path_env):
        # Intercept `--no-version -h` only (delegate plain `bcftools view -h`).
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
            and str_args[2] == "-h"
        ):
            target = str_args[3]
            if not target or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        if (len(str_args) == 4 and str_args[:3] == ["-f", "-p", "vcf"]) or (
            len(str_args) == 3 and str_args[:2] == ["-p", "vcf"]
        ):
            force = str_args[0] == "-f"
            target = str_args[-1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
                or (not force and Path(f"{target}.tbi").exists())
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_region_selection_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    samtools_expected = _resolve_pinned_tool("samtools")
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    trusted: list[Any] = []
    if _get_pysam() is not None and (
        samtools_expected or bcftools_expected or tabix_expected
    ):
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    result = _run_region_pysam_op(
                        command,
                        samtools_expected=samtools_expected,
                        bcftools_expected=bcftools_expected,
                        tabix_expected=tabix_expected,
                        path_env=env["PATH"],
                    )
                    if result is not None:
                        rc, out_text, err_text = result
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=is_text,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            err_text,
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _CompletedProcess(
                            [str(part) for part in command],
                            rc,
                            stdout=stdout_stream,
                            stderr=stderr_stream,
                            stdout_data=stdout_data,
                            stderr_data=stderr_data,
                        )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


@pytest.fixture
def linux_x86(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deferred host fixture mirroring ``tests.test_clair3.linux_x86``."""
    import platform

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


@pytest.fixture
def fake_clair3(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Deferred fixture wrapper avoiding collection-time ``pysam`` import."""
    from tests.test_clair3 import _clair3_on_path, require_bare_name_fakes

    require_bare_name_fakes()
    return _clair3_on_path(tmp_path, monkeypatch, getattr(request, "param", "2.0.5"))


@pytest.fixture
def tiny_bam(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> str:
    """Build and cache ``tiny.bam`` locally with explicit LF binary SAM writes."""
    if not get_tool_path("samtools"):
        pytest.skip("samtools not available")
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, "region-selection-tiny-bam")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_bam = cache_dir / "tiny.bam"
    cached_bai = cache_dir / "tiny.bam.bai"
    ready = cache_dir / ".ready"
    if not (ready.is_file() and cached_bam.is_file() and cached_bai.is_file()):
        with build_lock(str(cache_dir / "build.lock")):
            if not (ready.is_file() and cached_bam.is_file() and cached_bai.is_file()):
                staging = cache_dir / f".staging-{os.getpid()}"
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                try:
                    read = "A" * 100
                    qual = "I" * 100
                    sam_lines = [
                        "@HD\tVN:1.6\tSO:coordinate",
                        "@SQ\tSN:chr1\tLN:10000",
                        "@SQ\tSN:chr2\tLN:800",
                        *(
                            f"r{i}\t0\tchr1\t{pos}\t60\t100M\t*\t0\t0\t{read}\t{qual}"
                            for i, pos in enumerate(range(1, 5001, 100))
                        ),
                    ]
                    staged_bam = staging / "tiny.bam"
                    _write_lf_sam_to_bam(sam_lines, staged_bam)
                    staged_bam.replace(cached_bam)
                    Path(f"{staged_bam}.bai").replace(cached_bai)
                    tmp_ready = cache_dir / f".ready.{os.getpid()}.tmp"
                    tmp_ready.write_bytes(b"ok\n")
                    tmp_ready.replace(ready)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
    bam = tmp_path / "tiny.bam"
    shutil.copy2(cached_bam, bam)
    shutil.copy2(cached_bai, tmp_path / "tiny.bam.bai")
    return str(bam)


def _write_lf_fasta_indexed(path: Path, contigs: dict[str, str]) -> Path:
    """Write a single-line FASTA and its ``.fai`` index with explicit LF bytes."""
    fasta_chunks: list[bytes] = []
    fai_lines: list[str] = []
    offset = 0
    for name, seq in contigs.items():
        header = f">{name}\n".encode("ascii")
        seq_bytes = seq.encode("ascii")
        offset += len(header)
        fai_lines.append(f"{name}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n")
        offset += len(seq_bytes) + 1
        fasta_chunks.append(header)
        fasta_chunks.append(seq_bytes + b"\n")
    path.write_bytes(b"".join(fasta_chunks))
    Path(f"{path}.fai").write_bytes("".join(fai_lines).encode("ascii"))
    return path


def _write_lf_sam_to_bam(lines: Sequence[str], bam_path: Path) -> str:
    """Write SAM with explicit LF bytes, then sort and index with samtools."""
    sam = bam_path.with_suffix(".sam")
    sam.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    samtools = get_tool_path("samtools")
    assert samtools is not None
    run_command([samtools, "sort", "-o", str(bam_path), str(sam)])
    run_command([samtools, "index", str(bam_path)])
    return str(bam_path)


def _cached_snp_bam_sample(
    work: Path,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    read_group: str = "@RG\tID:rg\tSM:S",
    contig: str = "chr1",
) -> Namespace:
    """Build and cache ``snp_sample``'s FASTA + indexed BAM under basetemp (no CRAM)."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    rng = random.Random(7)
    ref_seq = "".join(rng.choice("ACGT") for _ in range(3000))
    sample_seq, calls = list(ref_seq), []
    for pos in (1000, 1550):
        sample_seq[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[ref_seq[pos - 1]]
        calls.append((contig, str(pos), ref_seq[pos - 1], sample_seq[pos - 1], "1/1"))

    cache_root = shared_basetemp_cache(tmp_path_factory, "region-selection-snp-bam")
    key = hashlib.sha256(f"{contig}\0{read_group}".encode()).hexdigest()[:16]
    entry = cache_root / key
    marker = entry / ".ready"
    needed = ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai")
    if not (marker.is_file() and all((entry / name).is_file() for name in needed)):
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (
                marker.is_file() and all((entry / name).is_file() for name in needed)
            ):
                staging = cache_root / f"{key}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    _write_lf_fasta_indexed(staging / "ref.fa", {contig: ref_seq})
                    lines = [
                        "@HD\tVN:1.6\tSO:unsorted",
                        f"@SQ\tSN:{contig}\tLN:3000",
                        read_group,
                    ]
                    for i, start in enumerate(range(500, 2400, 5)):
                        lines.append(
                            f"r{i}\t{16 if i % 2 else 0}\t{contig}\t{start}\t60\t100M\t*\t0\t0\t"
                            f"{''.join(sample_seq[start - 1 : start + 99])}\t{'I' * 100}\tRG:Z:rg"
                        )
                    _write_lf_sam_to_bam(lines, staging / "s.bam")
                    (staging / ".ready").write_bytes(b"ok\n")
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)

    work.mkdir(parents=True, exist_ok=True)
    for name in needed:
        shutil.copy2(entry / name, work / name)
    return Namespace(
        ref=str(work / "ref.fa"),
        bam=str(work / "s.bam"),
        cram="",
        calls=calls,
    )


def _bam_reads(path: str, region: str | None = None) -> list[str]:
    pysam = _get_pysam()
    if pysam is None:
        cmd = ["samtools", "view", path] + ([region] if region else [])
        return run_command(cmd, capture_output=True).stdout.splitlines()
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            with pysam.AlignmentFile(path, "rb") as af:
                if region is None:
                    return [rec.to_string() for rec in af]
                chrom, _, span = region.rpartition(":")
                if chrom and "-" in span:
                    start_s, end_s = span.split("-", 1)
                    if start_s.isdigit() and end_s.isdigit():
                        return [
                            rec.to_string()
                            for rec in af.fetch(
                                contig=chrom,
                                start=int(start_s) - 1,
                                stop=int(end_s),
                            )
                        ]
                return [rec.to_string() for rec in af.fetch(region=region)]
        except (OSError, ValueError):
            cmd = ["samtools", "view", path] + ([region] if region else [])
            return run_command(cmd, capture_output=True).stdout.splitlines()
        finally:
            pysam.set_verbosity(prev)


def _fast_vcf_calls(vcf: str | Path) -> list[tuple[str, ...]]:
    pysam = _get_pysam()
    if pysam is None:
        return vcf_calls(vcf)
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            with pysam.VariantFile(str(vcf)) as vf:
                if len(vf.header.samples) != 1:
                    return vcf_calls(vcf)
                sample = vf.header.samples[0]
                rows: list[tuple[str, ...]] = []
                for rec in vf:
                    alts = ",".join(rec.alts) if rec.alts else "."
                    s = rec.samples[sample]
                    alleles = s.allele_indices
                    sep = "|" if s.phased else "/"
                    gt = (
                        sep.join("." if a is None else str(a) for a in alleles)
                        if alleles
                        else "."
                    )
                    rows.append((rec.chrom, str(rec.pos), rec.ref, alts, gt))
                return rows
        except (OSError, ValueError):
            return vcf_calls(vcf)
        finally:
            pysam.set_verbosity(prev)


@needs_htslib
def test_region_bam_1250_is_indexable_in_reference_contig_order(tmp_path):
    ref = _write_lf_fasta_indexed(
        tmp_path / "ref.fa", {"chr1": "A" * 50, "chr2": "C" * 50}
    )
    bam = _write_lf_sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr2\tLN:50",
            "@SQ\tSN:chr1\tLN:50",
            "r2\t0\tchr2\t1\t60\t4M\t*\t0\t0\tCCCC\tIIII",
            "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        tmp_path / "reverse.bam",
    )
    extracted = str(tmp_path / "selected.bam")
    structural._extract_region_bam_with_reference_header(
        bam, {"chr2": [(0, 50)], "chr1": [(0, 50)]}, str(ref), extracted
    )
    run_command(["samtools", "index", extracted])
    assert [row.split("\t")[2] for row in _bam_reads(extracted)] == ["chr1", "chr2"]


@pytest.mark.parametrize(
    ("region", "interval"),
    [
        ("chr20", (0, 5000)),
        ("chr20:1,001-2,000", (1000, 2000)),
        ("chr20:4001", (4000, 4001)),
    ],
)
def test_sv_1250_preserves_single_region_coordinates(region, interval):
    lengths = {"chr20": 5000}
    assert alignment_intervals(region, lengths, lengths) == {"chr20": [interval]}


def test_sv_1250_rejects_unknown_contig():
    lengths = {"chr20": 5000}
    with pytest.raises(ValueError, match="chrX"):
        alignment_intervals("chrX:1-5", lengths, lengths)


def test_1895_rejects_grouping_that_could_hide_another_contig():
    lengths = {"chr20": 5000, "chr123": 5000}
    with pytest.raises(ValueError, match="Ambiguous"):
        selected_intervals("chr20:2,123", lengths, commas=True)


@pytest.mark.parametrize(("separator", "commas"), [(" ", False), (",", True)])
def test_long_region_list_is_not_file_name_too_long_977(separator, commas):
    # Issue #977: a region list longer than a path (as test_38's DeepVariant
    # run passes for every contig) raised "[Errno 36] File name too long".
    items = [f"chr1:{s}-{s + 9}" for s in range(1, 5001, 10)]
    region = separator.join(items)
    assert len(region) > 4096
    assert region_items(region, commas=commas) == items
    assert selected_intervals(region, {"chr1": 10_000}, commas=commas) == {
        "chr1": [(0, 5000)]
    }


def test_compare_1295_literal_evidence_regions_allow_empty_comma_items():
    assert selected_intervals(
        " chr1:1-5, ,chr1:6-10,", {"chr1": 100}, commas=True, files=False
    ) == {"chr1": [(0, 10)]}


@needs_htslib
@pytest.mark.parametrize(
    ("contig", "region", "explicit", "positions"),
    [
        ("chr1", "chr1:1000", "chr1:1000-1000", ["1000"]),
        ("chr1", "chr1:-1000", "chr1:1-1000", ["1000"]),
        ("chr1", "chr1:1,000-1,100", "chr1:1000-1100", ["1000"]),
        ("chr1", "1", "chr1:1-3000", ["1000", "1550"]),
        ("alt:1", "{alt:1}:1,000", "alt:1:1000-1000", ["1000"]),
    ],
)
def test_1895_extraction_and_variant_calling_agree_on_regions(
    tmp_path, tmp_path_factory, contig, region, explicit, positions
):
    sample = _cached_snp_bam_sample(tmp_path / "input", tmp_path_factory, contig=contig)
    extracted = tmp_path / "extracted"
    called = tmp_path / "called"
    run_wgsextract(
        "reads", "extract", "--input", sample.bam, "--ref", sample.ref,
        "--outdir", str(extracted), "--region", region,
    )  # fmt: skip
    (bam,) = extracted.glob("*.bam")
    expected_reads = _bam_reads(sample.bam, explicit)
    assert _bam_reads(str(bam)) == expected_reads

    run_wgsextract(
        "call", "small", "--input", sample.bam, "--ref", sample.ref,
        "--outdir", str(called), "--region", region, "--ploidy", "2",
        "--reference-evidence", "gvcf",
    )  # fmt: skip
    assert [pos for _, pos, *_ in _fast_vcf_calls(called / "s_snp.vcf.gz")] == positions
    evidence = ReferenceEvidence(str(called / "s_snp.indel.g.vcf.gz"))
    assert evidence.provenance is not None
    assert evidence.provenance.region == explicit


@needs_htslib
@pytest.mark.parametrize("fake_clair3", ["2.0.3"], indirect=True)
def test_1895_clair3_staging_and_calling_select_the_same_single_base(
    tmp_path, tmp_path_factory, linux_x86, fake_clair3
):
    from tests.test_clair3 import DORADO_RG, as_cram, make_model

    require_runnable("samtools", "bcftools", "tabix")
    reads = _cached_snp_bam_sample(tmp_path, tmp_path_factory, read_group=DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    cram = as_cram(reads, "3.1", tmp_path / "reads.cram")
    outdir = tmp_path / "out"
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", cram, "--ref", reads.ref,
        "--outdir", str(outdir), "--model", str(model), "-r", "chr1:1,000",
    )  # fmt: skip

    (run,) = fake_clair3.runs()
    assert run["cram_version"] == [3, 0]
    assert run["bed"] == "chr1\t999\t1000\n"
    assert _fast_vcf_calls(outdir / "reads_snp.indel.clair3.vcf.gz") == reads.calls[:1]


def test_1895_exact_and_sampled_coverage_agree_on_one_base(tiny_bam, tmp_path):
    idx_stats, *_ = metrics.parse_idxstats(str(tiny_bam))
    lengths = {stat["name"]: stat["length"] for stat in idx_stats}
    region = "1:5,000"
    assert render.run_full_coverage(
        str(tiny_bam),
        None,
        str(tmp_path / "exact.tsv"),
        region=region,
        contig_lengths=lengths,
    ) == {"1": "100.00 %"}
    assert render.run_sampled_coverage(
        str(tiny_bam), None, idx_stats, str(tmp_path / "sampled.json"), region
    ) == {"1": "~100.00 %"}


@needs_htslib
def test_1895_table_selects_contigs_only_listed_in_the_index(tmp_path):
    from tests.vcf_pipeline_helpers import fast_bgzip_index

    plain = tmp_path / "undeclared.vcf"
    plain.write_bytes(
        b"##fileformat=VCFv4.2\n"
        b"##contig=<ID=chr1,length=100>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        b"chr1\t10\t.\tA\tG\t50\tPASS\t.\n"
        b"chr2\t20\t.\tC\tT\t50\tPASS\t.\n"
    )
    vcf = fast_bgzip_index(plain) if _get_pysam() is not None else bgzip_index(plain)
    run_wgsextract(
        "vcf", "export", "--vcf-input", vcf, "--outdir", str(tmp_path),
        "--no-sqlite", "--region", "2:20",
    )  # fmt: skip
    with (tmp_path / "undeclared_variants.tsv").open(
        encoding="utf-8", newline=""
    ) as stream:
        rows = csv.DictReader(stream, delimiter="\t")
        assert [(row["pos"], row["alt"]) for row in rows] == [("20", "T")]


@pytest.mark.skipif(os.name == "nt", reason="requires a POSIX FIFO")
def test_bed_digest_accepts_fifo_timestamp_changes(tmp_path, monkeypatch):
    import io

    from wgsextract_cli.core.region_selection import bed_intervals_and_sha256

    path = tmp_path / "regions.bed"
    os.mkfifo(path)
    content = b"1\t0\t10\n"

    class ChangeTimestampOnRead(io.FileIO):
        def readinto(self, buffer):
            size = super().readinto(buffer)
            if size:
                info = path.stat()
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            return size

    monkeypatch.setattr(io, "FileIO", ChangeTimestampOnRead)
    script = "import sys\nwith open(sys.argv[1], 'wb') as output:\n    output.write(b'1\\t0\\t10\\n')\n"
    with subprocess.Popen([sys.executable, "-c", script, str(path)]) as writer:
        try:
            rows, digest = bed_intervals_and_sha256(path)
            assert writer.wait(timeout=5) == 0
        finally:
            if writer.poll() is None:
                writer.kill()
            writer.wait(timeout=5)
    assert rows == [("1", 0, 10)]
    assert digest == hashlib.sha256(content).hexdigest()


def test_bed_digest_still_rejects_regular_file_timestamp_changes(tmp_path, monkeypatch):
    import io

    from wgsextract_cli.core.region_selection import bed_intervals_and_sha256

    path = tmp_path / "regions.bed"
    path.write_bytes(b"1\t0\t10\n")

    class ChangeTimestampOnRead(io.FileIO):
        def readinto(self, buffer):
            size = super().readinto(buffer)
            if size:
                info = path.stat()
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            return size

    monkeypatch.setattr(io, "FileIO", ChangeTimestampOnRead)
    with pytest.raises(ValueError, match="changed while it was being read"):
        bed_intervals_and_sha256(path)
