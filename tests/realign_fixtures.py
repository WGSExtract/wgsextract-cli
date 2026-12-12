"""Atomic persistent fixture caches and in-process CLI helpers for realign tests."""

from __future__ import annotations

import hashlib
import inspect
import io
import logging
import os
import random
import shutil
import subprocess
from argparse import Namespace
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from functools import cache
from pathlib import Path

import psutil
import pytest

from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.htslib_helpers import sam_to_bam, write_fasta, write_read_pairs
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import (
    _CACHE as _TOOL_VERSION_CACHE,
)
from tests.tool_version_cache import (
    _REAL_GET_TOOL_VERSION,
    _platform_key,
    cached_tool_version,
    install_tool_version_cache,
)
from wgsextract_cli import api
from wgsextract_cli.api.reads import ReadsRealignParams
from wgsextract_cli.commands import realign
from wgsextract_cli.core import dependency_checks
from wgsextract_cli.core.dependencies import (
    clear_tool_caches,
    get_tool_path,
    tool_versions,
)
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

_BWA_INDEX_SUFFIXES = (".amb", ".ann", ".bwt", ".pac", ".sa")
_BWA_MEM2_INDEX_SUFFIXES = (".0123", ".amb", ".ann", ".bwt.2bit.64", ".pac")

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TESTS_DIR = Path(__file__).resolve().parent
_DEFAULT_CACHE_ROOT = _REPO_ROOT / "out" / "test-fixtures" / "realign"
RECIPE_SOURCES: tuple[Path, ...] = (
    Path(__file__).resolve(),
    (_TESTS_DIR / "htslib_helpers.py").resolve(),
    (_TESTS_DIR / "prepared_data.py").resolve(),
    (_REPO_ROOT / "pixi.lock").resolve(),
)
_SESSION_CACHE_ROOT: Path | None = None
_REALIGN_FRAG = 300
_REALIGN_PAIRS = 150


def realign_session_cache_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a per-pytest-run cache root shared across xdist workers."""
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    return base / "realign-session-baselines"


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


@cache
def _recipe_identity(sources: tuple[Path, ...]) -> bytes:
    hasher = hashlib.sha256()
    for path in sources:
        data = path.read_bytes()
        hasher.update(path.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(f"{len(data)}:".encode("ascii"))
        hasher.update(data)
        hasher.update(b"\0")
    return hasher.digest()


@cache
def _tool_identity(tool_path: str) -> bytes:
    return hashlib.sha256(Path(tool_path).read_bytes()).digest()


def _is_complete(root: Path, names: tuple[str, ...]) -> bool:
    return (root / "complete").is_file() and all(
        (root / name).is_file() for name in names
    )


def atomic_prepared_dir(
    key_parts: Sequence[bytes],
    tools: Sequence[str],
    names: tuple[str, ...],
    build: Callable[[Path], None],
    *,
    cache_root: Path | None = None,
) -> Path | None:
    """Build and publish a prepared fixture directory atomically across workers.

    Returns ``None`` when any requested tool is unavailable or resolved through
    a non-cacheable wrapper command, allowing callers to fall back cleanly.
    """
    resolved_tools: list[str] = []
    for tool in tools:
        path = get_tool_path(tool)
        if not path or not cacheable_tool(path):
            return None
        resolved_tools.append(path)

    hasher = hashlib.sha256()
    for part in key_parts:
        hasher.update(part)
        hasher.update(b"\0")
    hasher.update(_recipe_identity(RECIPE_SOURCES))
    hasher.update(inspect.getsource(build).encode("utf-8"))
    for path in resolved_tools:
        hasher.update(_tool_identity(path))
    hasher.update(repr(names).encode("utf-8"))

    base = (cache_root or _DEFAULT_CACHE_ROOT) / hasher.hexdigest()
    if _is_complete(base, names):
        return base

    base.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(base) + ".lock"):
        if _is_complete(base, names):
            return base
        # Treat any half-built target directory as absent and rebuild cleanly.
        _remove_path(base)
        staging = base.with_name(f".{base.name}.staging")
        _remove_path(staging)
        staging.mkdir(parents=True)
        try:
            build(staging)
            missing = [name for name in names if not (staging / name).is_file()]
            if missing:
                raise RuntimeError(
                    f"Prepared fixture build missing expected files: {missing}"
                )
            (staging / "complete").write_text("ok\n", encoding="utf-8")
            os.replace(staging, base)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return base


def copy_prepared_tree(
    source: Path,
    destination: Path,
    *,
    exclude: Collection[str] = ("complete",),
) -> None:
    """Copy a prepared fixture directory into a test's writable workspace."""
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if item.name in exclude:
            continue
        target = destination / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)


