import gzip
import json
import logging
import os
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from itertools import product
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.call import bcftools as bcftools_caller
from wgsextract_cli.commands.call import contig_calling
from wgsextract_cli.commands.vcf import reference_evidence
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

pytestmark = pytest.mark.usefixtures("reuse_tool_versions", "reference_memory_capacity")

_PYSAM_UNSET = object()
_PYSAM: Any = _PYSAM_UNSET
_SAMTOOLS_LOCK = threading.Lock()
_PARSER_LOCK = threading.Lock()


def _get_pysam() -> Any:
    global _PYSAM
    if _PYSAM is _PYSAM_UNSET:
        try:
            import pysam as pysam_mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM = None
        else:
            _PYSAM = pysam_mod
    return _PYSAM


def _rmtree_if_exists(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


def _session_cache_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    root = shared_basetemp_cache(tmp_path_factory, "contig-calling-session")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _build_session_dir(
    root: Path,
    name: str,
    marker: str,
    build: Callable[[Path], None],
    *,
    atomic_dir: bool = True,
) -> Path:
    slot = root / name
    sentinel = slot / marker
    if sentinel.is_file():
        return slot
    with build_lock(str(slot) + ".lock"):
        if sentinel.is_file():
            return slot
        if atomic_dir:
            staging = slot.with_name(f".{slot.name}.{os.getpid()}.staging")
            _rmtree_if_exists(staging)
            _rmtree_if_exists(slot)
            staging.mkdir(parents=True)
            try:
                build(staging)
                marker_tmp = staging / f".{marker}.{os.getpid()}.tmp"
                marker_tmp.write_bytes(b"ok\n")
                marker_tmp.replace(staging / marker)
                os.replace(staging, slot)
            except BaseException:
                _rmtree_if_exists(staging)
                raise
        else:
            _rmtree_if_exists(slot)
            slot.mkdir(parents=True)
            build(slot)
            tmp_marker = slot / f".{marker}.{os.getpid()}.tmp"
            tmp_marker.write_bytes(b"ok\n")
            tmp_marker.replace(sentinel)
    return slot


def _fast_write_fasta(path: Path, seqs: Mapping[str, str]) -> Path:
    """Write a single-line-per-contig FASTA and exact .fai index in-process."""
    path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[bytes] = []
    fai_lines: list[str] = []
    offset = 0
    for name, seq in seqs.items():
        header = f">{name}\n".encode("ascii")
        body = seq.encode("ascii") + b"\n"
        offset += len(header)
        fai_lines.append(f"{name}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n")
        offset += len(body)
        parts.append(header)
        parts.append(body)
    path.write_bytes(b"".join(parts))
    Path(f"{path}.fai").write_bytes("".join(fai_lines).encode("utf-8"))
    return path


def _sorted_sam_to_bam(lines: Iterable[str], bam_path: Path) -> str:
    """Convert already coordinate-sorted SAM lines into an indexed BAM in-process."""
    pysam_mod = _get_pysam()
    if pysam_mod is None:
        return sam_to_bam(lines, bam_path)
    sam = bam_path.with_suffix(".sam")
    sam.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    with _SAMTOOLS_LOCK:
        prev = pysam_mod.set_verbosity(0)
        try:
            with (
                pysam_mod.AlignmentFile(str(sam), "r") as src,
                pysam_mod.AlignmentFile(str(bam_path), "wb", header=src.header) as dst,
            ):
                for record in src:
                    dst.write(record)
            pysam_mod.index(str(bam_path))
        finally:
            pysam_mod.set_verbosity(prev)
    sam.unlink(missing_ok=True)
    return str(bam_path)


def _materialize_sample_dir(src_dir: Path, dst_dir: Path) -> Path:
    """Copy a cached sample workspace into a private writable directory."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        if item.name in {".ready", "complete"} or item.name.endswith(
            (".lock", ".guard", ".tmp")
        ):
            continue
        target = dst_dir / item.name
        if item.is_dir():
            _materialize_sample_dir(item, target)
            continue
        shutil.copy2(item, target)
    return dst_dir


def run_wgsextract(*argv: str) -> None:
    from tests.vcf_pipeline_helpers import cached_lazy_parser
    from wgsextract_cli.cli.parser import parse_args

    with _PARSER_LOCK:
        args, _ = parse_args(*cached_lazy_parser(), list(argv))
    args.func(args)


def _read_vcf_parts(path: str | Path) -> tuple[list[str], str]:
    headers: list[str] = []
    body: list[str] = []
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#"):
                headers.append(line.rstrip("\n"))
            else:
                body.append(line)
    return headers, "".join(body)


def _read_vcf_body(path: str | Path) -> str:
    return _read_vcf_parts(path)[1]


def _ensure_multicontig_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def _build(root: Path) -> None:
        rng = random.Random(11)
        contigs = [
            "chr20",
            "chr21",
            "empty",
            "chrX",
            "chrY",
            "chrM",
            "HLA-A*01:01:01:01",
        ]
        sequences = {contig: "".join(rng.choices("ACGT", k=1000)) for contig in contigs}
        sequences = {
            name: seq[:499] + "A" + seq[500:] for name, seq in sequences.items()
        }
        sequences = {
            name: seq[:698] + "ACGTCA" + seq[704:] for name, seq in sequences.items()
        }
        # Give chr20 100 kb so 3-worker calling groups the 6 populated contigs into
        # 3 jobs (1 large + 2 small batches) instead of 6 single-contig pipelines,
        # keeping all 3 workers active and every contig/batch path exercised.
        sequences["chr20"] += "A" * 99_000
        _fast_write_fasta(
            root / "reference.fa", {**sequences, "reference_only": "A" * 1000}
        )
        lines = ["@HD\tVN:1.6\tSO:coordinate"]
        lines += [f"@SQ\tSN:{name}\tLN:{len(sequences[name])}" for name in contigs]
        lines += ["@RG\tID:reads\tSM:sample"]
        for chrom, seq in sequences.items():
            if chrom == "empty":
                continue
            for variant, first in (("snp", 440), ("del", 650)):
                for i in range(12):
                    start = first + 4 * i
                    bases, cigar = seq[start - 1 : start + 99], "100M"
                    alt = i % 2 == 0 or chrom in {"chrX", "chrY", "chrM"}
                    if alt and variant == "snp":
                        k = 500 - start
                        bases = bases[:k] + "G" + bases[k + 1 :]
                    elif alt:
                        left = 700 - start + 1
                        cigar = f"{left}M2D{100 - left}M"
                        bases = seq[start - 1 : 700] + seq[702 : start + 101]
                    lines.append(
                        f"{chrom}_{variant}_{i}\t0\t{chrom}\t{start}\t60\t{cigar}"
                        f"\t*\t0\t0\t{bases}\t{'I' * len(bases)}\tRG:Z:reads"
                    )
        bam = _sorted_sam_to_bam(lines, root / "sample.bam")
        run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Male")

    return _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "contig calls",
        ".ready",
        _build,
    )


@pytest.fixture
def multicontig_sample(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, str]:
    template = _ensure_multicontig_template(tmp_path_factory)
    private = _materialize_sample_dir(template, tmp_path / "_input" / "contig calls")
    return str(private / "sample.bam"), str(private / "reference.fa")


def _call(
    sample: tuple[str, str], output: Path, kind: str, threads: int, *extra: str
) -> str:
    bam, ref = sample
    run_wgsextract(
        "call", "small", "--variants", kind, "--input", bam, "--ref", ref, "--ploidy", "GRCh38",
        "--threads", str(threads), "--outdir", str(output), *extra,
    )  # fmt: skip
    return str(output / f"{Path(bam).stem}_{kind}.vcf.gz")


def _contig_events(events: list[api.ProgressEvent]) -> list[tuple[str, float]]:
    contig = [event for event in events if event.stage == "contig"]
    assert all(event.fraction is not None for event in contig)
    return [(event.message, event.fraction or 0.0) for event in contig]


@needs_htslib
@pytest.mark.parametrize("kind", ["snp", "indel"])
def test_968_auto_calling_budget_keeps_calls_identical_to_explicit_override(
    multicontig_sample, tmp_path, monkeypatch, kind
):
    from tests.test_alignment_commands import _m1_core_levels
    from wgsextract_cli.core.config import settings

    _m1_core_levels(monkeypatch)
    monkeypatch.setitem(settings, "cpu_threads", "auto")
    src_dir = Path(multicontig_sample[0]).parent
    bam_name = Path(multicontig_sample[0]).name
    ref_name = Path(multicontig_sample[1]).name

    def _run_case(threads: int | None, expected: int) -> str:
        # Private copy per thread so wgsextract.sample.toml is never contended.
        private = _materialize_sample_dir(src_dir, tmp_path / f"in-{threads}")
        bam = str(private / bam_name)
        ref = str(private / ref_name)
        params = {
            "input": bam,
            "ref": ref,
            "outdir": tmp_path / str(threads),
            "threads": threads,
            "ploidy": "GRCh38",
        }
        if kind == "snp":
            result = api.call.small(api.CallSmallParams(**params))
        else:
            result = api.call.small(api.CallSmallParams(variants="indel", **params))
        assert result.provenance.params["thread_plan"]["calling"] == expected
        output = tmp_path / str(threads) / f"{Path(bam).stem}_{kind}.vcf.gz"
        return _read_vcf_body(output)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_auto = pool.submit(_run_case, None, 8)
        f_explicit = pool.submit(_run_case, 2, 2)
        calls = [f_auto.result(), f_explicit.result()]
    assert calls[0] and calls[0] == calls[1]


@needs_htslib
def test_parallel_calling_reports_each_finished_contig(
    multicontig_sample: tuple[str, str], tmp_path: Path
) -> None:
    bam, ref = multicontig_sample
    events: list[api.ProgressEvent] = []
    params = api.CallSmallParams(
        input=Path(bam), ref=Path(ref), outdir=tmp_path, threads=3,
        parallel=True, ploidy="GRCh38",
    )  # fmt: skip
    api.call.small(params, progress=events.append)
    reported = _contig_events(events)
    # The contig without reads is not called.
    names = {"chr20", "chr21", "chrX", "chrY", "chrM", "HLA-A*01:01:01:01"}
    assert {message.split(" (")[0] for message, _ in reported} == names
    assert [message.split(" (")[1] for message, _ in reported] == [
        f"{done}/6 contigs)" for done in range(1, 7)
    ]
    fractions = [fraction for _, fraction in reported]
    assert fractions == sorted(fractions) and fractions[-1] == 1.0
    assert events[-1].stage == "finish"


@needs_htslib
def test_1248_item_5_plain_crai_skips_empty_contigs(multicontig_sample, tmp_path):
    bam, ref = multicontig_sample
    cram = tmp_path / "sample.cram"
    run_command(
        ["samtools", "view", "-C", "-T", ref, "--output-fmt-option",
         "multi_seq_per_slice=0", "-o", str(cram), bam]
    )  # fmt: skip
    run_command(["samtools", "index", str(cram)])
    index = cram.with_suffix(".cram.crai")
    index.write_bytes(gzip.decompress(index.read_bytes()))

    contigs = contig_calling.populated_contigs(str(cram), ref)
    assert "chr20" in contigs
    assert "empty" not in contigs


@needs_htslib
@pytest.mark.parametrize("parallel", [None, False])
def test_more_than_one_thread_calls_contigs_in_parallel_unless_turned_off(
    multicontig_sample: tuple[str, str], tmp_path: Path, parallel: bool | None
) -> None:
    """Issue #549: a 30x genome was called in one bcftools stream while the
    M1's other cores sat idle; --no-parallel still calls it in one."""
    bam, ref = multicontig_sample
    events: list[api.ProgressEvent] = []
    params = api.CallSmallParams(
        input=Path(bam), ref=Path(ref), outdir=tmp_path, threads=3,
        parallel=parallel, ploidy="GRCh38",
    )  # fmt: skip
    api.call.small(params, progress=events.append)
    assert bool([event for event in events if event.stage == "contig"]) == (
        parallel is None
    )


@pytest.fixture(scope="module")
def _roomy_gvcf_calls() -> list[tuple[list[str], str]]:
    return []


@needs_htslib
@pytest.mark.parametrize(
    ("available_mib", "expected"),
    [(800, "with 2 workers."), (300, None)],
)
def test_short_ram_calls_fewer_contigs_at_once_with_the_same_calls(
    multicontig_sample: tuple[str, str],
    _roomy_gvcf_calls: list[tuple[list[str], str]],
    tmp_path: Path,
    ram: Callable[..., None],
    caplog: pytest.LogCaptureFixture,
    available_mib: int,
    expected: str | None,
) -> None:
    caplog.set_level(logging.INFO)
    bam, ref = multicontig_sample

    def call(name: str) -> list[str]:
        params = api.CallSmallParams(
            input=Path(bam), ref=Path(ref), outdir=tmp_path / name, threads=3,
            ploidy="GRCh38", reference_evidence="gvcf",
        )  # fmt: skip
        api.call.small(params)
        return [_read_vcf_body(path) for path in sorted(params.outdir.glob("*.vcf.gz"))]

    if not _roomy_gvcf_calls:
        _roomy_gvcf_calls.append((call("roomy"), caplog.text))
    [(roomy, roomy_log)] = _roomy_gvcf_calls
    assert "at a time instead of" not in roomy_log
    caplog.clear()
    ram(16 * 1024**3, available_mib * 1024**2)
    short = call("short")

    assert len(short) == 2 and short == roomy
    assert caplog.text.count("at a time instead of 3 to fit") == 1
    if expected:
        assert expected in caplog.text
    else:
        assert "workers." not in caplog.text


@needs_htslib
@pytest.mark.parametrize(
    ("kind", "parallel", "workers"),
    [("one sample", False, 1), ("two samples", None, 3)],
)
def test_2976_preflight_budgets_the_workers_the_gvcf_pass_starts(
    multicontig_sample: tuple[str, str],
    two_sample_deep_patches: tuple[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    parallel: bool | None,
    workers: int,
) -> None:
    """The variants are called in one stream in both cases; the gVCF has its own
    worker count, which the RAM check must cover."""
    bam, ref = multicontig_sample if kind == "one sample" else two_sample_deep_patches
    budgets: list[int] = []
    started: list[tuple[int, int]] = []
    preflight = bcftools_caller.preflight_resources
    write_gvcf = reference_evidence.write_gvcf

    def record_budget(estimate: Callable[[], Any]) -> Any:
        plan = preflight(estimate)
        assert plan is not None
        [memory] = [r for r in plan.resources if r.resource == "memory"]
        budgets.append(memory.components["callers"])
        return plan

    def record_workers(*args: Any, **kwargs: Any) -> str:
        started.append((kwargs["workers"], len(kwargs["contigs"])))
        return write_gvcf(*args, **kwargs)

    monkeypatch.setattr(bcftools_caller, "preflight_resources", record_budget)
    monkeypatch.setattr(reference_evidence, "write_gvcf", record_workers)
    api.call.small(
        api.CallSmallParams(
            input=Path(bam), ref=Path(ref), outdir=tmp_path / "out", threads=8,
            parallel=parallel, ploidy="2", reference_evidence="gvcf",
        )
    )  # fmt: skip

    [(running, contigs)] = started
    assert contigs > 1 and running == workers
    [budget] = budgets
    assert workers * 256 * 1024**2 <= budget < (workers + 1) * 256 * 1024**2


def _ensure_two_sample_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    male_template = _ensure_multicontig_template(tmp_path_factory)

    def _build(root: Path) -> None:
        src_bam = str(male_template / "sample.bam")
        out_bam = root / "two samples.bam"
        pysam_mod = _get_pysam()
        if pysam_mod is not None:
            with _SAMTOOLS_LOCK:
                prev = pysam_mod.set_verbosity(0)
                try:
                    with pysam_mod.AlignmentFile(src_bam, "rb") as src:
                        hdr = src.header.to_dict()
                        rgs = list(hdr.get("RG", []))
                        rgs.insert(0, {"ID": "b", "SM": "b"})
                        hdr["RG"] = rgs
                        with pysam_mod.AlignmentFile(
                            str(out_bam), "wb", header=hdr
                        ) as dst:
                            for rec in src:
                                dst.write(rec)
                    pysam_mod.index(str(out_bam))
                finally:
                    pysam_mod.set_verbosity(prev)
        else:
            sam = run_command(["samtools", "view", "-h", src_bam], capture_output=True)
            lines = sam.stdout.splitlines()
            lines.insert(lines.index("@RG\tID:reads\tSM:sample"), "@RG\tID:b\tSM:b")
            sam_to_bam(lines, out_bam)
        run_wgsextract(
            "library", "facts", "set", "--input", str(out_bam), "--sex", "Male"
        )

    return _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "two-samples",
        ".ready",
        _build,
    )


@needs_htslib
@pytest.mark.parametrize(
    ("parallel", "samples", "wait"),
    [
        (None, 1, "1.2 hours"),  # 3 workers: 150 minutes / 3 ** 0.7
        (False, 1, "2.5 hours"),
        (None, 2, "2.5 hours"),
    ],
)
def test_expected_wait_counts_threads_only_for_parallel_calling(
    multicontig_sample: tuple[str, str],
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    caplog: pytest.LogCaptureFixture,
    parallel: bool | None,
    samples: int,
    wait: str,
) -> None:
    """Issue #583: a 16-vCPU VM warned of a 21-minute wait for `call small`, then
    called in one bcftools stream for 2.8 hours. --no-parallel and several
    samples call in one stream, which more threads don't speed up."""
    bam, ref = multicontig_sample
    if samples > 1:
        two_tmpl = _ensure_two_sample_template(tmp_path_factory)
        private = _materialize_sample_dir(two_tmpl, tmp_path / "_input" / "two-samples")
        bam = str(private / "two samples.bam")
    params = api.CallSmallParams(
        input=Path(bam), ref=Path(ref), outdir=tmp_path, threads=3,
        parallel=parallel, ploidy="GRCh38",
    )  # fmt: skip
    api.call.small(params)
    assert f"Expected Wait is {wait} !!!" in caplog.text


@needs_htslib
def test_expected_wait_counts_workers_after_small_contigs_are_batched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue #583 review: three small contigs share one job beside a large
    one, so four threads run two workers; the wait must not count four."""
    caplog.set_level(logging.INFO)
    rng = random.Random(3)
    lengths = {"chrBig": 100_000, "chrS1": 500, "chrS2": 500, "chrS3": 500}
    seqs = {
        n: "".join(rng.choice("ACGT") for _ in range(k)) for n, k in lengths.items()
    }
    ref = _fast_write_fasta(tmp_path / "ref.fa", seqs)
    lines = ["@HD\tVN:1.6\tSO:coordinate", "@RG\tID:r\tSM:s"]
    lines[1:1] = [f"@SQ\tSN:{name}\tLN:{length}" for name, length in lengths.items()]
    for name, seq in seqs.items():
        lines += [
            f"{name}_{start}\t0\t{name}\t{start}\t60\t100M\t*\t0\t0"
            f"\t{seq[start - 1 : start + 99]}\t{'I' * 100}\tRG:Z:r"
            for start in range(1, 400, 20)
        ]
    bam = _sorted_sam_to_bam(lines, tmp_path / "batched.bam")
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Male")
    params = api.CallSmallParams(
        input=Path(bam), ref=ref, outdir=tmp_path, threads=4, ploidy="GRCh38"
    )
    api.call.small(params)
    assert "Calling 4 contigs in 2 jobs with 2 workers." in caplog.text
    # 150 minutes / 2 ** 0.7; four workers would give 56 minutes.
    assert "Expected Wait is 1.5 hours !!!" in caplog.text


def _female(sample: tuple[str, str], root: Path) -> tuple[str, str]:
    """The sample with all but two of its chrY reads dropped: a woman's few
    mismapped chrY reads (the original has equal chrY and chrX coverage)."""
    bam, ref = sample
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        out_bam = root / "female.bam"
        with _SAMTOOLS_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with (
                    pysam_mod.AlignmentFile(bam, "rb") as src,
                    pysam_mod.AlignmentFile(
                        str(out_bam), "wb", header=src.header
                    ) as dst,
                ):
                    chry_kept = 0
                    for record in src:
                        if record.reference_name == "chrY":
                            if chry_kept >= 2:
                                continue
                            chry_kept += 1
                        dst.write(record)
                pysam_mod.index(str(out_bam))
            finally:
                pysam_mod.set_verbosity(prev)
        return str(out_bam), ref
    sam = run_command(["samtools", "view", "-h", bam], capture_output=True).stdout
    lines = sam.splitlines()
    kept = [line for line in lines if line.split("\t")[2:3] != ["chrY"]]
    kept += [line for line in lines if line.split("\t")[2:3] == ["chrY"]][:2]
    return sam_to_bam(kept, root / "female.bam"), ref


@pytest.fixture(scope="module")
def _parallel_match_templates(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[tuple[str, str], tuple[Path, str, Path]]:
    male_template = _ensure_multicontig_template(tmp_path_factory)
    male_bam = str(male_template / "sample.bam")
    ref = str(male_template / "reference.fa")

    def _build(root: Path) -> None:
        female_dir = root / "female"
        female_dir.mkdir()
        female_bam, _ = _female((male_bam, ref), female_dir)
        run_wgsextract(
            "library", "facts", "set", "--input", female_bam, "--sex", "Female"
        )
        for sex, bam in (("Male", male_bam), ("Female", female_bam)):
            cram_dir = root / f"{sex.lower()}-cram"
            cram_dir.mkdir()
            cram = str(cram_dir / "sample.cram")
            run_command(["samtools", "view", "-C", "-T", ref, "-o", cram, bam])
            run_command(["samtools", "index", cram])
            run_wgsextract("library", "facts", "set", "--input", cram, "--sex", sex)

    root = _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "parallel-match-inputs",
        ".ready",
        _build,
        atomic_dir=False,
    )
    return {
        ("Male", "bam"): (male_template, "sample.bam", male_template / "reference.fa"),
        ("Female", "bam"): (
            root / "female",
            "female.bam",
            male_template / "reference.fa",
        ),
        ("Male", "cram"): (
            root / "male-cram",
            "sample.cram",
            male_template / "reference.fa",
        ),
        ("Female", "cram"): (
            root / "female-cram",
            "sample.cram",
            male_template / "reference.fa",
        ),
    }


def _private_match_input(
    entry: tuple[Path, str, Path], dest_dir: Path
) -> tuple[str, str]:
    src_dir, alignment_name, ref_path = entry
    private = _materialize_sample_dir(src_dir, dest_dir)
    private_ref = private / ref_path.name
    if not private_ref.is_file():
        shutil.copy2(ref_path, private_ref)
    ref_fai = Path(f"{ref_path}.fai")
    private_fai = Path(f"{private_ref}.fai")
    if ref_fai.is_file() and not private_fai.is_file():
        shutil.copy2(ref_fai, private_fai)
    return str(private / alignment_name), str(private_ref)


@pytest.fixture
def _parallel_match_inputs(
    tmp_path: Path,
    _parallel_match_templates: dict[tuple[str, str], tuple[Path, str, Path]],
) -> dict[tuple[str, str], tuple[str, str]]:
    class _PrivateMatchLookup(dict[tuple[str, str], tuple[str, str]]):
        def __missing__(self, key: tuple[str, str]) -> tuple[str, str]:
            sex, fmt = key
            value = _private_match_input(
                _parallel_match_templates[key],
                tmp_path / "_input" / f"{sex.lower()}-{fmt}",
            )
            self[key] = value
            return value

    return _PrivateMatchLookup()


@pytest.fixture(scope="module")
def _serial_match_baselines(
    _parallel_match_templates: dict[tuple[str, str], tuple[Path, str, Path]],
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[tuple[str, str, str], tuple[str, list[str]]]:
    root = _session_cache_root(tmp_path_factory) / "serial-match-baselines"
    root.mkdir(parents=True, exist_ok=True)
    relevant = ("#CHROM", "##contig=", "##INFO=", "##FORMAT=")

    class _BaselineLookup(dict[tuple[str, str, str], tuple[str, list[str]]]):
        def __missing__(self, key: tuple[str, str, str]) -> tuple[str, list[str]]:
            sex, kind, baq_flag = key
            slug = f"{sex}_{kind}_{baq_flag.lstrip('-')}"
            cache_file = root / f"{slug}.json"
            if not cache_file.is_file():
                with build_lock(str(cache_file) + ".lock"):
                    if not cache_file.is_file():
                        work_dir = root / f".{slug}.{os.getpid()}.work"
                        _rmtree_if_exists(work_dir)
                        try:
                            sample = _private_match_input(
                                _parallel_match_templates[(sex, "bam")],
                                work_dir / "input",
                            )
                            serial = _call(
                                sample,
                                work_dir / "out",
                                kind,
                                1,
                                baq_flag,
                            )
                            headers, body = _read_vcf_parts(serial)
                            filtered = [
                                line for line in headers if line.startswith(relevant)
                            ]
                            tmp_json = root / f".{slug}.{os.getpid()}.json.tmp"
                            tmp_json.write_bytes(
                                json.dumps({"body": body, "headers": filtered}).encode(
                                    "utf-8"
                                )
                            )
                            tmp_json.replace(cache_file)
                        finally:
                            _rmtree_if_exists(work_dir)
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            value = (payload["body"], payload["headers"])
            self[key] = value
            return value

    return _BaselineLookup()


@needs_htslib
@pytest.mark.parametrize(
    ("baq_flag", "fmt", "sex", "kind"),
    [
        # Preserve the entire original no-BAQ regression matrix. With BAQ on,
        # cover every pair of format, sex, and variant kind without repeating
        # combinations that use the same calling path.
        *product(("--no-baq",), ("bam", "cram"), ("Male", "Female"), ("snp", "indel")),
        ("--baq", "bam", "Male", "snp"),
        ("--baq", "bam", "Female", "indel"),
        ("--baq", "cram", "Female", "snp"),
        ("--baq", "cram", "Male", "indel"),
    ],
)
def test_parallel_calls_match_serial_body_and_headers(
    _parallel_match_inputs: dict[tuple[str, str], tuple[str, str]],
    _serial_match_baselines: dict[tuple[str, str, str], tuple[str, list[str]]],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    sex: str,
    kind: str,
    fmt: str,
    baq_flag: str,
) -> None:
    caplog.set_level(logging.INFO)
    bam, ref = _parallel_match_inputs[(sex, fmt)]
    key = (sex, kind, baq_flag)
    if key in _serial_match_baselines:
        serial_body, serial_headers = _serial_match_baselines[key]
        parallel = _call(
            (bam, ref), tmp_path / "parallel", kind, 3, "--parallel", baq_flag
        )
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_serial = pool.submit(_serial_match_baselines.__getitem__, key)
            f_parallel = pool.submit(
                _call,
                (bam, ref),
                tmp_path / "parallel",
                kind,
                3,
                "--parallel",
                baq_flag,
            )
            serial_body, serial_headers = f_serial.result()
            parallel = f_parallel.result()
    parallel_headers_all, parallel_body = _read_vcf_parts(parallel)
    assert serial_body == parallel_body
    assert "chr20\t" in serial_body and "HLA-A*01:01:01:01\t" in serial_body
    assert ("chrY\t" in serial_body) == (sex == "Male")
    relevant = ("#CHROM", "##contig=", "##INFO=", "##FORMAT=")
    assert serial_headers == [
        line for line in parallel_headers_all if line.startswith(relevant)
    ]
    assert Path(parallel + ".tbi").is_file()
    assert not list((tmp_path / "parallel").glob(".wgse_call_*"))


_QUAL_ALPHABET = "".join(chr(33 + q) for q in range(15, 41))


@pytest.fixture
def deep_sample(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, str]:
    """Two contigs covered by 300 reads, so bcftools subsamples their sites."""

    def _build(root: Path) -> None:
        rng = random.Random(7)
        sequences = {
            name: "".join(rng.choices("ACGT", k=1000)) for name in ("chrA", "chrB")
        }
        _fast_write_fasta(root / "reference.fa", sequences)
        lines = ["@HD\tVN:1.6\tSO:coordinate"]
        lines += [f"@SQ\tSN:{name}\tLN:1000" for name in sequences]
        for chrom, seq in sequences.items():
            alt_base = "ACGT"[("ACGT".index(seq[499]) + 1) % 4]
            for start in range(1, 701):
                bases = list(seq[start - 1 : start + 299])
                if 201 <= start <= 500 and rng.random() < 0.5:
                    bases[500 - start] = alt_base
                quals = "".join(rng.choices(_QUAL_ALPHABET, k=len(bases)))
                lines.append(
                    f"r{chrom}{start}\t0\t{chrom}\t{start}\t60\t300M\t*\t0\t0"
                    f"\t{''.join(bases)}\t{quals}"
                )
        _sorted_sam_to_bam(lines, root / "sample.bam")

    template = _build_session_dir(
        _session_cache_root(tmp_path_factory), "deep calls", ".ready", _build
    )
    private = _materialize_sample_dir(template, tmp_path / "_input" / "deep calls")
    return str(private / "sample.bam"), str(private / "reference.fa")


def _bodies(
    sample: tuple[str, str], tmp_path: Path, *, indels: bool = False
) -> list[str]:
    bam, ref = sample

    def _run_one(threads: str) -> str:
        output = str(tmp_path / f"calls-{threads}.vcf.gz")
        contig_calling.call_small_variants(
            bam, ref, output, threads=threads, region=None, profile=[],
            call_args=["--ploidy", "2", "-P", "0"], indels=indels,
            contigs=contig_calling.calling_contigs(bam, ref, threads, None, True),
        )  # fmt: skip
        return _read_vcf_body(output)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_serial = pool.submit(_run_one, "1")
        f_parallel = pool.submit(_run_one, "3")
        bodies = [f_serial.result(), f_parallel.result()]
    assert not list(tmp_path.glob(".wgse_call_*"))
    return bodies


@needs_htslib
def test_parallel_deep_calls_match_one_stream(
    deep_sample: tuple[str, str], tmp_path: Path
) -> None:
    # bcftools draws from one per-process random stream to subsample sites
    # deeper than 255 bases, so per-contig workers would change chrB (#392).
    serial, parallel = _bodies(deep_sample, tmp_path)
    assert serial == parallel
    assert "chrB\t500\t" in serial


def _deep_patches(
    root: Path, *, long_reads: bool = False, samples: int = 1
) -> tuple[str, str]:
    """Shallow contigs with het SNPs and a het deletion, two of which hold
    300-read deep patches. ``long_reads`` adds a 300-read pile at chrA 2,000
    whose last 50 reads span 50 kb, past the deep-site windows' lead-in."""
    rng = random.Random(5)
    length = 60_000 if long_reads else 30_000
    patches = {"chrA": [3_000, 25_000], "chrB": [], "chrC": [15_000]}
    if long_reads:
        patches["chrA"] = [45_000]
    sequences = {
        name: "".join(rng.choice("ACGT") for _ in range(length)) for name in patches
    }
    ref = _fast_write_fasta(root / "reference.fa", sequences)
    lines = ["@HD\tVN:1.6\tSO:coordinate"]
    lines += [f"@SQ\tSN:{name}\tLN:{length}" for name in sequences]
    lines += [f"@RG\tID:{i}\tSM:sample{i}" for i in range(samples)]
    for chrom, seq in sequences.items():
        lead_in_snps = {p - 2_000 for p in patches[chrom] if p >= 2_500}
        trailing_snps = {p + 1_500 for p in patches[chrom] if p + 1_600 < length}
        snps = {500} | lead_in_snps | trailing_snps | {p + 450 for p in patches[chrom]}
        # Focused shallow coverage over the deletion (300), chrB/general SNP
        # (500), undrawn SNPs inside each replay window's lead-in, and a
        # trailing SNP after each patch so splice emits pending records before
        # later worker records.
        reads = [(start, 100) for start in range(215, 290, 4)]
        reads += [(start, 100) for start in range(420, 505, 5)]
        for snp in sorted(lead_in_snps | trailing_snps):
            reads += [(start, 100) for start in range(snp - 80, snp + 5, 5)]
        reads += [
            (start, 300)
            for patch in patches[chrom]
            for start in range(patch, patch + 600)
        ]
        if long_reads and chrom == "chrA":
            reads += [(start, 300) for start in range(23_750, 24_050)]
            reads += [(start, 22_000) for start in range(24_000, 24_050)]
        for name, (start, size) in enumerate(sorted(reads)):
            bases = list(seq[start - 1 : start - 1 + size])
            cigar = f"{size}M"
            for snp in snps:
                if start <= snp < start + size and rng.random() < 0.5:
                    bases[snp - start] = "ACGT"[("ACGT".index(seq[snp - 1]) + 1) % 4]
            if size == 100 and 210 < start < 290 and rng.random() < 0.5:
                # Deletes the two bases after 300, before any SNP.
                left = 300 - start + 1
                bases = list(seq[start - 1 : 300] + seq[302 : start + 101])
                cigar = f"{left}M2D{100 - left}M"
            quals = (
                "I" * len(bases)
                if size > 1_000
                else "".join(rng.choices(_QUAL_ALPHABET, k=len(bases)))
            )
            lines.append(
                f"r{chrom}{name}\t0\t{chrom}\t{start}\t60\t{cigar}\t*\t0\t0"
                f"\t{''.join(bases)}\t{quals}\tRG:Z:{name % samples}"
            )
    return _sorted_sam_to_bam(lines, root / "sample.bam"), str(ref)


@pytest.fixture
def deep_patches_sample(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, str]:
    template = _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "deep patches",
        ".ready",
        lambda d: _deep_patches(d),
    )
    private = _materialize_sample_dir(template, tmp_path / "_input" / "deep patches")
    return str(private / "sample.bam"), str(private / "reference.fa")


