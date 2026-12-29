"""Realign a coordinate-sorted, indexed BAM/CRAM of long reads in chunks
of its input (#431).

A whole-genome ONT realignment sorts more than its output in temporary
files and runs for days, so one pass needs about three times the output's
disk space and an interrupted run starts over. Here each chunk (a run of
genome regions of the input, about ``chunk_size`` bytes of it) is aligned
and sorted on its own, then split into the output's contig groups. Once
every chunk is done, each group is sorted across the chunks and appended to
the output (core.alignment.splice), and its pieces are deleted. Temporary
files therefore stay chunk-sized and the output is written once, beside the
groups it replaces. ``<output>.chunks/state.json`` records each finished
chunk and appended group, so a rerun resumes at the first unfinished one.

Each primary read is aligned once: a chunk reads the primary records that
start in its regions (``samtools view`` returns the reads overlapping a
region, so those starting before it are filtered out). Records of the same
position keep the input's order, so the output's records are the same as
those of a single pass; only its header lacks the sort's @PG line.
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
from collections.abc import Callable, Sequence
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from wgsextract_cli.core.alignment.minimap2_index import SavedIndex

from wgsextract_cli.core import execution_context, paths, step_identity
from wgsextract_cli.core.alignment import splice as alignment_splice
from wgsextract_cli.core.alignment._chunk_groups import (
    ChunkGroupOutput,
    chunk_group_output,
)
from wgsextract_cli.core.alignment._chunk_index import (
    bai_segments,
    crai_segments,
    crai_unplaced,
    idxstats_segments,
)
from wgsextract_cli.core.alignment.idxstats import run_idxstats
from wgsextract_cli.core.alignment.memory import ONT_BATCH_ARGS
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
    publish_alignment,
    staged_alignment_index,
)
from wgsextract_cli.core.alignment.sambamba import run_sam_index
from wgsextract_cli.core.alignment.samtools_commands import (
    alignment_index,
    samtools_sort_options,
)
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.ref_library.assets import header_sequences
from wgsextract_cli.core.remote_input import copy_range, is_url
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
    run_pipeline,
)

SCHEMA = "wgsextract.chunked-alignment/4"
_OLDER_SCHEMAS = (
    "wgsextract.chunked-alignment/1",
    "wgsextract.chunked-alignment/2",
    "wgsextract.chunked-alignment/3",
)
DEFAULT_CHUNK_SIZE = "4G"
# The output's contigs are split into about this many groups (and one of
# the unmapped reads): the largest, sorted beside the output, bounds the
# extra space assembly needs.
_OUTPUT_GROUPS = 24
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def _finished_path(workdir: Path, published: Path | None) -> Path | None:
    for name in ("assembly.bam", "assembly.cram"):
        assembly = workdir / name
        if assembly.is_file():
            return assembly
    return published if published and published.is_file() else None


def read_chunk_checkpoint(
    workdir: Path, *, restart: bool = False
) -> dict[str, Any] | None:
    """Preserve incompatible work unless the caller explicitly requests a restart."""
    path = workdir / "state.json"
    try:
        if paths.is_reparse_link(workdir.lstat()):
            return None
        info = path.lstat()
        if paths.is_reparse_link(info) or not stat.S_ISREG(info.st_mode):
            return None
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(state, dict):
        return None
    if not restart and state.get("schema") in _OLDER_SCHEMAS:
        chunks = state.get("chunks")
        merged = state.get("merged")
        count = len(chunks) if isinstance(chunks, dict) else 0
        groups = len(merged) if isinstance(merged, list) else 0
        if not count and not groups:
            return None  # Nothing finished, so nothing to lose by starting over.
        kept = ""
        if state.get("done"):
            finished = _finished_path(workdir, workdir.with_suffix(""))
            if finished:
                kept = f"The finished {finished.suffix[1:].upper()} is kept at {finished}. "
        raise WGSExtractError(
            f"This version cannot resume the older chunk format in {workdir}. Work to redo: "
            f"{count} completed chunk{'s' if count != 1 else ''}, {groups} merged output group{'s' if groups != 1 else ''}. "
            f"{kept}Finish the run with the earlier version. To discard that work and start over, "
            "use --force or --no-resume, or choose Rerun all steps in the app."
        )
    return state


def discard_chunk_workspace(output: Path, *, ignore_errors: bool = False) -> None:
    """Remove only a recognized, non-linked chunk workspace beside this output."""
    workdir = Path(f"{output}.chunks")
    state = read_chunk_checkpoint(workdir, restart=True)
    if state and state.get("schema") in (*_OLDER_SCHEMAS, SCHEMA):
        logging.info("Removing %s, left by a chunked run.", workdir)
        shutil.rmtree(workdir, ignore_errors=ignore_errors)


def _keep_finished(path: Path, reason: str) -> NoReturn:
    fmt = path.suffix[1:].upper()
    raise WGSExtractError(
        f"{reason} The finished {fmt} is kept at {path}. "
        "Choose another --outdir to keep it separate, or start over here with "
        "--force-step align, --force or --no-resume."
    )


def _keep_unverified(path: Path, state: dict[str, Any] | None) -> NoReturn:
    fmt = path.suffix[1:].upper()
    why = (
        "Its checkpoint is from an earlier version that saved only the file's size, "
        "which another file can match."
        if state and "publication" not in state
        else "Its checkpoint has no usable record of the file's contents."
    )
    raise WGSExtractError(
        f"Found a {fmt} at {path}, but cannot confirm that the interrupted run wrote it. "
        f"{why} The {fmt} was left unchanged. To keep it, choose another --outdir. "
        "To realign from the start and replace it, rerun the same command with "
        "--force-step align (--force or --no-resume also work)."
    )


def preserve_finished_chunks(
    workdir: Path,
    state: dict[str, Any] | None,
    *,
    published: Path | None = None,
    unverifiable: bool = False,
) -> None:
    """A different mapper or a one-pass plan must not erase partial results."""
    # Assembly finishes before indexing and publication. A failed index
    # leaves the only copy of the completed alignment inside this folder.
    if not state:
        if published and published.is_file():
            _keep_unverified(published, state)
    elif state.get("done"):
        if finished := _finished_path(workdir, published):
            # Restoring the settings cannot resume a checkpoint without an identity.
            if unverifiable or "publication" not in state:
                _keep_unverified(finished, state)
            _keep_finished(
                finished,
                "Cannot resume the completed chunks: the input, reference, tools or "
                "settings changed. Restore the original files, tools and settings to resume.",
            )
    elif state.get("chunks"):
        raise WGSExtractError(
            f"Cannot resume the completed chunks in {workdir} "
            "with the current input, tools or settings. To resume, restore the original "
            "input, reference, minimap2 and samtools versions, and settings. A URL without "
            "an ETag or Last-Modified header cannot be resumed. To discard the chunks "
            "and start over, use --force-step align, --force or --no-resume."
        )


def parse_size(text: str) -> int:
    """Bytes of a size such as 4G, 500M or 1048576 (0 turns chunking off)."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*", text, re.I)
    if not match:
        raise UsageError(f"Invalid size {text!r}: use a number with K, M, G or T.")
    return int(float(match.group(1)) * _UNITS[match.group(2).upper()])


