"""A Y and mtDNA BAM on T2T CHM13 v2.0, as yFull asks for, from any BAM/CRAM.

An alignment already on T2T has its chrY and chrM reads extracted. Any other
has its Y (and Y-associated) and mitochondrial reads extracted, realigned to
the reference library's T2T CHM13 v2.0 with ``realign``, and the chrY and chrM
reads of that alignment kept. Reads from other build's Y that map elsewhere on
T2T (the X-transposed region, for one) are left out, as they would be from a
whole-genome T2T alignment."""

import logging
import os
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from os import fspath
from pathlib import Path
from typing import IO, Literal, NamedTuple

from wgsextract_cli.core import dependencies, execution_context, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.read_counts import (
    PairingClassification,
    UnpairedSample,
    classify_pairing,
    is_unpaired_flag,
)
from wgsextract_cli.core.alignment.sequencing import (
    platform_from_metadata,
    read_group_platforms,
)
from wgsextract_cli.core.artifact_facts import (
    IndexProbeLimit,
    assembly_of,
    header_lengths,
    index_state,
    read_header,
)
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.process_registry import managed_process, run_captured
from wgsextract_cli.core.ref_library.assets import (
    read_fai_lengths,
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import CommandResult, current_result
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import calculate_bam_md5
from wgsextract_cli.core.y_contigs import primary_y, select_contigs

from ._extract_helpers import BaseArgs, derive_output_path

# The catalog's T2T CHM13 v2.0 (install code T2Tv20), the build yFull reads.
T2T_CODE = "T2Tv20"
T2T_FASTA = "chm13v2.0.fa.gz"
SUFFIX = "_Y_MT_T2T.bam"
YFullMapper = Literal["bwa", "minimap2"]
_KNOWN_PLATFORMS = frozenset({"ont", "pacbio", "ultima", "illumina", "dnbseq"})
_SAMPLE_LIMIT = 256
_SAMPLE_MAX_BYTES = 4 << 20
_SAMPLE_TIMEOUT_S = 5.0
_MAX_INDEX_BYTES = 8 << 20


class _ReadSample(NamedTuple):
    records: int
    unpaired: int
    first_qname: str | None
    first_unpaired: str | None
    truncated: bool = False


class YFullRealignPlan(NamedTuple):
    """Platform, mapper(s) and bounded read-pairing facts for T2T realignment."""

    mapper: YFullMapper | None
    platform: str | None
    mixed_platforms: tuple[str, ...] = ()
    unpaired_example: str | None = None
    unpaired_count: int = 0
    sampled_reads: int = 0
    mappers: tuple[YFullMapper, ...] = ()
    pairing: PairingClassification | None = None


def find_t2t_reference(
    ref: PathInput | None,
    *,
    allowed: Callable[[Path], bool] | None = None,
) -> Path | None:
    """Installed T2T CHM13 v2.0 FASTA in the genomes folder of the reference
    library (``ref``'s, when it names a directory), or ``None`` when absent.
    Never returns another build."""
    may_read = allowed or read_scope.may_follow
    ref_path = Path(os.path.expanduser(fspath(ref))) if ref else None
    ref_dir = (
        ref_path
        if ref_path is not None and may_read(ref_path) and ref_path.is_dir()
        else None
    )
    libraries = [resolve_reference_library()]
    if ref_dir is not None:
        libraries.insert(0, str(ref_dir))
    folders = [Path(reference_genomes_dir(lib)) for lib in libraries]
    if ref_dir is not None:
        folders.insert(0, ref_dir)
    for folder in dict.fromkeys(folders):
        candidate = folder / T2T_FASTA
        if may_read(candidate) and candidate.is_file():
            return candidate
    return None


def t2t_reference(ref: PathInput | None) -> str:
    """The installed T2T CHM13 v2.0 FASTA: in the genomes folder of the
    reference library (--ref's, when it names one), else a UsageError."""
    fasta = find_t2t_reference(ref)
    if fasta is not None:
        return str(fasta)
    raise UsageError(
        f"--t2t realigns to T2T CHM13 v2.0 ({T2T_FASTA}), which is not installed. "
        f"Install it from Reference Data (wgsextract ref library --install "
        f"{T2T_CODE})."
    )


def _parse_primary_record(line: bytes) -> tuple[str, int] | None:
    parts = line.split(b"\t", 2)
    if len(parts) < 2:
        return None
    try:
        return parts[0].decode("utf-8", "replace"), int(parts[1])
    except ValueError:
        return None


class _SampleState:
    __slots__ = (
        "records",
        "unpaired",
        "consumed",
        "first_qname",
        "first_unpaired",
        "stopped_early",
        "timed_out",
        "failed",
    )

    def __init__(self) -> None:
        self.records = 0
        self.unpaired = 0
        self.consumed = 0
        self.first_qname: str | None = None
        self.first_unpaired: str | None = None
        self.stopped_early = False
        self.timed_out = False
        self.failed = False

    def add_line(self, line: bytes) -> None:
        parsed = _parse_primary_record(line)
        if parsed is None:
            return
        qname, flag = parsed
        self.first_qname = self.first_qname or qname
        self.records += 1
        if is_unpaired_flag(flag):
            self.unpaired += 1
            self.first_unpaired = self.first_unpaired or qname

    def to_sample(self) -> _ReadSample:
        return _ReadSample(
            self.records,
            self.unpaired,
            self.first_qname,
            self.first_unpaired,
            self.stopped_early or self.timed_out,
        )


def _drain_sample_lines(buf: bytearray, state: _SampleState) -> None:
    while state.records < _SAMPLE_LIMIT:
        nl = buf.find(b"\n")
        if nl < 0:
            break
        line = bytes(buf[: nl + 1])
        del buf[: nl + 1]
        state.add_line(line)


def _read_sample_posix(stdout: IO[bytes], deadline: float) -> _SampleState:
    if sys.platform == "win32":
        raise AssertionError("Windows pipe sampling uses _read_sample_windows")
    state = _SampleState()
    fd = stdout.fileno()
    buf = bytearray()
    try:
        with selectors.PollSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while state.records < _SAMPLE_LIMIT and state.consumed < _SAMPLE_MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    state.timed_out = True
                    state.stopped_early = True
                    break
                chunk = os.read(fd, min(65536, _SAMPLE_MAX_BYTES - state.consumed))
                if not chunk:
                    if buf and state.records < _SAMPLE_LIMIT:
                        state.add_line(bytes(buf))
                    break
                state.consumed += len(chunk)
                buf.extend(chunk)
                _drain_sample_lines(buf, state)
            if not state.timed_out and state.consumed >= _SAMPLE_MAX_BYTES and buf:
                state.stopped_early = True
    except OSError:
        state.failed = True
        return state
    state.stopped_early = (
        state.stopped_early
        or state.records >= _SAMPLE_LIMIT
        or state.consumed >= _SAMPLE_MAX_BYTES
    )
    return state


def _read_sample_windows(stdout: IO[bytes], deadline: float) -> _SampleState:
    state = _SampleState()
    lock = threading.Lock()
    cancel = threading.Event()

    def _reader() -> None:
        try:
            while not cancel.is_set():
                with lock:
                    if (
                        state.records >= _SAMPLE_LIMIT
                        or state.consumed >= _SAMPLE_MAX_BYTES
                    ):
                        break
                    remaining_bytes = _SAMPLE_MAX_BYTES - state.consumed
                line = stdout.readline(remaining_bytes)
                if not line:
                    break
                with lock:
                    if cancel.is_set():
                        break
                    state.consumed += len(line)
                    incomplete = not line.endswith(b"\n")
                    if incomplete and state.consumed >= _SAMPLE_MAX_BYTES:
                        state.stopped_early = True
                        break
                    state.add_line(line)
                    if incomplete:
                        break
            with lock:
                state.stopped_early = (
                    state.stopped_early
                    or state.records >= _SAMPLE_LIMIT
                    or state.consumed >= _SAMPLE_MAX_BYTES
                )
        except (OSError, ValueError):
            with lock:
                if not cancel.is_set():
                    state.failed = True

    thread = execution_context.context_thread(_reader, daemon=True)
    thread.start()
    thread.join(timeout=max(0.0, deadline - time.monotonic()))
    if thread.is_alive():
        cancel.set()
        with lock:
            snapshot = _SampleState()
            snapshot.records = state.records
            snapshot.unpaired = state.unpaired
            snapshot.consumed = state.consumed
            snapshot.first_qname = state.first_qname
            snapshot.first_unpaired = state.first_unpaired
            snapshot.stopped_early = True
            snapshot.timed_out = True
            return snapshot
    return state


def _sample_y_mt_reads(
    path: Path,
    contigs: Sequence[str],
    *,
    reference: Path | None = None,
    timeout: float | None = None,
) -> _ReadSample | None:
    """Bounded primary-read sample on the Y/MT contigs for preflight."""
    if path.suffix.casefold() == ".cram" and reference is None:
        return None
    samtools = dependencies.get_tool_path("samtools")
    if not samtools or "##idx##" in str(path) or not contigs:
        return None
    ref_str = str(reference) if reference is not None else None
    command = [
        *_tool_command_parts(samtools),
        "view",
        "-F",
        "0x900",
        *(["-T", ref_str] if ref_str else []),
        "--",
        str(path),
        *contigs,
    ]
    deadline = time.monotonic() + (_SAMPLE_TIMEOUT_S if timeout is None else timeout)
    state = _SampleState()
    returncode: int | None = None
    try:
        with managed_process(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            assert proc.stdout is not None
            reader = (
                _read_sample_windows if sys.platform == "win32" else _read_sample_posix
            )
            state = reader(proc.stdout, deadline)
            if not (state.stopped_early or state.failed or state.timed_out):
                try:
                    returncode = proc.wait(
                        timeout=max(0.1, deadline - time.monotonic())
                    )
                except subprocess.TimeoutExpired:
                    state.timed_out = True
                    state.stopped_early = True
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if state.failed:
        return None
    if not state.stopped_early and returncode != 0:
        return None
    return state.to_sample()


def _probe_first_qname(path: Path, *, reference: Path | None = None) -> str | None:
    """Bounded read-name probe when the alignment has no @RG PL and cannot seek."""
    if path.suffix.casefold() == ".cram" and reference is None:
        return None
    samtools = dependencies.get_tool_path("samtools")
    if not samtools or "##idx##" in str(path):
        return None
    ref_str = str(reference) if reference is not None else None
    try:
        command = [
            *_tool_command_parts(samtools),
            "head",
            "-h",
            "0",
            "-n",
            "1",
            *(["--reference", ref_str] if ref_str else []),
            "--",
            str(path),
        ]
        probe = run_captured(command, timeout=_SAMPLE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if probe.returncode != 0 or not probe.stdout:
        return None
    return probe.stdout.split("\t", 1)[0].strip() or None


def plan_yfull_realign(
    path: Path,
    header: str,
    *,
    contigs: Sequence[str] = (),
    reference: Path | None = None,
    can_sample: bool = True,
    sample_timeout: float | None = None,
) -> YFullRealignPlan:
    """Predict the mapper and read-compatibility facts that ``run_realign()``
    will choose for the extracted Y+MT BAM of ``path``."""
    platforms = read_group_platforms(header)
    if len(platforms) > 1:
        return YFullRealignPlan(
            mapper=None, platform=None, mixed_platforms=tuple(platforms)
        )
    detected = (
        platforms[0]
        if len(platforms) == 1 and platforms[0] in _KNOWN_PLATFORMS
        else None
    )
    if detected == "ont":
        return YFullRealignPlan(
            mapper="minimap2", platform="ont", mappers=("minimap2",)
        )
    if detected == "ultima":
        return YFullRealignPlan(mapper="bwa", platform="ultima", mappers=("bwa",))

    can_decode = path.suffix.casefold() != ".cram" or reference is not None
    should_sample = can_sample and can_decode and bool(contigs)
    sample = (
        _sample_y_mt_reads(path, contigs, reference=reference, timeout=sample_timeout)
        if should_sample
        else None
    )
    # Mirror core/alignment/sequencing._input_platform: read groups take
    # precedence, so an unknown @RG PL does not fall back to read-name probing.
    if not platforms:
        qname = (
            sample.first_qname
            if should_sample and sample is not None
            else (
                _probe_first_qname(path, reference=reference)
                if not should_sample and can_decode
                else None
            )
        )
        if qname:
            detected = platform_from_metadata(qname=qname)
    if detected == "ont":
        return YFullRealignPlan(
            mapper="minimap2", platform="ont", mappers=("minimap2",)
        )
    pairing = (
        classify_pairing(
            UnpairedSample(sample.records, sample.unpaired, sample.first_unpaired),
            truncated=sample.truncated,
        )
        if sample is not None
        else None
    )
    if detected == "pacbio":
        if sample is None:
            return YFullRealignPlan(
                mapper="minimap2", platform="pacbio", mappers=("minimap2",)
            )
        if pairing == "single_end":
            return YFullRealignPlan(
                mapper="minimap2",
                platform="pacbio",
                sampled_reads=sample.records,
                mappers=("minimap2",),
                pairing=pairing,
            )
        if pairing == "inconclusive" and sample.unpaired == sample.records:
            return YFullRealignPlan(
                mapper="minimap2",
                platform="pacbio",
                sampled_reads=sample.records,
                mappers=("minimap2", "bwa"),
                pairing=pairing,
            )
        return YFullRealignPlan(
            mapper="bwa",
            platform="illumina",
            unpaired_example=sample.first_unpaired,
            unpaired_count=sample.unpaired,
            sampled_reads=sample.records,
            mappers=("bwa",),
            pairing=pairing,
        )
    # Read-name-only Ultima (no @RG PL:ULTIMA) intentionally falls through to
    # Illumina here, matching commands/alignment/reads._resolve_platform()
    # (which enables Ultima defaults only for ultima.is_ultima_header(header)).
    return YFullRealignPlan(
        mapper="bwa",
        platform="illumina",
        unpaired_example=sample.first_unpaired if sample else None,
        unpaired_count=sample.unpaired if sample else 0,
        sampled_reads=sample.records if sample else 0,
        mappers=("bwa",),
        pairing=pairing,
    )


def resolve_yfull_mappers(plan: YFullRealignPlan) -> tuple[YFullMapper, ...]:
    """Resolve the mapper(s) required by ``run_realign()`` under ``--aligner auto``.

    ``run_realign()`` forces ``auto`` to ``minimap2`` for single-end PacBio
    (``commands/realignment/preparation.py:_check_long_read_options``; it never
    substitutes ``pbmm2``), and ``commands/alignment/preparation.py:_bwa_setup``
    verifies ``bwa`` via ``verify_dependencies(["bwa", "samtools"])`` before
    ``short_read_command()`` can choose ``bwa-mem2``. When a truncated PacBio
    sample is inconclusive, both mappers are required so preflight never
    enables a run that could switch mappers past the sample boundary.
    """
    if plan.mappers:
        return plan.mappers
    return (plan.mapper,) if plan.mapper else ()


def resolve_yfull_mapper(plan: YFullRealignPlan) -> YFullMapper | None:
    """Primary mapper from ``resolve_yfull_mappers(plan)``, or ``None``."""
    mappers = resolve_yfull_mappers(plan)
    return mappers[0] if mappers else None


def _cram_source_reference(
    path: Path,
    header: str,
    lengths: dict[str, int],
    ref: PathInput | None,
) -> Path | None:
    """Resolve a CRAM's local source FASTA like ``base_args()``, honoring read_scope."""
    ref_arg = os.path.expanduser(fspath(ref)) if ref else None
    if ref_arg:
        explicit = Path(ref_arg)
        if not read_scope.may_follow(explicit):
            return None
        if explicit.is_file():
            return explicit
    if not lengths:
        return None
    try:
        lib = ReferenceLibrary(
            ref_arg,
            calculate_bam_md5(path, header=header),
            skip_full_search=True,
            verify_download=False,
        )
    except (OSError, RuntimeError, ValueError):
        return None
    if not lib.fasta:
        return None
    candidate = Path(lib.fasta)
    if not read_scope.may_follow(candidate) or not candidate.is_file():
        return None
    ref_lengths = read_fai_lengths(candidate)
    if not ref_lengths or not (lengths.keys() & ref_lengths.keys()):
        return None
    if any(
        name in ref_lengths and ref_lengths[name] != ln for name, ln in lengths.items()
    ):
        return None
    return candidate


def yfull_realign_mappers(
    path: Path, *, ref: PathInput | None = None
) -> tuple[YFullMapper, ...]:
    """Mapper(s) needed when ``extract y-mt-extract --t2t`` realigns ``path``, or
    ``()`` when ``path`` is already on T2T or unreadable."""
    suffix = path.suffix.casefold()
    if suffix not in {".bam", ".cram"}:
        return ()
    kind = suffix[1:]
    header = read_cram_header(path) if kind == "cram" else read_header(path, kind)
    if not header:
        return ()
    lengths = header_lengths(header)
    if assembly_of(lengths) == "t2t":
        return ()
    contigs: list[str] = []
    if lengths and primary_y(list(lengths)) is not None:
        contigs = select_contigs(
            header, "associated", mt=True, source=str(path)
        ).contigs
    source_ref = (
        _cram_source_reference(path, header, lengths, ref) if kind == "cram" else None
    )
    can_sample = False
    if contigs and (kind != "cram" or source_ref is not None):
        try:
            index = index_state(path, kind, header, max_bytes=_MAX_INDEX_BYTES)
        except IndexProbeLimit:
            index = None
        can_sample = index is not None and index.state == "ready"
    plan = plan_yfull_realign(
        path, header, contigs=contigs, reference=source_ref, can_sample=can_sample
    )
    return resolve_yfull_mappers(plan)


def yfull_realign_mapper(
    path: Path, *, ref: PathInput | None = None
) -> YFullMapper | None:
    """Primary mapper needed when ``extract y-mt-extract --t2t`` realigns ``path``,
    or ``None`` when ``path`` is already on T2T or unreadable."""
    mappers = yfull_realign_mappers(path, ref=ref)
    return mappers[0] if mappers else None


def _realigned(reads: str, target: str, work: Path, threads: int | None) -> str:
    """Realign ``reads`` to ``target`` in ``work``; the aligned BAM. Its
    intermediate outputs stay out of this command's result."""
    from wgsextract_cli.api._specs.align import RealignParams

    from .realign import run_realign

    outdir = work / "realign"
    params = RealignParams(
        input=Path(reads),
        ref=Path(target),
        outdir=outdir,
        threads=threads,
        format="BAM",
    )
    with execution_context.bound(result=CommandResult(command="realign")):
        run_realign(params)
    aligned = sorted(outdir.glob("*_aligned.bam"))
    if not aligned:
        raise WGSExtractError("Realignment to T2T wrote no BAM.")
    return str(aligned[0])


def y_mt_t2t(
    base: BaseArgs,
    input_path: str,
    threads: int | None,
    *,
    ref: PathInput | None = None,
) -> None:
    """Write ``<input>_Y_MT_T2T.bam``: the input's chrY and chrM reads on T2T
    CHM13 v2.0, realigned there unless the input already is."""
    from .extract import _extract_regions, y_selection

    header = get_bam_header(input_path, base.cram_opt) or ""
    out_bam = derive_output_path(input_path, base.outdir, SUFFIX)
    build = build_from_chr1_length(sequence_lengths(header))
    if build == "t2t":
        logging.info(f"{Path(input_path).name} is already on T2T: extracting.")
        selection = y_selection(input_path, base, "primary", mt=True)
        contigs = selection.contigs
        _extract_regions(
            base,
            input_path,
            out_bam,
            contigs,
            contents=f"{' or '.join(contigs)} reads",
        )
        current_result().add_output(out_bam, "y_mt_t2t_bam")
        return

    target = t2t_reference(ref if ref is not None else base.ref)
    try:
        with scratch_directory(base.outdir, prefix=".yfull_") as folder:
            work = Path(folder)
            # Every Y-like contig the source has: T2T's Y covers them all.
            selection = y_selection(input_path, base, "associated", mt=True)
            reads = str(work / "Y_MT.bam")
            logging.info(
                f"Extracting {', '.join(selection.contigs)} reads to realign to T2T..."
            )
            _extract_regions(base, input_path, reads, selection.contigs, temporary=True)
            logging.info(f"Realigning the Y and MT reads to {Path(target).name}...")
            aligned = _realigned(reads, target, work, threads)
            kept = select_contigs(
                get_bam_header(aligned) or "", "primary", mt=True, source=aligned
            ).contigs
            _extract_regions(
                base._replace(cram_opt=[]),
                aligned,
                out_bam,
                kept,
                contents=f"{' or '.join(kept)} reads",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y+MT T2T extraction failed: {e}") from e
    current_result().set_reference(target, "t2t")
    current_result().add_output(out_bam, "y_mt_t2t_bam")
