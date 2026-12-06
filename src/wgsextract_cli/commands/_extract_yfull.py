"""A Y and mtDNA BAM on T2T CHM13 v2.0, as yFull asks for, from any BAM/CRAM.

An alignment already on T2T has its chrY and chrM reads extracted. Any other
has its Y (and Y-associated) and mitochondrial reads extracted, realigned to
the reference library's T2T CHM13 v2.0 with ``realign``, and the chrY and chrM
reads of that alignment kept. Reads from other build's Y that map elsewhere on
T2T (the X-transposed region, for one) are left out, as they would be from a
whole-genome T2T alignment."""

import logging
import os
import subprocess
import time
from collections.abc import Callable, Sequence
from os import fspath
from pathlib import Path
from typing import Literal, NamedTuple

from wgsextract_cli.core import dependencies, execution_context, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.alignment.metadata import get_bam_header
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
from wgsextract_cli.core.ref_library.assets import (
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.results import CommandResult, current_result
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.y_contigs import primary_y, select_contigs

from ._extract_helpers import BaseArgs, derive_output_path

# The catalog's T2T CHM13 v2.0 (install code T2Tv20), the build yFull reads.
T2T_CODE = "T2Tv20"
T2T_FASTA = "chm13v2.0.fa.gz"
SUFFIX = "_Y_MT_T2T.bam"
YFullMapper = Literal["bwa", "bwa-mem2", "minimap2", "pbmm2"]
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


class YFullRealignPlan(NamedTuple):
    """Platform, mapper and bounded read-pairing facts for T2T realignment."""

    mapper: Literal["bwa", "minimap2"] | None
    platform: str | None
    mixed_platforms: tuple[str, ...] = ()
    unpaired_example: str | None = None
    unpaired_count: int = 0
    sampled_reads: int = 0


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


def _stop_process(proc: subprocess.Popen[bytes], *, terminate: bool) -> None:
    if proc.stdout:
        proc.stdout.close()
    if terminate and proc.poll() is None:
        proc.terminate()
    if proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _parse_primary_record(line: bytes) -> tuple[str, int] | None:
    parts = line.split(b"\t", 2)
    if len(parts) < 2:
        return None
    try:
        return parts[0].decode("utf-8", "replace"), int(parts[1])
    except ValueError:
        return None


def _sample_y_mt_reads(
    path: Path,
    contigs: Sequence[str],
    *,
    reference: Path | None = None,
) -> _ReadSample | None:
    """Bounded primary-read sample on the Y/MT contigs for preflight."""
    if path.suffix.casefold() == ".cram" and reference is None:
        return None
    samtools = dependencies.get_tool_path("samtools")
    if not samtools or "##idx##" in str(path) or not contigs:
        return None
    ref_str = str(reference) if reference is not None else None
    try:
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
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=restricted_hts_env(command, None),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    records = unpaired = consumed = 0
    first_qname: str | None = None
    first_unpaired: str | None = None
    stopped_early = False
    deadline = time.monotonic() + _SAMPLE_TIMEOUT_S
    try:
        assert proc.stdout is not None
        while records < _SAMPLE_LIMIT and consumed < _SAMPLE_MAX_BYTES:
            if time.monotonic() > deadline:
                stopped_early = True
                break
            line = proc.stdout.readline(_SAMPLE_MAX_BYTES - consumed)
            if not line:
                break
            consumed += len(line)
            stopped_early = not line.endswith(b"\n")
            parsed = _parse_primary_record(line)
            if parsed is not None:
                qname, flag = parsed
                first_qname = first_qname or qname
                records += 1
                if flag & 0xC0 not in (0x40, 0x80):
                    unpaired += 1
                    first_unpaired = first_unpaired or qname
            if stopped_early:
                break
        stopped_early = (
            stopped_early or records >= _SAMPLE_LIMIT or consumed >= _SAMPLE_MAX_BYTES
        )
    except OSError:
        return None
    finally:
        _stop_process(proc, terminate=stopped_early)
    if not stopped_early and proc.returncode != 0:
        return None
    return _ReadSample(records, unpaired, first_qname, first_unpaired)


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
        probe = subprocess.run(
            command,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env=restricted_hts_env(command, None),
            timeout=_SAMPLE_TIMEOUT_S,
        )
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
        return YFullRealignPlan(mapper="minimap2", platform="ont")
    if detected == "ultima":
        return YFullRealignPlan(mapper="bwa", platform="ultima")

    can_decode = path.suffix.casefold() != ".cram" or reference is not None
    sample = (
        _sample_y_mt_reads(path, contigs, reference=reference)
        if can_sample and can_decode and contigs
        else None
    )
    if detected is None:
        qname = (
            sample.first_qname
            if sample is not None
            else (_probe_first_qname(path, reference=reference) if can_decode else None)
        )
        if qname:
            detected = platform_from_metadata(qname=qname)
    if detected == "ont":
        return YFullRealignPlan(mapper="minimap2", platform="ont")
    if detected == "pacbio":
        if sample is None:
            return YFullRealignPlan(mapper="minimap2", platform="pacbio")
        if sample.records > 0 and sample.unpaired == sample.records:
            return YFullRealignPlan(
                mapper="minimap2", platform="pacbio", sampled_reads=sample.records
            )
        return YFullRealignPlan(
            mapper="bwa",
            platform="illumina",
            unpaired_example=sample.first_unpaired,
            unpaired_count=sample.unpaired,
            sampled_reads=sample.records,
        )
    return YFullRealignPlan(
        mapper="bwa",
        platform="illumina",
        unpaired_example=sample.first_unpaired if sample else None,
        unpaired_count=sample.unpaired if sample else 0,
        sampled_reads=sample.records if sample else 0,
    )


def _auto_uses_bwa_mem2(
    target: Path | None,
    *,
    allowed: Callable[[Path], bool] | None = None,
    fresh: bool = False,
) -> bool:
    """Whether ``short_read_aligner('auto', target)`` would choose ``bwa-mem2``."""
    may_read = allowed or read_scope.may_follow
    if target is None or not may_read(target) or not target.is_file():
        return False
    from wgsextract_cli.core import bwa_mem2
    from wgsextract_cli.core.alignment.memory import (
        available_memory,
        estimate_mapping_memory,
    )

    from .alignment.short_reads import (
        bwa_mem2_index_ready,
        bwa_mem2_memory_model,
        short_read_sort_memory,
    )

    if not dependencies.get_tool_path("bwa-mem2", fresh=fresh):
        return False
    model = bwa_mem2_memory_model(None)
    suffixes = (
        bwa_mem2.BWA_MEM3_INDEX_SUFFIXES
        if model in {"bwa-mem3", "wgse-bwa-mem2"}
        else bwa_mem2.INDEX_SUFFIXES
    )
    index_paths = (
        *(Path(f"{target}{suffix}") for suffix in suffixes),
        Path(f"{target}.bwa-mem2.pending"),
        Path(f"{target}.fai"),
    )
    if not all(may_read(item) for item in index_paths):
        return False
    if not bwa_mem2_index_ready(model, str(target)):
        return False
    memory = short_read_sort_memory("bwa-mem2", "512M", log=False)
    needed = estimate_mapping_memory(
        str(target),
        model,
        threads="1",
        memory=memory,
        samblaster=True,
        reads=0,
    ).total
    return available_memory() >= needed


def resolve_yfull_mapper(
    plan: YFullRealignPlan,
    *,
    target: Path | None = None,
    allowed: Callable[[Path], bool] | None = None,
    fresh: bool = False,
) -> YFullMapper | None:
    """Resolve the mapper ``run_realign``'s ``--aligner auto`` selection will use.

    Mirrors ``commands/alignment/selection.py`` (``pbmm2`` for PacBio when
    installed) and ``commands/alignment/short_reads.py`` (``bwa-mem2`` for
    short reads when installed with an index that fits in RAM).
    """
    if plan.mapper is None:
        return None
    if plan.platform == "pacbio" and dependencies.get_tool_path("pbmm2", fresh=fresh):
        return "pbmm2"
    if plan.mapper == "bwa" and _auto_uses_bwa_mem2(
        target, allowed=allowed, fresh=fresh
    ):
        return "bwa-mem2"
    return plan.mapper


def yfull_realign_mapper(
    path: Path, *, ref: PathInput | None = None
) -> YFullMapper | None:
    """Mapper needed when ``extract y-mt-extract --t2t`` realigns ``path``, or
    ``None`` when ``path`` is already on T2T or unreadable."""
    suffix = path.suffix.casefold()
    if suffix not in {".bam", ".cram"}:
        return None
    kind = suffix[1:]
    header = read_cram_header(path) if kind == "cram" else read_header(path, kind)
    if not header:
        return None
    lengths = header_lengths(header)
    if assembly_of(lengths) == "t2t":
        return None
    contigs: list[str] = []
    if lengths and primary_y(list(lengths)) is not None:
        contigs = select_contigs(
            header, "associated", mt=True, source=str(path)
        ).contigs
    source_ref: Path | None = None
    if kind == "cram" and ref:
        candidate = Path(os.path.expanduser(fspath(ref)))
        if read_scope.may_follow(candidate) and candidate.is_file():
            source_ref = candidate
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
    target = find_t2t_reference(ref) if plan.mapper == "bwa" else None
    return resolve_yfull_mapper(plan, target=target)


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