@pytest.fixture
def two_sample_deep_patches(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, str]:
    template = _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "two-sample deep",
        ".ready",
        lambda d: _deep_patches(d, samples=2),
    )
    private = _materialize_sample_dir(template, tmp_path / "_input" / "two-sample deep")
    return str(private / "sample.bam"), str(private / "reference.fa")


@pytest.fixture
def _long_reads_deep_patches(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, str]:
    template = _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "long-reads deep",
        ".ready",
        lambda d: _deep_patches(d, long_reads=True),
    )
    private = _materialize_sample_dir(template, tmp_path / "_input" / "long-reads deep")
    return str(private / "sample.bam"), str(private / "reference.fa")


@needs_htslib
def test_parallel_replays_only_deep_windows(
    deep_patches_sample: tuple[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #392: per-contig workers changed QUAL/PL at sites deeper than 255 reads.
    caplog.set_level(logging.INFO)
    serial, parallel = _bodies(deep_patches_sample, tmp_path)
    assert serial == parallel
    assert "chrC\t15450\t" in serial and "chrB\t500\t" in serial
    # Only the stretches around chrA's and chrC's patches are recalled, not
    # the 60 kb of both contigs.
    replays = re.findall(r"Calling (\d+) deep stretches \(([\d,]+) bp\)", caplog.text)
    assert len(replays) == 1
    count, bases = replays[0]
    assert count == "3" and int(bases.replace(",", "")) < 40_000
    assert "disagreed" not in caplog.text


@needs_htslib
def test_reads_longer_than_the_lead_in_fall_back_to_whole_contigs(
    _long_reads_deep_patches: tuple[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Reads that start before a window's lead-in reach its deep patch, so the
    # window cannot reproduce which of them mpileup's read cap kept.
    caplog.set_level(logging.INFO)
    serial, parallel = _bodies(_long_reads_deep_patches, tmp_path)
    assert serial == parallel
    assert "chrA\t45450\t" in serial and "chrC\t15450\t" in serial
    assert "replaying the 2 contigs with deep sites whole" in caplog.text


@needs_htslib
@pytest.mark.parametrize("indels", [False, True])
def test_several_samples_are_called_in_one_stream(
    two_sample_deep_patches: tuple[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    indels: bool,
) -> None:
    # With several samples, indel calls draw too and gVCF bands hide deep
    # columns, so --parallel calls them serially.
    caplog.set_level(logging.INFO)
    serial, parallel = _bodies(two_sample_deep_patches, tmp_path, indels=indels)
    assert serial == parallel
    assert ("chrA\t299\t" if indels else "chrC\t15450\t") in serial
    assert "Calling serially: with several samples" in caplog.text
    assert "contigs with" not in caplog.text


@pytest.fixture
def decoy_heavy(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[str, str]:
    """A large contig, 40 small read-bearing contigs (two with 300-read deep
    patches) and 3,000 empty 1 kb decoys, like hs38DH's header."""

    def _build(root: Path) -> None:
        rng = random.Random(3)
        lengths = {"chrBig": 1_500_000}
        lengths |= {f"chrUn_{i}": 1_500 for i in range(40)}
        lengths |= {f"chrUn_{i}_decoy": 1_000 for i in range(3_000)}
        sequences = {
            name: (
                "A" * length
                if name.endswith("_decoy")
                else "".join(rng.choices("ACGT", k=min(length, 2_000)))
                + "A" * max(0, length - 2_000)
            )
            for name, length in lengths.items()
        }
        _fast_write_fasta(root / "reference.fa", sequences)
        lines = ["@HD\tVN:1.6\tSO:coordinate"]
        lines += [f"@SQ\tSN:{name}\tLN:{length}" for name, length in lengths.items()]
        lines += ["@RG\tID:reads\tSM:sample"]
        for chrom in lengths:
            if chrom.endswith("_decoy"):
                continue
            seq = sequences[chrom]
            reads = [(start, 100) for start in range(215, 290, 5)]
            reads += [(start, 100) for start in range(370, 460, 5)]
            if chrom in {"chrUn_3", "chrUn_17"}:
                reads += [(start, 300) for start in range(400, 1_000)]
            snps = {450, 950}
            for name, (start, size) in enumerate(sorted(reads)):
                bases = list(seq[start - 1 : start - 1 + size])
                cigar = f"{size}M"
                for snp in snps:
                    if start <= snp < start + size and rng.random() < 0.5:
                        bases[snp - start] = "ACGT"[
                            ("ACGT".index(seq[snp - 1]) + 1) % 4
                        ]
                if size == 100 and 210 < start < 290 and rng.random() < 0.5:
                    # Deletes the two bases after 300, before any SNP.
                    left = 300 - start + 1
                    bases = list(seq[start - 1 : 300] + seq[302 : start + 101])
                    cigar = f"{left}M2D{100 - left}M"
                quals = "".join(rng.choices(_QUAL_ALPHABET, k=len(bases)))
                lines.append(
                    f"r{chrom}_{name}\t0\t{chrom}\t{start}\t60\t{cigar}\t*\t0\t0"
                    f"\t{''.join(bases)}\t{quals}\tRG:Z:reads"
                )
        _sorted_sam_to_bam(lines, root / "sample.bam")

    template = _build_session_dir(
        _session_cache_root(tmp_path_factory), "decoy-calls", ".ready", _build
    )
    private = _materialize_sample_dir(template, tmp_path / "_input" / "decoy-calls")
    return str(private / "sample.bam"), str(private / "reference.fa")


@needs_htslib
@pytest.mark.parametrize("indels", [False, True])
def test_many_small_contigs_are_called_in_a_few_jobs(
    decoy_heavy: tuple[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    indels: bool,
) -> None:
    # PR #560 review: one pipeline per contig made an hs38DH-style header
    # (thousands of decoys) 14x slower in parallel than serially.
    caplog.set_level(logging.INFO)
    serial, parallel = _bodies(decoy_heavy, tmp_path, indels=indels)
    assert serial == parallel
    assert "chrUn_3\t" in serial and "chrUn_39\t" in serial
    jobs = re.search(r"Calling (\d+) contigs in (\d+) jobs", caplog.text)
    assert jobs and jobs.group(1) == "41" and int(jobs.group(2)) <= 20
    # chrUn_3's and chrUn_17's deep patches share jobs with other contigs; one
    # sample's indel likelihoods never subsample, so only SNPs replay them.
    assert ("deep stretches" in caplog.text) != indels


@needs_htslib
def test_parallel_deep_indel_calls_match_one_stream(
    deep_patches_sample: tuple[str, str], tmp_path: Path
) -> None:
    # One sample's indel likelihoods never subsample, so no replay is needed.
    # Each contig's deletion precedes its SNPs, where one stream used to carry
    # the previous contig's INFO/BQBZ and INFO/MQSBZ into the record (#392).
    serial, parallel = _bodies(deep_patches_sample, tmp_path, indels=True)
    assert serial == parallel
    assert [line.split("\t")[0] for line in serial.splitlines()] == [
        "chrA",
        "chrB",
        "chrC",
    ]


@needs_htslib
def test_iupac_indels_are_valid_without_changing_other_contigs(
    multicontig_sample: tuple[str, str], tmp_path: Path
) -> None:
    bam, original_ref = multicontig_sample
    sequences = {
        entry.splitlines()[0]: "".join(entry.splitlines()[1:])
        for entry in Path(original_ref).read_text(encoding="utf-8").split(">")[1:]
    }
    sequence = sequences["chr20"]
    sequences["chr20"] = sequence[:699] + "YR" + sequence[701:]
    ref = str(_fast_write_fasta(tmp_path / "iupac.fa", sequences))
    call_args = ["--ploidy", "2", "-P", "0"]

    def _run_indel(threads: str) -> tuple[str, str]:
        out = str(tmp_path / f"indels-{threads}.vcf.gz")
        contig_calling.call_small_variants(
            bam, ref, out, threads=threads, region=None,
            profile=[], call_args=call_args, indels=True,
            contigs=contig_calling.calling_contigs(bam, ref, threads, None, True),
        )  # fmt: skip
        return out, _read_vcf_body(out)

    def _run_baseline() -> str:
        baseline = str(tmp_path / "baseline.vcf.gz")
        stages = contig_calling._pipeline(
            bam, original_ref, baseline, threads="1", region_args=[],
            profile=[], call_args=call_args, indels=True,
        )  # fmt: skip
        stages[-1] = ["bcftools", "norm", "-f", original_ref, "-Oz", "-o", baseline]
        run_pipeline(stages)
        return _read_vcf_body(baseline)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(_run_indel, "1")
        f3 = pool.submit(_run_indel, "3")
        f_base = pool.submit(_run_baseline)
        _, body1 = f1.result()
        output, body3 = f3.result()
        original_body = f_base.result()

    assert body1 == body3
    body = body1
    records = [line.split("\t") for line in body.splitlines()]
    assert all(
        set(allele) <= set("ACGTN")
        for record in records
        for allele in (record[3], *record[4].split(","))
    )
    affected = [record for record in records if record[0] == "chr20"]
    assert len(affected) == 1
    assert affected[0][1:5] == ["700", ".", "CAT", "C"]

    consensus_dir = tmp_path / "consensus"
    run_wgsextract(
        "consensus", "apply", "--input", output, "--ref", ref,
        "--region", "chr20:695-710", "--haplotype", "alt",
        "--outdir", str(consensus_dir),
    )  # fmt: skip
    with gzip.open(
        next(consensus_dir.glob("*_consensus.fa.gz")), "rt", encoding="utf-8"
    ) as source:
        consensus = "".join(source.read().splitlines()[1:])
    expected = sequences["chr20"][694:699] + "C" + sequences["chr20"][702:710]
    assert consensus == expected
    assert _read_vcf_body(output) == body
    assert [line for line in body.splitlines() if not line.startswith("chr20\t")] == [
        line for line in original_body.splitlines() if not line.startswith("chr20\t")
    ]


_FAULTY_BCFTOOLS = """\
import os, sys, time

args = sys.argv[1:]
contigs = []
if "-R" in args:
    contigs = [line.split("\\t")[0] for line in open(args[args.index("-R") + 1])]
for target, action in {rules!r}.items():
    if target not in (args[:1] + contigs):
        continue
    if action == "hang":
        open({pids!r}, "w").write(str(os.getpid()))
        time.sleep(60)
    if "hang" in {rules!r}.values():
        while not os.path.exists({pids!r}):
            time.sleep(0.005)
    if "-o" in args:
        open(args[args.index("-o") + 1], "wb").write(b"partial output")
    sys.exit(f"bcftools {{target}} failed")
# Become bcftools, so that killing this process stops the real one rather than
# leaving it writing into a work directory being removed.
os.execv({real!r}, [{real!r}, *args])
"""


def _write_posix_faulty_bcftools(
    bin_dir: Path, pids: Path, real: str, rules: Mapping[str, str]
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    has_hang = "hang" in rules.values()
    rule_blocks: list[str] = []
    for target, action in rules.items():
        q_target = shlex.quote(target)
        q_pids = shlex.quote(str(pids))
        if action == "hang":
            body = f"  printf '%s' \"$$\" > {q_pids}\n  exec sleep 60\n"
        else:
            wait_line = (
                f"  while [ ! -f {q_pids} ]; do sleep 0.005; done\n" if has_hang else ""
            )
            body = (
                wait_line
                + '  if [ -n "$ofile" ]; then printf "partial output" > "$ofile"; fi\n'
                + f'  printf "bcftools %s failed\\n" {q_target} >&2\n'
                + "  exit 1\n"
            )
        rule_blocks.append(f"if matches_target {q_target}; then\n{body}fi\n")
    script = (
        "#!/bin/sh\n"
        'subcmd="$1"\n'
        'rfile=""\n'
        'ofile=""\n'
        'prev=""\n'
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "-R" ]; then rfile="$arg"; prev=""; continue; fi\n'
        '  if [ "$prev" = "-o" ]; then ofile="$arg"; prev=""; continue; fi\n'
        '  if [ "$arg" = "-R" ] || [ "$arg" = "-o" ]; then prev="$arg"; else prev=""; fi\n'
        "done\n"
        "matches_target() {\n"
        '  [ "$subcmd" = "$1" ] && return 0\n'
        '  [ -n "$rfile" ] || return 1\n'
        "  tab=$(printf '\\t')\n"
        '  while IFS="$tab" read -r chrom _rest || [ -n "$chrom" ]; do\n'
        '    [ "$chrom" = "$1" ] && return 0\n'
        '  done < "$rfile"\n'
        "  return 1\n"
        "}\n" + "".join(rule_blocks) + f'exec {shlex.quote(real)} "$@"\n'
    )
    shim = bin_dir / "bcftools"
    shim.write_bytes(script.encode("utf-8"))
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _faulty_bcftools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **rules: str
) -> Path:
    """bcftools that, for a subcommand or a contig of its -R regions, fails
    (writing "partial output" to its -o) or hangs, after writing its PID to
    the returned file; once something hangs, failures wait for it to start."""
    require_bare_name_fakes()
    real = shutil.which("bcftools")
    assert real
    pids = tmp_path / "bin" / "hanging.pid"
    if sys.platform != "win32" and Path("/bin/sh").is_file():
        _write_posix_faulty_bcftools(pids.parent, pids, real, rules)
    else:
        python_tool(pids.parent, "bcftools", _FAULTY_BCFTOOLS.format(
            rules=rules, pids=str(pids), real=real
        ))  # fmt: skip
    monkeypatch.setenv("PATH", f"{pids.parent}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    return pids


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process signalling")
def test_1746_interrupt_stops_replay_pipelines_while_waiting_for_pipe_bytes(tmp_path):
    pids = [tmp_path / f"{stage}.pid" for stage in ("source", "sink")]
    script = """
import argparse, sys
from pathlib import Path
from wgsextract_cli.cli.bootstrap import signal_handlers
from wgsextract_cli.cli.dispatch import dispatch_command
from wgsextract_cli.commands.call.contig_calling import _pump, _tee

def command(args):
    child = (
        "import os,sys,time; from pathlib import Path; "
        "p=Path(sys.argv[1]); q=p.with_suffix('.new'); "
        "q.write_text(str(os.getpid())); q.replace(p); time.sleep(60)"
    )
    source, sink = ([sys.executable, "-c", child, pid] for pid in sys.argv[1:])
    _pump(source, [[sink]], _tee, description="Deep-site replay", cancel_event=None)

with signal_handlers():
    dispatch_command(argparse.Namespace(
        func=command, command="test", outdir=str(Path(sys.argv[1]).parent)
    ), set())
"""
    stderr = tmp_path / "replay.stderr"
    with (
        stderr.open("wb") as errors,
        subprocess.Popen(
            [sys.executable, "-c", script, *pids],
            stdout=subprocess.DEVNULL,
            stderr=errors,
        ) as cli,
    ):
        try:
            deadline = time.monotonic() + 10
            while not all(p.is_file() for p in pids):
                assert time.monotonic() < deadline and cli.poll() is None, (
                    stderr.read_text(encoding="utf-8")
                )
                time.sleep(0.01)
            cli.send_signal(signal.SIGINT)
            assert cli.wait(timeout=6) == 130, stderr.read_text(encoding="utf-8")
            assert all(_gone(int(p.read_text(encoding="utf-8"))) for p in pids)
        finally:
            if cli.poll() is None:
                cli.kill()
            for path in pids:
                if path.exists() and not _gone(
                    pid := int(path.read_text(encoding="utf-8"))
                ):
                    with suppress(ProcessLookupError):
                        from wgsextract_cli.core.process_registry import safe_kill_pid

                        safe_kill_pid(pid, signal.SIGKILL)


@needs_htslib
def test_worker_failure_leaves_no_parts_or_output(
    multicontig_sample: tuple[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _faulty_bcftools(tmp_path, monkeypatch, chr21="fail")
    bam, ref = multicontig_sample
    outdir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="chr21"):
        _call((bam, ref), outdir, "snp", 3, "--parallel")
    assert list(outdir.iterdir()) == []


@needs_htslib
def test_worker_failure_stops_a_running_sibling_before_cleanup(
    multicontig_sample: tuple[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pids = _faulty_bcftools(tmp_path, monkeypatch, chr20="hang", chr21="fail")
    bam, ref = multicontig_sample
    outdir = tmp_path / "out"
    started = time.monotonic()
    with pytest.raises(WGSExtractError, match="chr21"):
        _call((bam, ref), outdir, "snp", 2, "--parallel")
    assert time.monotonic() - started < 30
    assert _gone(int(pids.read_text(encoding="utf-8")))
    assert list(outdir.iterdir()) == []


@needs_htslib
def test_concat_failure_preserves_previous_output(
    multicontig_sample: tuple[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outdir = tmp_path / "out"
    output = outdir / f"{Path(multicontig_sample[0]).stem}_indel.vcf.gz"
    outdir.mkdir()
    output.write_bytes(b"previous output")
    index = Path(str(output) + ".tbi")
    index.write_bytes(b"previous index")
    _faulty_bcftools(tmp_path, monkeypatch, concat="fail")
    with pytest.raises(WGSExtractError, match="concat"):
        _call(multicontig_sample, outdir, "indel", 3, "--parallel")
    assert output.read_bytes() == b"previous output"
    assert index.read_bytes() == b"previous index"
    assert sorted(outdir.iterdir()) == sorted([output, index])


@pytest.mark.parametrize("contents", ["-2\t1\t100\t0\t0\t0\n", "invalid\n"])
def test_unknown_cram_index_does_not_skip_any_contigs(
    contents: str, tmp_path: Path
) -> None:
    index = tmp_path / "input.cram.crai"
    with gzip.open(index, "wt", encoding="utf-8") as stream:
        stream.write(contents)
    assert contig_calling._cram_contigs(str(index), ["chr20", "chr21"]) == {
        "chr20",
        "chr21",
    }


@needs_htslib
def test_2639_split_batches_streams_compressed_parts_without_buffering(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """#2639: _split_batches must stream compressed .vcf.gz outputs per contig
    with bounded memory instead of loading the entire batch into RAM."""
    import tracemalloc

    # ~5 MiB decompressed across chr20 and chr22; chr21 intentionally empty.
    per_contig = 40_000

    def _build_batch(root: Path) -> None:
        header = (
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr20,length=1000000>\n"
            "##contig=<ID=chr21,length=1000000>\n"
            "##contig=<ID=chr22,length=1000000>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        )
        with gzip.open(root / "batch.vcf.gz", "wb", compresslevel=1) as stream:
            stream.write(header.encode("ascii"))
            for contig in ("chr20", "chr22"):
                chunk = "".join(
                    f"{contig}\t{pos}\t.\tA\tG\t50\tPASS\t"
                    "INFO=placeholder_payload_0123456789\n"
                    for pos in range(1, per_contig + 1)
                )
                stream.write(chunk.encode("ascii"))

    cached = _build_session_dir(
        _session_cache_root(tmp_path_factory),
        "split-batch-2639",
        ".ready",
        _build_batch,
    )
    batch_gz = tmp_path / "batch.vcf.gz"
    shutil.copy2(cached / "batch.vcf.gz", batch_gz)

    batches = [{"chr20": 1_000_000, "chr21": 1_000_000, "chr22": 1_000_000}]
    tracemalloc.start()
    try:
        parts = contig_calling._split_batches(
            batches, [str(batch_gz)], tmp_path / "split"
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(parts) == 3
    assert all(p.endswith(".vcf.gz") for p in parts)
    # Streaming peak must stay far below the ~5 MiB decompressed batch payload.
    assert peak_bytes < 1_000_000

    def _count(part: str) -> int:
        import subprocess
        import tempfile

        from wgsextract_cli.core.utils import popen

        with tempfile.TemporaryFile() as errors:
            with popen(
                ["bcftools", "view", "-H", part], stdout=subprocess.PIPE, stderr=errors
            ) as process:
                assert process.stdout is not None
                count = sum(1 for _line in process.stdout)
                process.stdout.close()
                status = process.wait()
                errors.seek(0)
                assert status == 0, errors.read().decode("utf-8", errors="replace")
                return count

    with ThreadPoolExecutor(max_workers=3) as pool:
        counts = list(pool.map(_count, parts))
    assert counts == [per_contig, 0, per_contig]


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor limits")
def test_pump_pipe_allocation_failure_closes_already_open_descriptors():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import errno
import os
import resource
from wgsextract_cli.commands.call.contig_calling import _pump
resource.setrlimit(resource.RLIMIT_NOFILE, (128, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
held = []
try:
    while True:
        held.append(os.open(os.devnull, os.O_RDONLY))
except OSError as error:
    assert error.errno == errno.EMFILE
for _ in range(3):
    os.close(held.pop())
try:
    _pump(["unused"], [[["unused"]]], lambda source, sinks: None, description="allocation", cancel_event=None)
except OSError as error:
    assert error.errno == errno.EMFILE
else:
    raise AssertionError("allocation unexpectedly succeeded")
free = []
try:
    while True:
        free.append(os.open(os.devnull, os.O_RDONLY))
except OSError as error:
    assert error.errno == errno.EMFILE
assert len(free) == 3, f"leaked {3 - len(free)} pipe descriptors"
""",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_pump_failed_sink_preserves_error_without_cancelling_siblings():
    shared = threading.Event()
    producer = [
        sys.executable,
        "-c",
        "import os; [os.write(1, b'x' * 65536) for _ in range(100)]",
    ]
    sink = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write('sink disk failure'); sys.exit(23)",
    ]
    with pytest.raises(WGSExtractError, match="sink disk failure"):
        contig_calling._pump(
            producer,
            [[sink]],
            contig_calling._tee,
            description="sink test",
            cancel_event=shared,
        )
    assert not shared.is_set()


def test_pump_partial_thread_start_preserves_start_error(monkeypatch):
    original = threading.Thread.start
    count = 0

    def start(thread):
        nonlocal count
        if threading.current_thread() is threading.main_thread():
            count += 1
            if count == 2:
                # The real threading API rejects restarting a completed thread.
                finished = threading.Thread(target=lambda: None)
                original(finished)
                finished.join()
                original(finished)
        return original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    shared = threading.Event()
    with pytest.raises(RuntimeError, match="threads can only be started once"):
        contig_calling._pump(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            [[[sys.executable, "-c", "pass"]]],
            contig_calling._tee,
            description="start test",
            cancel_event=shared,
        )
    assert not shared.is_set()


@pytest.mark.parametrize("phase", ["copy-einval", "close-pipe"])
def test_pump_failed_sink_wins_over_followup_io_error(phase):
    import errno

    shared = threading.Event()
    source = [sys.executable, "-c", "import time; time.sleep(60)"]
    sink = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write('sink root failure'); sys.exit(23)",
    ]

    def copy(stream, outputs):
        # EOF arrives only after the failed sink cancels the source and its
        # worker closes the parent's pipe end. Then provoke a real EINVAL.
        assert stream.read() == b""
        if phase == "close-pipe":
            outputs[0].write(b"x")  # flushed by the pump's output cleanup
            return
        try:
            os.read(stream.fileno(), -1)
        except OSError as error:
            assert error.errno == errno.EINVAL
            raise

    with pytest.raises(WGSExtractError, match="sink root failure"):
        contig_calling._pump(
            source, [[sink]], copy, description="EINVAL test", cancel_event=shared
        )
    assert not shared.is_set()


@pytest.mark.parametrize(
    "partial", ["chr1", "chr1\tbad"], ids=["missing-position", "invalid-position"]
)
def test_pump_failed_source_wins_over_splice_parse_error(partial):
    source = [
        sys.executable,
        "-c",
        f"import sys; sys.stdout.write({partial!r}); sys.stderr.write('source root failure'); sys.exit(23)",
    ]
    sink = [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
    shared = threading.Event()
    splice = contig_calling._Splice([], None, [], False)
    with pytest.raises(WGSExtractError, match="source root failure"):
        contig_calling._pump(
            source, [[sink]], splice, description="splice test", cancel_event=shared
        )
    assert not shared.is_set()
