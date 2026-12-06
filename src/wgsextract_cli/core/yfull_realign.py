"""Bounded platform, read-pairing and mapper planning for T2T YFull realignment.

Shared between ``core.optional_tools`` (``deps ready``) and
``server.preflight_yfull`` (``/estimate``) so both agree with ``run_realign()``
without importing from ``wgsextract_cli.commands``.
"""

from __future__ import annotations

import os
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from os import fspath
from pathlib import Path
from typing import IO, Literal, NamedTuple

from wgsextract_cli.core import dependencies, execution_context, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.alignment.read_counts import (
    UNPAIRED_SAMPLE_LIMIT,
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
from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.process_registry import managed_process, run_captured
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    read_fai_lengths,
    reference_dict_path,
)
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.variant_files import calculate_bam_md5
from wgsextract_cli.core.y_contigs import primary_y, select_contigs

YFullMapper = Literal["bwa", "minimap2"]
_KNOWN_PLATFORMS = frozenset({"ont", "pacbio", "ultima", "illumina", "dnbseq"})
_SAMPLE_LIMIT = UNPAIRED_SAMPLE_LIMIT
_SAMPLE_MAX_BYTES = 16 << 20
_SAMPLE_TIMEOUT_S = 5.0
_MAX_INDEX_BYTES = 8 << 20
_PAIRED_PRIMARY_EXPR = "(flag & 0xc0) == 0x40 || (flag & 0xc0) == 0x80"


class _ReadSample(NamedTuple):
    records: int
    unpaired: int
    first_qname: str | None
    first_unpaired: str | None
    truncated: bool = False
    timed_out: bool = False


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
        truncated = (self.stopped_early or self.timed_out) and (
            self.records < _SAMPLE_LIMIT
        )
        return _ReadSample(
            self.records,
            self.unpaired,
            self.first_qname,
            self.first_unpaired,
            truncated,
            self.timed_out,
        )


def _drain_sample_lines(buf: bytearray, state: _SampleState) -> None:
    while state.records < _SAMPLE_LIMIT:
        nl = buf.find(b"\n")
        if nl < 0:
            break
        line = bytes(buf[: nl + 1])
        del buf[: nl + 1]
        state.add_line(line)


def _read_sample_posix(
    stdout: IO[bytes], deadline: float, max_bytes: int = _SAMPLE_MAX_BYTES
) -> _SampleState:
    if sys.platform == "win32":
        raise AssertionError("Windows pipe sampling uses _read_sample_windows")
    state = _SampleState()
    fd = stdout.fileno()
    buf = bytearray()
    try:
        with selectors.PollSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while state.records < _SAMPLE_LIMIT and state.consumed < max_bytes:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    state.timed_out = True
                    state.stopped_early = True
                    break
                chunk = os.read(fd, min(65536, max_bytes - state.consumed))
                if not chunk:
                    if buf and state.records < _SAMPLE_LIMIT:
                        state.add_line(bytes(buf))
                    break
                state.consumed += len(chunk)
                buf.extend(chunk)
                _drain_sample_lines(buf, state)
            if not state.timed_out and state.consumed >= max_bytes and buf:
                state.stopped_early = True
    except OSError:
        state.failed = True
        return state
    state.stopped_early = (
        state.stopped_early
        or state.records >= _SAMPLE_LIMIT
        or state.consumed >= max_bytes
    )
    return state