@cache
def realign_genome() -> str:
    rng = random.Random(5)
    return "".join(rng.choice("ACGT") for _ in range(6_000))


def _old_alignment_lines(genome: str, pairs: int = _REALIGN_PAIRS) -> list[str]:
    rng = random.Random(11)
    starts = rng.sample(range(len(genome) - _REALIGN_FRAG), pairs)
    names = [f"p{i}" for i in range(pairs)] + ["dup"]
    starts.append(starts[0])
    qual = "I" * 100
    lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:old1\tLN:{len(genome)}",
        "@RG\tID:old\tSM:OldName",
    ]
    for name, start in zip(names, starts, strict=True):
        mate = start + _REALIGN_FRAG - 100
        lines += [
            f"{name}\t99\told1\t{start + 1}\t60\t100M\t=\t{mate + 1}\t{_REALIGN_FRAG}\t"
            f"{genome[start : start + 100]}\t{qual}\tRG:Z:old",
            f"{name}\t147\told1\t{mate + 1}\t60\t100M\t=\t{start + 1}\t{-_REALIGN_FRAG}\t"
            f"{genome[mate : mate + 100]}\t{qual}\tRG:Z:old",
        ]
    return lines


def prepare_realign_sample(
    dest: Path, *, bwa_index: bool = True
) -> tuple[str, str, str, int]:
    """Copy a cached 6 kb realign reference and 151-pair input BAM into ``dest``."""
    genome = realign_genome()
    names = [
        "new/ref.fa",
        "new/ref.fa.fai",
        "old/x.bam",
        "old/x.bam.bai",
    ]
    tools = ["samtools"]
    if bwa_index:
        names.extend(f"new/ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES)
        tools.append("bwa")

    def build(root: Path) -> None:
        (root / "old").mkdir(parents=True, exist_ok=True)
        (root / "new").mkdir(parents=True, exist_ok=True)
        ref = write_fasta(root / "new" / "ref.fa", {"chr1": genome})
        sam_to_bam(_old_alignment_lines(genome), root / "old" / "x.bam")
        if bwa_index:
            run_command(["bwa", "index", str(ref)])

    cached = atomic_prepared_dir(
        [b"realign-sample-v1", b"bwa-index" if bwa_index else b"no-index"],
        tools,
        tuple(names),
        build,
    )
    if cached is not None:
        copy_prepared_tree(cached, dest)
    else:
        build(dest)
    return (
        genome,
        str(dest / "new" / "ref.fa"),
        str(dest / "old" / "x.bam"),
        _REALIGN_PAIRS + 1,
    )


def prepare_realign_clean_bam(dest: Path, *, cache_root: Path | None = None) -> Path:
    """Copy a session-cached clean BWA realigned BAM (sample ``Ann``) into ``dest``."""
    names = ("out/x_aligned.bam", "out/x_aligned.bam.bai")

    def build(root: Path) -> None:
        _, ref, source, _ = prepare_realign_sample(root, bwa_index=True)
        realign.run(
            ReadsRealignParams(
                input=source,
                ref=ref,
                outdir=str(root / "out"),
                threads=2,
                memory="100M",
                no_preflight=True,
                platform="illumina",
                sample="Ann",
                keep_fastq=True,
                aligner="bwa",
                native_aligners="off",
            )
        )

    session_root = cache_root or _SESSION_CACHE_ROOT
    cached = (
        atomic_prepared_dir(
            [b"realign-clean-ann-v1"],
            ["samtools", "bwa", "samblaster"],
            names,
            build,
            cache_root=session_root,
        )
        if session_root is not None
        else None
    )
    if cached is not None:
        copy_prepared_tree(cached, dest)
    else:
        build(dest)
    return dest / "out" / "x_aligned.bam"


def prepare_padded_alignment(dest: Path) -> tuple[str, str]:
    """Copy a cached padded BAM and BWA-indexed reference into ``dest``."""
    genome = realign_genome()
    names = (
        "new/ref.fa",
        "new/ref.fa.fai",
        *(f"new/ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES),
        "old/padded.bam",
        "old/padded.bam.bai",
    )

    def build(root: Path) -> None:
        (root / "old").mkdir(parents=True, exist_ok=True)
        (root / "new").mkdir(parents=True, exist_ok=True)
        ref = write_fasta(root / "new" / "ref.fa", {"chr1": genome})
        raw = sam_to_bam(_old_alignment_lines(genome), root / "old" / "x.bam")
        header = run_command(
            ["samtools", "view", "-H", raw], capture_output=True
        ).stdout.splitlines()
        body = run_command(
            ["samtools", "view", raw], capture_output=True
        ).stdout.splitlines()
        rng = random.Random(997)
        padding = "".join(
            rng.choices(
                "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
                k=200_000,
            )
        )
        lines = [*header]
        for row in body:
            fields = row.split("\t")
            first = int(fields[1]) & 64
            fields[3], fields[7], fields[8] = (
                ("101", "301", "300") if first else ("301", "101", "-300")
            )
            fields[9] = genome[100:200] if first else genome[300:400]
            lines.append("\t".join([*fields, f"ZZ:Z:{padding}"]))
        sam_to_bam(lines, root / "old" / "padded.bam")
        for leftover in (Path(raw), Path(raw + ".bai")):
            leftover.unlink(missing_ok=True)
        run_command(["bwa", "index", str(ref)])

    cached = atomic_prepared_dir(
        [b"realign-padded-v1"],
        ["samtools", "bwa"],
        names,
        build,
    )
    if cached is not None:
        copy_prepared_tree(cached, dest)
    else:
        build(dest)
    return str(dest / "old" / "padded.bam"), str(dest / "new" / "ref.fa")


@cache
def short_reads_genome() -> str:
    rng = random.Random(7)
    return "".join(rng.choice("ACGT") for _ in range(20_000))


def prepare_short_reads(
    dest: Path,
    *,
    bwa_index: bool = True,
    mem2_index: bool = False,
    baseline: bool = False,
    baseline_cache_root: Path | None = None,
) -> Namespace:
    """Copy cached 20 kb short reads (and optional indexes/baseline BAM) into ``dest``."""
    genome = short_reads_genome()
    need_bwa_index = bwa_index or baseline
    names = [
        "ref/ref.fa",
        "ref/ref.fa.fai",
        "reads_R1.fq",
        "reads_R2.fq",
    ]
    tools = ["samtools"]
    if need_bwa_index:
        names.extend(f"ref/ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES)
        tools.append("bwa")
    if mem2_index:
        names.extend(f"ref/ref.fa{suffix}" for suffix in _BWA_MEM2_INDEX_SUFFIXES)
        tools.append("bwa-mem2")

    def build_inputs(root: Path) -> None:
        rng = random.Random(7)
        # Advance past genome generation so start sampling matches _short_reads.
        _ = "".join(rng.choice("ACGT") for _ in range(20_000))
        (root / "ref").mkdir(parents=True, exist_ok=True)
        ref = write_fasta(root / "ref" / "ref.fa", {"chr1": genome})
        starts = rng.sample(range(0, 19_600, 50), 120)
        r1, r2 = root / "reads_R1.fq", root / "reads_R2.fq"
        write_read_pairs(genome, r1, r2, starts + starts[:20], frag=400)
        if need_bwa_index:
            run_command(["bwa", "index", str(ref)])
        if mem2_index:
            run_command(["bwa-mem2", "index", str(ref)])

    key_parts = [
        b"short-reads-v1",
        f"bwa={need_bwa_index}|mem2={mem2_index}".encode("ascii"),
    ]
    cached = atomic_prepared_dir(key_parts, tools, tuple(names), build_inputs)
    if cached is not None:
        copy_prepared_tree(cached, dest)
    else:
        build_inputs(dest)

    if baseline:
        baseline_names = (
            "baseline/reads_aligned.bam",
            "baseline/reads_aligned.bam.bai",
        )

        def build_baseline(root: Path) -> None:
            reads = prepare_short_reads(root, bwa_index=True, baseline=False)
            api.reads.align(
                api.ReadsAlignParams(
                    r1=Path(reads.r1),
                    r2=Path(reads.r2),
                    ref=Path(reads.ref),
                    outdir=root / "baseline",
                    threads=2,
                    native_aligners="off",
                )
            )

        session_root = baseline_cache_root or _SESSION_CACHE_ROOT
        cached_baseline = (
            atomic_prepared_dir(
                [b"short-reads-baseline-v1"],
                ["samtools", "bwa", "samblaster"],
                baseline_names,
                build_baseline,
                cache_root=session_root,
            )
            if session_root is not None
            else None
        )
        if cached_baseline is not None:
            copy_prepared_tree(
                cached_baseline / "baseline", dest / "baseline", exclude=()
            )
        else:
            api.reads.align(
                api.ReadsAlignParams(
                    r1=dest / "reads_R1.fq",
                    r2=dest / "reads_R2.fq",
                    ref=dest / "ref" / "ref.fa",
                    outdir=dest / "baseline",
                    threads=2,
                    native_aligners="off",
                )
            )

    return Namespace(
        genome=genome,
        ref=str(dest / "ref" / "ref.fa"),
        r1=str(dest / "reads_R1.fq"),
        r2=str(dest / "reads_R2.fq"),
        baseline=dest / "baseline" / "reads_aligned.bam" if baseline else None,
    )


def _cached_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
    """Delegate missing tools to production so the missing-tool path stays covered."""
    if not dependency_checks.get_tool_path(tool):
        return _REAL_GET_TOOL_VERSION(tool, full_banner=full_banner)
    return cached_tool_version(tool, full_banner=full_banner)


def install_realign_tool_version_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable worker-scoped tool-version caching while preserving missing-tool calls."""
    install_tool_version_cache(monkeypatch)
    monkeypatch.setattr(dependency_checks, "get_tool_version", _cached_tool_version)


@pytest.fixture
def reuse_realign_tool_versions(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Reuse fingerprinted real tool version probes and session baseline caches."""
    global _SESSION_CACHE_ROOT
    previous_root = _SESSION_CACHE_ROOT
    _SESSION_CACHE_ROOT = realign_session_cache_root(tmp_path_factory)
    start_platform = _platform_key()
    install_realign_tool_version_cache(monkeypatch)
    install_fast_samtools_collate(monkeypatch)
    try:
        yield
    finally:
        _SESSION_CACHE_ROOT = previous_root
        if _platform_key() == start_platform:
            for cmd_key, (fingerprint, version) in tool_versions.items():
                if not version.startswith("Error:"):
                    _TOOL_VERSION_CACHE[(cmd_key, fingerprint, start_platform)] = (
                        version
                    )


def run_realign_in_process(
    argv: Sequence[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    shims: Path | None = None,
    available_memory: int | None = None,
    effective_uid: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``wgsextract reads realign`` in-process for non-killed CLI checks."""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    returncode = 0
    # Detach existing handlers before main() calls configure_logging() whose
    # logging.basicConfig(force=True) closes every handler on the root logger.
    root_logger.handlers.clear()
    try:
        with monkeypatch.context() as env:
            if shims is not None:
                env.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
            if available_memory is not None:
                real_memory = psutil.virtual_memory()
                env.setattr(
                    psutil,
                    "virtual_memory",
                    lambda: real_memory._replace(available=available_memory),
                )
            if effective_uid is not None:
                env.setattr(os, "geteuid", lambda: effective_uid, raising=False)
            clear_tool_caches()
            install_realign_tool_version_cache(env)
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                try:
                    main(["reads", "realign", *argv])
                except SystemExit as exc:
                    code = exc.code
                    returncode = code if isinstance(code, int) else (1 if code else 0)
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            with suppress(Exception):
                handler.close()
        root_logger.handlers.extend(saved_handlers)
        root_logger.setLevel(saved_level)
        clear_tool_caches()
        install_realign_tool_version_cache(monkeypatch)
    return subprocess.CompletedProcess(
        ["wgsextract", "reads", "realign", *argv],
        returncode,
        stdout_buf.getvalue(),
        stderr_buf.getvalue(),
    )