@dataclass(frozen=True)
class Region:
    """A stretch of a contig (1-based, inclusive), or ``*``, the unplaced
    unmapped reads."""

    contig: str
    start: int = 1
    end: int = 0

    def __str__(self) -> str:
        return "*" if self.contig == "*" else f"{self.contig}:{self.start}-{self.end}"

    def bed(self) -> str:
        return f"{self.contig}\t{self.start - 1}\t{self.end}\n"


Chunk = tuple[Region, ...]
# samtools filter expression for the unplaced reads.
_UNPLACED = 'rname=="*"'


def _idxstats_unplaced(path: str, threads: str) -> int:
    """The alignment's unplaced reads, as samtools idxstats counts them."""
    return sum(
        row.unmapped for row in run_idxstats(path, threads=threads) if row.name == "*"
    )


def chunk_filter(chunk: Chunk) -> list[str]:
    """samtools view options dropping the reads that start before the chunk:
    only its first region can start inside a contig."""
    first = chunk[0]
    if first.start <= 1:
        return []
    return ["-e", f'rname!="{first.contig}" || pos>={first.start}']


def describe(chunk: Chunk) -> str:
    shown = [str(region) for region in chunk]
    return ", ".join(shown[:3]) + (
        f" and {len(shown) - 3} more" if len(shown) > 3 else ""
    )


@dataclass
class ChunkPlan:
    """An input's chunks, each one's estimated bytes of the input, and each
    contig's (``*``: the unplaced reads')."""

    chunks: list[Chunk]
    sizes: list[int]
    contigs: dict[str, int]


def plan_chunks(
    path: str,
    header: str,
    chunk_bytes: int,
    *,
    index: str | None = None,
    input_bytes: int | None = None,
) -> ChunkPlan | None:
    """The input's chunks of about ``chunk_bytes`` each, in its order; None
    when it can't be read by region (not coordinate-sorted or not indexed).
    The unplaced reads are a chunk of their own."""
    index = index or alignment_index(path)
    if index is None or "SO:coordinate" not in (header.splitlines() or [""])[0]:
        return None
    sequences = header_sequences(header)
    names = [sequence["SN"] for sequence in sequences]
    lengths = {sequence["SN"]: int(sequence["LN"]) for sequence in sequences}
    if index.endswith(".crai"):
        planned = crai_segments(index, names)
        if planned is None:
            logging.warning(
                "%s says it is coordinate-sorted, but its index lists slices "
                "out of order.",
                path,
            )
            return None
        segments, unmapped = planned
    elif index.endswith(".bai"):
        segments, unmapped = bai_segments(
            index, names, input_bytes or os.path.getsize(path)
        )
    else:
        segments, unmapped = idxstats_segments(
            f"{path}##idx##{index}", input_bytes or os.path.getsize(path)
        )
    plan = ChunkPlan([], [], {})
    current: list[Region] = []
    size = 0

    def close(region: Region | None = None) -> None:
        nonlocal current, size
        if region is not None:
            current.append(region)
        if current:
            plan.chunks.append(tuple(current))
            plan.sizes.append(size)
        current, size = [], 0

    for name in names:
        if name not in segments:
            continue  # No reads: nothing to align.
        plan.contigs[name] = sum(bytes_ for _, bytes_ in segments[name])
        if size >= chunk_bytes:
            close()
        start = 1
        for position, bytes_ in sorted(segments[name]):
            if size >= chunk_bytes and position > start:
                close(Region(name, start, position - 1))
                start = position
            size += bytes_
        current.append(Region(name, start, lengths[name]))
    close()
    if unmapped:
        plan.contigs["*"] = unmapped
        size = unmapped
        close(Region("*"))
    return plan