def _read_sample_windows(
    stdout: IO[bytes], deadline: float, max_bytes: int = _SAMPLE_MAX_BYTES
) -> _SampleState:
    state = _SampleState()
    lock = threading.Lock()
    cancel = threading.Event()

    def _reader() -> None:
        try:
            while not cancel.is_set():
                with lock:
                    if state.records >= _SAMPLE_LIMIT or state.consumed >= max_bytes:
                        break
                    remaining_bytes = max_bytes - state.consumed
                line = stdout.readline(remaining_bytes)
                if not line:
                    break
                with lock:
                    if cancel.is_set():
                        break
                    state.consumed += len(line)
                    incomplete = not line.endswith(b"\n")
                    if incomplete and state.consumed >= max_bytes:
                        state.stopped_early = True
                        break
                    state.add_line(line)
                    if incomplete:
                        break
            with lock:
                state.stopped_early = (
                    state.stopped_early
                    or state.records >= _SAMPLE_LIMIT
                    or state.consumed >= max_bytes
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


def _hts_env(command: Sequence[str]) -> dict[str, str] | None:
    restricted = restricted_hts_env(command, None)
    return dict(restricted) if restricted is not None else None


def _sample_y_mt_reads(
    path: Path,
    contigs: Sequence[str],
    *,
    reference: Path | None = None,
    deadline: float | None = None,
    timeout: float | None = None,
    max_bytes: int | None = None,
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
        *(["-M"] if len(contigs) > 1 else []),
        *(["-T", ref_str] if ref_str else []),
        "--",
        str(path),
        *contigs,
    ]
    effective_deadline = (
        deadline
        if deadline is not None
        else time.monotonic() + (_SAMPLE_TIMEOUT_S if timeout is None else timeout)
    )
    byte_limit = _SAMPLE_MAX_BYTES if max_bytes is None else max_bytes
    state = _SampleState()
    returncode: int | None = None
    try:
        with managed_process(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_hts_env(command),
        ) as proc:
            assert proc.stdout is not None
            reader = (
                _read_sample_windows if sys.platform == "win32" else _read_sample_posix
            )
            state = reader(proc.stdout, effective_deadline, byte_limit)
            if not (state.stopped_early or state.failed or state.timed_out):
                try:
                    returncode = proc.wait(
                        timeout=max(0.1, effective_deadline - time.monotonic())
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


def _count_paired_y_mt_reads(
    path: Path,
    contigs: Sequence[str],
    *,
    reference: Path | None,
    timeout: float,
) -> int | None:
    """Count paired primary Y/MT reads when byte-capped PacBio sampling was all single-end."""
    if timeout <= 0.05 or (path.suffix.casefold() == ".cram" and reference is None):
        return None
    samtools = dependencies.get_tool_path("samtools")
    if not samtools or "##idx##" in str(path) or not contigs:
        return None
    ref_str = str(reference) if reference is not None else None
    command = [
        *_tool_command_parts(samtools),
        "view",
        "-c",
        "-F",
        "0x900",
        *(["-M"] if len(contigs) > 1 else []),
        *(["-T", ref_str] if ref_str else []),
        "-e",
        _PAIRED_PRIMARY_EXPR,
        "--",
        str(path),
        *contigs,
    ]
    try:
        probe = run_captured(command, timeout=timeout, env=_hts_env(command))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if probe.returncode != 0:
        return None
    try:
        return int(probe.stdout.strip())
    except ValueError:
        return None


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
        probe = run_captured(command, timeout=_SAMPLE_TIMEOUT_S, env=_hts_env(command))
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
    sample_max_bytes: int | None = None,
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
    deadline = time.monotonic() + (
        _SAMPLE_TIMEOUT_S if sample_timeout is None else sample_timeout
    )
    sample = (
        _sample_y_mt_reads(
            path,
            contigs,
            reference=reference,
            deadline=deadline,
            max_bytes=sample_max_bytes,
        )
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
        if (
            pairing == "inconclusive"
            and sample.records > 0
            and sample.unpaired == sample.records
            and not sample.timed_out
            and _count_paired_y_mt_reads(
                path,
                contigs,
                reference=reference,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            == 0
        ):
            pairing = "single_end"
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


def _inspectable_index(path: Path) -> bool:
    try:
        return (
            read_scope.may_follow(path)
            and path.is_file()
            and path.stat().st_size <= _MAX_INDEX_BYTES
        )
    except OSError:
        return False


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
    fai = Path(f"{candidate}.fai")
    dict_path = Path(reference_dict_path(candidate))
    dictionary: list[dict[str, str]] = []
    if _inspectable_index(dict_path):
        try:
            with dict_path.open(encoding="utf-8") as stream:
                dictionary = header_sequences(stream.read(_MAX_INDEX_BYTES))
        except (OSError, UnicodeError):
            pass
    ref_lengths = read_fai_lengths(candidate) if _inspectable_index(fai) else {}
    if not ref_lengths:
        ref_lengths = {
            row["SN"]: int(row["LN"])
            for row in dictionary
            if "SN" in row and row.get("LN", "").isdigit()
        }
    if not ref_lengths:
        return None
    sequences = header_sequences(header)
    if sequences:
        try:
            if alignment_reference_problems(
                sequences, ref_lengths, dictionary, allow_reference_subset=False
            ):
                return None
        except (KeyError, ValueError):
            return None
    elif any(ref_lengths.get(name) != ln for name, ln in lengths.items()):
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