def contigs(reference: str) -> list[tuple[str, int]]:
    """The reference's contigs and their lengths: from its .fai, or read
    from the FASTA (samtools dict) without writing beside it."""
    fai = Path(reference + ".fai")
    if fai.is_file():
        rows = [
            line.split("\t") for line in fai.read_text(encoding="utf-8").splitlines()
        ]
        return [(row[0], int(row[1])) for row in rows if len(row) > 1]
    found = []
    text = run_command(["samtools", "dict", reference], capture_output=True).stdout
    for sequence in header_sequences(text):
        found.append((sequence["SN"], int(sequence["LN"])))
    return found


def output_groups(contigs: Sequence[tuple[str, int]]) -> list[Chunk]:
    """The output's contigs (its reference's, in order) in about
    _OUTPUT_GROUPS consecutive groups of similar length, then the unmapped
    reads as a group of their own."""
    target = sum(length for _, length in contigs) / _OUTPUT_GROUPS
    groups: list[list[Region]] = [[]]
    size = 0
    for name, length in contigs:
        if size >= target:
            groups.append([])
            size = 0
        groups[-1].append(Region(name, 1, length))
        size += length
    return [tuple(group) for group in groups] + [(Region("*"),)]


def chunked_disk(
    output_bytes: int,
    group_bytes: int,
    group_spill: Callable[[float], int],
    chunk_spill_bytes: int,
    plan: ChunkPlan,
    reference: Sequence[tuple[str, int]],
) -> tuple[int, int]:
    """Peak bytes on the output and scratch volumes, respectively."""
    aligning, assembling = chunked_disk_phases(
        output_bytes, group_bytes, group_spill, chunk_spill_bytes, plan, reference
    )
    return max(aligning[0], assembling[0]), max(aligning[1], assembling[1])


def private_index_bytes(bases: int) -> int:
    """Largest supported long-read MMI, rounded up from hs38 ONT."""
    return math.ceil(2.4 * bases)


def chunked_disk_phases(
    output_bytes: int,
    group_bytes: int,
    group_spill: Callable[[float], int],
    chunk_spill_bytes: int,
    plan: ChunkPlan,
    reference: Sequence[tuple[str, int]],
    *,
    saved_index: bool = False,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """Output and scratch bytes while mapping chunks and while assembling.

    ``output_bytes`` is the final alignment and ``group_bytes`` the same
    records as the work directory's level-1 BAM groups. Mapping keeps the
    groups and minimap2 index. Assembly sorts one group at a time into the
    final format beside the rest: it peaks merging the first group, with
    every group still on disk, or appending the last, with the whole output.
    The scratch is one chunk's or one group's sort: ``group_spill`` gives
    the sort spill of a group holding a share of the input. #2898: the sort's
    merge allowance doesn't shrink with the group, so scaling the whole
    input's spill by the share under-reserved the largest group.

    A group's share of the output is its contigs' share of the input when
    the input names the reference's contigs. Otherwise (``1`` realigned to
    ``chr1``, say) it is its share of the reference's length, and at least
    twice the average group's."""
    total = max(1, sum(plan.contigs.values()))
    groups = output_groups(reference)
    names = {name for name, _ in reference} | {"*"}
    if set(plan.contigs) <= names:
        share = max(
            sum(plan.contigs.get(region.contig, 0) for region in group) / total
            for group in groups
        )
    else:
        length = max(1, sum(size for _, size in reference))
        share = max(
            2 / _OUTPUT_GROUPS,
            plan.contigs.get("*", 0) / total,
            *(
                sum(r.end for r in group if r.contig != "*") / length
                for group in groups
            ),
        )
    bases = 0 if saved_index else sum(length for _, length in reference)
    assembling = max(
        group_bytes + output_bytes * share,
        output_bytes + max(output_bytes, group_bytes) * share,
    )
    return (
        (group_bytes + private_index_bytes(bases), chunk_spill_bytes),
        (math.ceil(assembling), group_spill(share)),
    )


def _local_file_identity(raw_path: str) -> dict[str, Any] | None:
    """Fast local file identity for chunked-resume keys without cloud recall.

    Returns ``None`` for remote URLs or absent/non-regular paths. Online-only
    placeholders record stat metadata only so they are never opened.
    """
    if not raw_path or is_url(raw_path):
        return None
    path = Path(raw_path)
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if paths.is_cloud_offline(info):
        return {
            "online_only": True,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
            "device": info.st_dev,
            "inode": info.st_ino,
        }
    try:
        identity = step_identity.file_identity(path)
    except (step_identity.NotARegularFile, OSError):
        return None
    if identity["digest"]["strength"] == "full":
        return {
            "size": identity["size"],
            "fingerprint": identity["fingerprint"],
            "digest": identity["digest"],
        }
    # Large files (> FULL_DIGEST_LIMIT) use sampled blocks rather than a full
    # SHA-256; include stat identity too so in-place or mtime-preserving edits
    # invalidate stale chunks without reading a whole-genome file end-to-end.
    return {
        **identity,
        "device": info.st_dev,
        "inode": info.st_ino,
        "ctime_ns": info.st_ctime_ns,
    }


def _decode_reference_paths(decode: Sequence[str]) -> list[str]:
    """Reference paths carried in samtools decode options (``-T`` / ``--reference``)."""
    found: list[str] = []
    take_next = False
    for arg in decode:
        if take_next:
            found.append(arg)
            take_next = False
        elif arg in ("-T", "--reference"):
            take_next = True
        elif arg.startswith("--reference="):
            found.append(arg.removeprefix("--reference="))
        elif arg.startswith("-T") and len(arg) > 2:
            found.append(arg[2:])
    return found


@dataclass
class ChunkedAlignment:
    """A chunked long-read alignment of ``input`` into ``output``.

    ``mapper``: the aligner's argv up to its reference (minimap2 -ax PRESET
    -t N -Y -y -R RG); it reads the chunk's FASTQ from stdin. ``indexer``:
    the argv that builds the aligner's index (minimap2 -x PRESET -t N).
    ``reads``: the stage turning a chunk's records into the aligner's FASTQ.
    ``resume``: whether the work of an interrupted run with the same
    settings may be kept. The work directory, ``<output>.chunks``, is left
    with a finished state for the caller to remove once it has recorded the
    output: until then a rerun finds the output done.
    """

    input: str
    output: str
    chunks: list[Chunk]
    reference: str
    format: str
    threads: str
    memory: str
    mapper: list[str]
    indexer: list[str]
    reads: list[str]
    decode: list[str]
    saved_index: SavedIndex | None = None
    prepare_private_index: Callable[[int], None] | None = None
    resume: bool = False
    restart: bool = False
    output_profile: str = "default"
    compression_threads: str | None = None
    working_copy_disk: Sequence[tuple[str, int | None]] = ()
    # Like the thread count, this memory choice does not invalidate checkpoints.
    small_ont_batch: bool = False

    @property
    def workdir(self) -> Path:
        return Path(self.output + ".chunks")

    def run(self, *, before_write: Callable[[], None] | None = None) -> None:
        """Resume unfinished chunks, then publish the output with its index."""
        guard_alignment_output(
            self.output,
            self.reference,
            *(path for path in self.input.split("##idx##", 1) if not is_url(path)),
        )
        groups = output_groups(contigs(self.reference))
        state = self._state(groups, journaled=before_write is not None)
        missing_chunks = len(state["chunks"]) < len(self.chunks)
        if not state.get("done") and missing_chunks:
            samtools_sort_options(self.threads, self.memory, input_bytes=None)
        if before_write is not None:
            before_write()
        if not state.get("done"):
            if missing_chunks:
                self._align_remaining(state, groups)
            self._assemble(state, groups)
        result = execution_context.current().result
        if result:
            forms = state.get("index_forms", {})
            result.provenance.params["minimap2_chunk_indexes"] = [
                forms.get(str(number), "private") for number in range(len(self.chunks))
            ]
        if self._assembly().is_file():
            assembled = self._assembly()
            run_sam_index(assembled, threads=self.threads)
            publish_alignment(assembled, Path(self.output))
        else:
            # Already published and verified; its index may be incomplete.
            with staged_alignment_index(self.output) as (index, _):
                run_sam_index(self.output, threads=self.threads, index=index)

    def _align_remaining(self, state: dict[str, Any], groups: list[Chunk]) -> None:
        from wgsextract_cli.core.working_copies import (
            working_alignment,
            working_cram_reference,
        )

        with ExitStack() as copies:
            # The mapper is threaded but chunks read their regions one at a time.
            reads = working_alignment(
                copies,
                self.input,
                access="sequential-once",
                disk=self.working_copy_disk,
            )
            decode = self.decode
            if decode:
                ref = working_cram_reference(
                    copies,
                    self.input,
                    decode[-1],
                    access="sequential-once",
                    disk=self.working_copy_disk,
                )
                if ref:
                    decode = [*decode[:-1], ref]
            # Only the tool readers use staged paths. Resume keys, guard and
            # output reference headers still belong to the original files.
            reader = replace(self, input=reads, decode=decode)
            reader._preflight(state)
            index = (
                str(self.saved_index.path) if self.saved_index else self._index(state)
            )
            complete = next(iter(state["chunks"]), None)
            split = chunk_group_output(
                self.workdir, [[r.contig for r in group] for group in groups],
                self.reference, self.format, self.output_profile,
                self.compression_threads or self.threads,
                self._group_file(0, int(complete)) if complete is not None else None,
            )  # fmt: skip
            from wgsextract_cli.core.alignment.minimap2_index import IndexChanged

            # Preflight already credited the workspace from earlier runs.
            resumed = set(state["chunks"])
            for number, chunk in enumerate(self.chunks):
                for attempt in range(2):
                    try:
                        reader._align_chunk(state, number, chunk, groups, index, split)
                        break
                    except IndexChanged as error:
                        # These files have not entered the checkpoint. Never
                        # discard a group file belonging to an earlier chunk.
                        for group in range(len(groups)):
                            self._group_file(group, number).unlink(missing_ok=True)
                        self._temp(f"chunk-{number:05d}.bam")
                        self._temp(f"chunk-{number:05d}.unplaced.cram")
                        if attempt or not self.saved_index:
                            raise
                        logging.warning(
                            "%s Discarding chunk %d and checking the index for one retry.",
                            error,
                            number + 1,
                        )
                        if not self.saved_index.current(self.reference, force=True):
                            if self.prepare_private_index is None:
                                raise
                            written = sum(
                                sum(sizes)
                                for key, sizes in state["chunks"].items()
                                if key not in resumed
                            )
                            self.prepare_private_index(written)
                            reader.saved_index = self.saved_index = None
                            index = self._index(state)
            if not self.saved_index:
                Path(index).unlink(missing_ok=True)

    @property
    def _mapper_name(self) -> str:
        """The mapper without its folder or the .exe that Windows adds."""
        return Path(self.mapper[0]).name.casefold().removesuffix(".exe")

    def _engine(self) -> str:
        """Identify the build before reusing its chunks."""
        command = [self.mapper[0], "--version"]
        try:
            probe = run_command(command, capture_output=True, check=False)
            return probe.stdout.strip() if probe.returncode == 0 else ""
        except OSError:
            return ""

    def _key(self, groups: list[Chunk]) -> str:
        def settings(argv: list[str]) -> list[str]:
            # Threads don't change the alignment, nor does the backend: --backend
            # auto (the GPU's gap fills) writes the CPU's records, and comes and
            # goes with the GPU's availability.
            # The Pixi prefix may move. Keep wrapper commands and non-mapper
            # tools intact, including the released Windows absolute-path keys.
            if (
                argv
                and os.name != "nt"
                and Path(argv[0]).name in {"wgse-minimap2", "minimap2"}
            ):
                argv = [Path(argv[0]).name, *argv[1:]]
            unkeyed = ("-t", "--backend")
            return [
                a
                for i, a in enumerate(argv)
                if not any(o in unkeyed for o in argv[i - 1 : i] + [a])
            ]

        input_source, _, explicit_index = self.input.partition("##idx##")
        input_index = (
            explicit_index
            or (alignment_index(input_source) if not is_url(input_source) else None)
            or ""
        )
        decode_identities = [
            _local_file_identity(path) for path in _decode_reference_paths(self.decode)
        ]
        plan = {
            "input": self.input,
            "input_identity": _local_file_identity(input_source),
            "input_index_identity": _local_file_identity(input_index),
            "chunks": [[str(region) for region in chunk] for chunk in self.chunks],
            "groups": [[str(region) for region in group] for group in groups],
            "format": self.format,
            **(
                {"output_profile": self.output_profile}
                if self.output_profile != "default"
                else {}
            ),
            "reference": self.reference,
            "reference_identity": _local_file_identity(self.reference),
            "mapper": settings(self.mapper),
            "indexer": settings(self.indexer),
            "decode": self.decode,
            **({"decode_identities": decode_identities} if decode_identities else {}),
            "reads": self.reads,
            "engine": self._engine(),
        }
        text = json.dumps(plan, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()

    def for_resume(self) -> ChunkedAlignment:
        """A new native installation must not replace the mapper mid-run.

        Released /4 checkpoints store only the plan hash. Try upstream's plan
        with its live version, never an executable named by checkpoint data.
        """
        if not self.resume or self.restart or self._mapper_name != "wgse-minimap2":
            return self
        state = read_chunk_checkpoint(self.workdir)
        if not state or not state.get("chunks"):
            return self
        args = self.mapper[1:]
        if args[:2] == ["--backend", "auto"]:
            args = args[2:]
        upstream = replace(
            self, mapper=["minimap2", *args], indexer=["minimap2", *self.indexer[1:]]
        )
        if state.get("key") != upstream._key(output_groups(contigs(self.reference))):
            return self
        logging.info("Finishing the interrupted alignment with upstream minimap2.")
        return upstream

    def _state(self, groups: list[Chunk], *, journaled: bool = False) -> dict[str, Any]:
        key = self._key(groups)
        if token := execution_context.current().cancel:
            token.raise_if_cancelled()
        state = read_chunk_checkpoint(self.workdir, restart=self.restart)
        published = Path(self.output) if journaled else None
        if (
            self.resume
            and not self.restart
            and state
            and state.get("schema") == SCHEMA
            and state.get("key") == key
        ):
            if not self._valid_state(state, len(groups)) and (
                state.get("chunks")
                or _finished_path(self.workdir, published)
                or any(self.workdir.glob("group-*"))
            ):
                raise WGSExtractError(
                    f"The chunked alignment checkpoint in {self.workdir} is malformed; "
                    "completed work was left unchanged. Restore the checkpoint to resume, "
                    "or discard the work with --force-step align, --force or --no-resume."
                )
            if self._intact(state, len(groups)):
                done = len(state["chunks"])
                logging.info(
                    "Resuming the chunked alignment: %d of %d chunks and %d of %d "
                    "groups done.",
                    done,
                    len(self.chunks),
                    state["assembled"],
                    len(groups),
                )
                return state
            if state.get("done"):
                preserve_finished_chunks(
                    self.workdir, state, published=published, unverifiable=True
                )
            logging.warning(
                "Restarting the chunked alignment: files an interrupted run kept "
                "in %s are missing or changed.",
                self.workdir,
            )
        elif self.workdir.exists():
            if not self.restart and self._mapper_name in {"minimap2", "wgse-minimap2"}:
                preserve_finished_chunks(self.workdir, state, published=published)
            logging.info("Removing %s, left by an earlier run.", self.workdir)
        shutil.rmtree(self.workdir, ignore_errors=True)
        self.workdir.mkdir(parents=True)
        state = {
            "schema": SCHEMA,
            "key": key,
            "index": False,
            "chunks": {},
            "merged": [],
            "assembled": 0,
            "bytes": 0,
            "done": False,
        }
        self._save(state)
        return state

    def _valid_state(self, state: dict[str, Any], groups: int) -> bool:
        """Whether the checkpoint can be interpreted without guessing missing fields."""
        chunks = state.get("chunks")
        merged_groups = state.get("merged")
        if (
            not isinstance(chunks, dict)
            or not isinstance(merged_groups, list)
            or any(type(state.get(k)) is not bool for k in ("index", "done"))
            or any(
                type(state.get(k)) is not int or state[k] < 0
                for k in ("assembled", "bytes")
            )
            or state["assembled"] > groups
            or any(type(g) is not int or not 0 <= g < groups for g in merged_groups)
        ):
            return False
        for number, sizes in chunks.items():
            if (
                not isinstance(number, str)
                or not number.isascii()
                or not number.isdigit()
                or len(number) > len(str(len(self.chunks)))
                or not 0 <= int(number) < len(self.chunks)
                or not isinstance(sizes, list)
                or len(sizes) != groups
                or any(type(size) is not int or size < 0 for size in sizes)
            ):
                return False
        return True

    def _intact(self, state: dict[str, Any], groups: int) -> bool:
        """Whether every file the state counts on is there as recorded."""
        if not self._valid_state(state, groups):
            return False
        merged = set(state["merged"])
        for number, sizes in state["chunks"].items():
            for group, size in enumerate(sizes):
                if group in merged:
                    continue
                path = self._group_file(group, int(number))
                if not path.is_file() or path.stat().st_size != size:
                    return False
        if merged and len(state["chunks"]) != len(self.chunks):
            return False
        for group in merged:
            if group >= state["assembled"] and not self._piece(group).is_file():
                return False
        assembly = self._assembly()
        if state.get("done"):
            # A previous generation may already exist at the destination.
            # A missing assembly alone does not prove it was published there.
            if state["assembled"] != groups or len(state["chunks"]) != len(self.chunks):
                return False
            candidate = assembly if assembly.is_file() else Path(self.output)
            if not candidate.is_file():
                return False
            try:
                # Earlier /4 checkpoints have no publication identity. Size and
                # an EOF marker cannot tell this run's output from another file.
                identity = state.get("publication")
                if not isinstance(identity, dict) or not identity.get("digest"):
                    return False
                actual = step_identity.file_identity(candidate)
                if not identity.get("fingerprint") or not actual["fingerprint"]:
                    return False
                if step_identity.file_drift(identity, actual) is None:
                    return True
            except (OSError, step_identity.NotARegularFile):
                return False
            _keep_finished(
                candidate,
                "The assembled file changed."
                if candidate == assembly
                else "The published file changed.",
            )
        return not state["bytes"] or (
            assembly.is_file() and assembly.stat().st_size >= state["bytes"]
        )

    def _save(self, state: dict[str, Any]) -> None:
        text = json.dumps(state, indent=1, sort_keys=True) + "\n"
        atomic_write(self.workdir / "state.json", text.encode("utf-8"))

    def _extension(self) -> str:
        return ".cram" if self.format == "CRAM" else ".bam"

    def _group_file(self, group: int, chunk: int) -> Path:
        return self.workdir / f"group-{group:03d}" / f"chunk-{chunk:05d}.bam"

    def _piece(self, group: int) -> Path:
        return self.workdir / f"piece-{group:03d}{self._extension()}"

    def _assembly(self) -> Path:
        return self.workdir / f"assembly{self._extension()}"

    def _temp(self, name: str) -> Path:
        """A temporary file of this alignment's in the temporary directory
        (or its work directory), cleared of an interrupted run's spills."""
        directory = configured_temp_directory()
        if not directory:
            path = self.workdir / name
        else:
            tag = hashlib.sha256(str(self.workdir.resolve()).encode()).hexdigest()
            path = Path(directory) / f"{self.workdir.name}-{tag[:8]}-{name}"
        for stale in path.parent.glob(glob.escape(path.name) + "*"):
            stale.unlink(missing_ok=True)
        return path

    def _cram_source(self) -> tuple[str, str] | None:
        """A CRAM input's path or URL and its index; None for a BAM."""
        source, _, index = self.input.partition("##idx##")
        if not source.lower().endswith(".cram"):
            return None
        return source, index or alignment_index(source) or ""

    def _stage_unplaced(self, name: str) -> Path | None:
        """A CRAM of the CRAM input's header and its containers from the
        first holding unplaced reads to its end (#655); None when its index
        lists none. htslib before 1.25 reads ``*`` from a CRAM by its index
        wrongly, missing whole containers of them; this needs no query. Its
        first container may also hold the last contig's reads: read it with
        ``rname=="*"``."""
        cram = self._cram_source()
        if cram is None:
            return None
        source, index = cram
        layout = crai_unplaced(index) if index.endswith(".crai") else None
        if layout is None:
            return None
        records, unplaced = layout
        path = self._temp(name)
        with open(path, "wb") as output:
            copy_range(source, 0, records, output)
            copy_range(source, unplaced, None, output)
        return path

    def _check_unplaced(
        self, staged: Path | None, state: dict[str, Any] | None = None
    ) -> None:
        """Fail unless the unplaced reads ``staged`` holds (from the index)
        are all a local CRAM input's (samtools idxstats): also when its index
        lists none, and no chunk would read them."""
        cram = self._cram_source()
        if cram is None or is_url(cram[0]):
            return
        found = 0
        if staged is not None:
            found = int(
                run_command(
                    [
                        "samtools",
                        "view",
                        "-c",
                        *self.decode,
                        "-e",
                        _UNPLACED,
                        str(staged),
                    ],
                    capture_output=True,
                ).stdout  # fmt: skip
            )
        cached = state.get("unplaced_expected") if state is not None else None
        if isinstance(cached, int) and not isinstance(cached, bool):
            expected = cached
        else:
            expected = _idxstats_unplaced(self.input, self.threads)
            if state is not None:
                state["unplaced_expected"] = expected
                self._save(state)
        if found != expected:
            raise WGSExtractError(
                f"{cram[0]} has {expected} unplaced unmapped reads "
                f"(samtools idxstats), but its index finds {found}."
            )

    def _preflight(self, state: dict[str, Any] | None = None) -> None:
        """Check a local CRAM input's unplaced reads before hours of
        alignment, rather than at their chunk, aligned last."""
        cram = self._cram_source()
        if cram is None or is_url(cram[0]):
            return
        staged = self._stage_unplaced("preflight.unplaced.cram")
        try:
            self._check_unplaced(staged, state)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def _unplaced_cram(
        self, chunk: Chunk, number: int, state: dict[str, Any] | None = None
    ) -> Path | None:
        """The unplaced chunk's reads of a CRAM input (_stage_unplaced),
        checked again (_check_unplaced)."""
        if chunk != (Region("*"),):
            return None
        path = self._stage_unplaced(f"chunk-{number:05d}.unplaced.cram")
        if path is not None:
            self._check_unplaced(path, state)
        return path

    def _view(
        self, options: list[str], path: str, regions: Chunk, name: str
    ) -> list[str]:
        """samtools view of ``regions`` of ``path``: through a BED file in the
        work directory (command lines have limits; thousands of contigs
        overflow Windows'), or ``*``."""
        if regions == (Region("*"),):
            return ["samtools", "view", *options, path, "*"]
        bed = self.workdir / f"{name}.bed"
        if not bed.is_file():
            atomic_write(bed, "".join(r.bed() for r in regions).encode("utf-8"))
        return ["samtools", "view", *options, "--region-file", str(bed), path]

    def _output_options(self) -> list[str]:
        from wgsextract_cli.core.alignment.profiles import output_profile_options

        if self.format == "CRAM":
            return [
                "-O",
                "CRAM",
                "--reference",
                self.reference,
                *output_profile_options(self.output_profile),
            ]
        return ["-O", "BAM"]

    def _index(self, state: dict[str, Any]) -> str:
        """The aligner's index of the reference, built once for every chunk."""
        index = str(self.workdir / "reference.mmi")
        if state["index"] and Path(index).is_file():
            return index
        logging.info("Indexing %s for the chunks' alignments ...", self.reference)
        staged = index + ".partial"
        run_command([*self.indexer, "-d", staged, self.reference])
        os.replace(staged, index)
        state["index"] = True
        self._save(state)
        return index

    def _align_chunk(
        self,
        state: dict[str, Any],
        number: int,
        chunk: Chunk,
        groups: list[Chunk],
        index: str,
        split: ChunkGroupOutput,
    ) -> None:
        """Align and sort one chunk, then split it into the output's groups."""
        if str(number) in state["chunks"]:
            return
        total = len(self.chunks)
        logging.info("Aligning chunk %d of %d: %s", number + 1, total, describe(chunk))
        for group in range(len(groups)):
            self._group_file(group, number).parent.mkdir(exist_ok=True)
            self._group_file(group, number).unlink(missing_ok=True)
        sorted_chunk = self._temp(f"chunk-{number:05d}.bam")
        sort_prefix = self._temp(f"chunk-{number:05d}.sort")
        view = ["-u", "-F", "0x900", *chunk_filter(chunk), *self.decode]
        unplaced = self._unplaced_cram(chunk, number, state)
        batch = ONT_BATCH_ARGS if self.small_ont_batch and self.saved_index else ()
        with (
            self.saved_index.mapping(self.reference)
            if self.saved_index
            else nullcontext()
        ):
            run_pipeline(
                [
                    self._view(view, self.input, chunk, f"chunk-{number:05d}")
                    if unplaced is None
                    else ["samtools", "view", *view, "-e", _UNPLACED, str(unplaced)],
                    self.reads,
                    [*self.mapper, *batch, index, "-"],
                    split.sort(sorted_chunk, sort_prefix, self.threads, self.memory),
                    *split.stages(number),
                ],
                description=f"Alignment of chunk {number + 1} of {total}",
                cancel_event=execution_context.current().cancel,
                heartbeat=True,
            )
        if not split.splitter:
            for group, regions in enumerate(groups):
                options = ["--no-PG", "-@", self.compression_threads or self.threads, *split.options,
                           "-o", str(self._group_file(group, number))]  # fmt: skip
                run_command(
                    self._view(
                        options, str(sorted_chunk), regions, f"group-{group:03d}"
                    )
                )
            sorted_chunk.unlink()
            Path(f"{sorted_chunk}.csi").unlink(missing_ok=True)
        if unplaced is not None:
            unplaced.unlink()
        state.setdefault("index_forms", {})[str(number)] = (
            "saved" if self.saved_index else "private"
        )
        state["chunks"][str(number)] = [
            self._group_file(group, number).stat().st_size
            for group in range(len(groups))
        ]
        self._save(state)

    def _assemble(self, state: dict[str, Any], groups: list[Chunk]) -> None:
        """Merge each group across the chunks and append it to the
        assembly, deleting its pieces as it goes."""
        assembly = self._assembly()
        for group in range(state["assembled"], len(groups)):
            piece = self._piece(group)
            if group not in state["merged"]:
                logging.info(
                    "Merging output group %d of %d ...", group + 1, len(groups)
                )
                files = self.workdir / f"group-{group:03d}.files"
                inputs = [self._group_file(group, n) for n in range(len(self.chunks))]
                sort_opts = samtools_sort_options(
                    self.threads,
                    self.memory,
                    input_bytes=sum(sizes[group] for sizes in state["chunks"].values()),
                )
                atomic_write(
                    files,
                    "".join(f"{path}\n" for path in inputs).encode("utf-8"),
                )
                # Not samtools merge: it moves each record's RG tag to its
                # end. sort is stable, so records of the same position keep
                # the chunks' order, which is the input's, as in one pass.
                sort_prefix = self._temp(f"group-{group:03d}.sort")
                run_pipeline(
                    [
                        ["samtools", "cat", "--no-PG", "-b", str(files), "-o", "-"],
                        [
                            "samtools",
                            "sort",
                            "--no-PG",
                            *sort_opts,
                            "-T",
                            str(sort_prefix),
                            *self._output_options(),
                            "-o",
                            str(piece),
                            "-",
                        ],
                    ],  # fmt: skip
                    description=f"Merge of output group {group + 1}",
                    cancel_event=execution_context.current().cancel,
                )
                state["merged"].append(group)
                self._save(state)
                shutil.rmtree(self._group_file(group, 0).parent, ignore_errors=True)
            state["bytes"] = alignment_splice.append(assembly, piece, state["bytes"])
            state["assembled"] = group + 1
            self._save(state)
            piece.unlink()
        alignment_splice.finish(assembly, state["bytes"])
        # A crash after the rename may leave no chance to record publication.
        state["publication"] = step_identity.file_identity(assembly)
        state["done"] = True
        self._save(state)
