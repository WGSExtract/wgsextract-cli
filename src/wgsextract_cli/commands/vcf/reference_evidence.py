"""``--reference-evidence gvcf``: bcftools' gVCF for ``call small``/``call small --variants indel``,
and publishing the gVCF other callers write beside their VCF (``publish_gvcf``).

The gVCF comes from its own pass over the reads, apart from the variant VCF,
which it never changes: one SNP+indel pileup (a SNP-only one, like ``vcf
snp``'s, reports indel sites as reference), with reads under MAPQ 20 left out
so they don't count as evidence for reference, and blocks banded by minimum
depth (``BCFTOOLS_BANDS``). Each contig with reads is called in its own
process, so a contig's records never depend on the thread count (bcftools
subsamples columns deeper than 255 bases with one random stream per process).
"""

from __future__ import annotations

import bisect
import gzip
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from functools import partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, BinaryIO

from wgsextract_cli.commands.call.setup import plain_reference
from wgsextract_cli.core import reference_evidence as evidence
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.bgzf import bgzip_command, is_bgzf
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.online_only import indexed_fasta_read
from wgsextract_cli.core.progress import ContigProgress
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.region_selection import selected_intervals
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_ploidy import sex_dependent_ploidy
from wgsextract_cli.core.space_free_paths import restore_vcf_paths
from wgsextract_cli.core.stop import completed
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command, run_pipeline
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS
from wgsextract_cli.core.variant_files import ensure_vcf_indexed
from wgsextract_cli.core.vcf_input import _read_header
from wgsextract_cli.core.vcf_output import publish_called_vcf

from .call_cleanup import indel_cleanup_pipeline
from .contig_calling import mpileup_region_args

if TYPE_CHECKING:
    from .caller_ploidy import PloidyInterval

GVCF_NAME = "bcftools.g.vcf.gz"


def _stages(
    alignment: str,
    ref: str,
    output: str,
    region_args: list[str],
    profile: list[str],
    call_args: list[str],
    baq: bool = False,
) -> list[list[str]]:
    bands = evidence.BCFTOOLS_BANDS
    # contract: no -I (indel sites must not read as reference), MAPQ >= 20,
    # and depth bands on both mpileup and call make the evidence's meaning.
    mpileup = [
        "bcftools", "mpileup", *profile, *([] if baq else ["-B"]),
        "-q", str(evidence.BCFTOOLS_MIN_MAPPING_QUALITY), "-g", bands,
        "-a", "FORMAT/AD,FORMAT/DP", "-C", "50", "-f", ref, "-Ou",
        *region_args, alignment,
    ]  # fmt: skip
    call = ["bcftools", "call", *call_args, "-m", "-g", bands, "-Ou"]
    return [mpileup, call, *indel_cleanup_pipeline(ref, output, "0", mixed=True)]


def _provenance(
    ref: str, region: str | None, ploidy_args: Sequence[str], sex_args: Sequence[str]
) -> evidence.Provenance:
    version = run_command(["bcftools", "--version"], capture_output=True)
    ploidy = " ".join(ploidy_args[1:2]) if ploidy_args else ""
    if "--ploidy-file" in ploidy_args:
        ploidy = Path(ploidy).name
    # sex_args explicitly assigns male ploidy, by sample or by default.
    sex = (
        "M"
        if sex_args
        else "F"
        if sex_dependent_ploidy(list(ploidy_args), region)
        else ""
    )
    lengths = read_fai_lengths(ref)
    rows = evidence.ploidy_definitions(ploidy_args)
    zero = evidence.ploidy_zero(rows, sex, lengths)
    if region:
        try:
            selected = selected_intervals(region, lengths, commas=True)
        except (OSError, ValueError):
            selected = None
        if selected is not None:
            region = evidence.canonical_region(
                (contig, start, end)
                for contig in lengths
                for start, end in selected.get(contig, ())
            )
            zero = tuple(item for item in zero if item.rpartition(":")[0] in selected)
    return evidence.Provenance(
        engine="bcftools",
        version=version.stdout.splitlines()[0].removeprefix("bcftools ").strip(),
        quality_model=evidence.DEPTH_ONLY,
        bands=evidence.BCFTOOLS_BANDS,
        min_mapping_quality=evidence.BCFTOOLS_MIN_MAPPING_QUALITY,
        region=region,
        ploidy=ploidy,
        sex=sex,
        ploidy_zero=zero,
    )


def write_gvcf(
    alignment: str,
    ref: str,
    outdir: str,
    *,
    threads: str,
    region: str | None,
    profile: list[str],
    ploidy_args: list[str],
    sex_args: list[str],
    prior_args: list[str],
    contigs: Mapping[str, int],
    baq: bool = False,
    environment: Mapping[str, str] | None = None,
    original_paths: Mapping[str, str] | None = None,
    tool_ref: str | None = None,
    source_path: str | Path | None = None,
) -> str:
    """Write and publish ``<base>_snp.indel.g.vcf.gz`` (+ .tbi) in ``outdir``,
    both as result outputs with the provenance as the gVCF's metrics.
    Compute intervals and provenance from ``ref``, not the tool's working copy."""
    from ._naming import vcf_output_name

    output = str(
        Path(
            outdir,
            vcf_output_name(source_path or alignment, ("snp", "indel"), gvcf=True),
        )
    )
    provenance = _provenance(ref, region, ploidy_args, sex_args)
    call_args = [*ploidy_args, *sex_args, *prior_args]
    env = {**os.environ, **environment} if environment else None
    cancelled = Event()
    logging.info(f"Writing reference evidence (gVCF) to {output}...")
    with (
        tempfile.TemporaryDirectory(
            dir=scratch_parent(outdir), prefix=".wgse_gvcf_"
        ) as work,
        atomic_output(output) as staged,
    ):
        jobs: list[tuple[str, list[str]]] = []
        if contigs:
            for index, (name, length) in enumerate(contigs.items()):
                # A TSV keeps names such as HLA-A*01:01:01:01 literal.
                request = Path(work, f"{index:06d}.regions.tsv")
                request.write_text(f"{name}\t1\t{length}\n", encoding="utf-8", newline="\n")  # fmt: skip
                jobs.append((name, ["-R", str(request)]))
        else:
            jobs.append((region or "", mpileup_region_args(region, ref, work)))
        one_part = len(jobs) == 1
        parts = [str(Path(work, f"{index:06d}.vcf.gz")) for index in range(len(jobs))]
        progress = ContigProgress(contigs, contigs) if contigs else None
        header = Path(work, "provenance.txt")
        header.write_text(provenance.header() + "\n", encoding="utf-8", newline="\n")
        annotate = [
            "bcftools", "annotate", "--no-version", "-h", str(header), "-Oz", "-o", staged,
        ]  # fmt: skip

        def call(index: int) -> None:
            name, region_args = jobs[index]
            stages = _stages(
                alignment, tool_ref or ref, "-" if one_part else parts[index],
                region_args, profile, call_args, baq=baq,
            )  # fmt: skip
            if one_part:
                stages.append(annotate)
            run_pipeline(
                stages,
                env=env,
                description="Reference evidence (gVCF)"
                + (f" ({name})" if name else ""),
                cancel_event=cancelled,
                stderr_dir=work,
                fail_fast=True,
            )
            if progress:
                progress.done(name)

        # Longest contigs first, so a large one late in the order doesn't run alone.
        order = sorted(range(len(jobs)), key=lambda i: -contigs.get(jobs[i][0], 0))
        with ContextThreadPoolExecutor(
            max_workers=max(1, min(int(threads), len(jobs)))
        ) as pool:
            futures = [pool.submit(partial(call, index)) for index in order]
            try:
                for future in completed(futures):
                    future.result()
            except BaseException:
                cancelled.set()
                for future in futures:
                    future.cancel()
                raise
        if not one_part:
            file_list = Path(work, "parts.txt")
            file_list.write_text(
                "".join(f"{part}\n" for part in parts), encoding="utf-8", newline="\n"
            )
            run_pipeline(
                [
                    ["bcftools", "concat", "--no-version", "-f", str(file_list), "-Ou"],
                    annotate,
                ],
                description="Reference evidence (gVCF) merge",
                cancel_event=cancelled,
                stderr_dir=work,
                fail_fast=True,
            )
        if original_paths:
            with tempfile.TemporaryDirectory(
                dir=outdir, prefix=".wgse_header_"
            ) as headers:
                named = restore_vcf_paths(staged, original_paths, headers)
                if named != staged:
                    Path(named).replace(staged)
        ensure_vcf_indexed(staged)
    current_result().add_output(output, evidence.ROLE, metrics=provenance.metrics())
    current_result().add_output(output + ".tbi", evidence.INDEX_ROLE)
    return output


def caller_provenance(
    engine: str,
    version: str,
    intervals: list[PloidyInterval],
    bounded: object,
    *,
    bands: str = "",
    min_mapping_quality: int | None = None,
    policy_intervals: list[PloidyInterval] | None = None,
) -> evidence.Provenance:
    """The provenance of a GQ caller's gVCF, called with the sex/PAR ploidy
    ``intervals`` (caller_ploidy.calling_ploidy's), which cover what it
    called. When ``bounded`` (a --region, or a caller that calls only some
    contigs by default) its Region is theirs, resolved; else every contig."""
    from .caller_ploidy import policy_sex

    def span(item: PloidyInterval) -> str:
        return f"{item.chrom}:{item.start + 1}-{item.end}"

    return evidence.Provenance(
        engine=engine,
        version=version,
        quality_model=evidence.GQ,
        bands=bands,
        min_mapping_quality=min_mapping_quality,
        region=(
            evidence.canonical_region((i.chrom, i.start, i.end) for i in intervals)
            if bounded
            else None
        ),
        ploidy=",".join(
            f"{span(i)}={i.ploidy}"
            for i in (policy_intervals if policy_intervals is not None else intervals)
            if i.ploidy != 2
        ),
        sex=policy_sex(intervals),
        ploidy_zero=tuple(span(i) for i in intervals if i.ploidy == 0),
    )


def clip_gvcf(
    source: str,
    intervals: Sequence[PloidyInterval],
    ref: str,
    output: str,
    called: Sequence[PloidyInterval] | None = None,
) -> None:
    """Write ``source``'s records inside ``intervals`` (one ploidy
    partition, zero-based half-open) to ``output`` (+ .tbi), so partitions
    gathered side by side never claim one base twice: a reference block is
    cut at the partition's edges (its REF becomes the base it now starts on),
    and any other record belongs to the partition its POS is in, as in the
    partitioned VCF. A record starting outside every partition ``called``
    (default ``intervals``) is kept where it covers the partition, so a
    deletion starting before the selection still covers its bases there.
    Every other field stays as the caller wrote it."""
    spans, owned = _spans(intervals), _spans(called or intervals)

    with (
        tempfile.TemporaryDirectory(
            dir=scratch_parent(Path(output).parent), prefix=".wgse_gvcf_clip_"
        ) as work,
        ExitStack() as stack,
    ):
        fasta: list[str] = []
        fai_entries: dict[str, tuple[int, int, int, int]] | None = None
        plain_fh: BinaryIO | None = None

        def _open_plain_fasta(
            fasta_path: str,
        ) -> tuple[dict[str, tuple[int, int, int, int]], BinaryIO | None]:
            fai_path = Path(f"{fasta_path}.fai")
            if not fai_path.is_file():
                return {}, None
            stack.enter_context(indexed_fasta_read(fasta_path))
            handle: BinaryIO | None = None
            try:
                handle = open(fasta_path, "rb")
                if handle.read(2) == b"\x1f\x8b":
                    handle.close()
                    return {}, None
                entries: dict[str, tuple[int, int, int, int]] = {}
                for row in fai_path.read_text(encoding="utf-8").splitlines():
                    parts = row.split("\t")
                    if len(parts) >= 5:
                        entries[parts[0]] = (
                            int(parts[1]),
                            int(parts[2]),
                            int(parts[3]),
                            int(parts[4]),
                        )
                if not entries:
                    handle.close()
                    return {}, None
                stack.enter_context(handle)
                return entries, handle
            except (OSError, ValueError):
                if handle is not None:
                    handle.close()
                return {}, None

        def base(contig: str, position: int) -> str:
            nonlocal fai_entries, plain_fh
            if not fasta:
                # samtools faidx reads plain or bgzipped FASTA, not gzip.
                gzip_only = ref.lower().endswith(".gz") and not is_bgzf(ref)
                fasta.append(
                    stack.enter_context(plain_reference(ref, work))
                    if gzip_only
                    else ref
                )
            if fai_entries is None:
                fai_entries, plain_fh = _open_plain_fasta(fasta[0])
            if (
                fai_entries
                and plain_fh is not None
                and (entry := fai_entries.get(contig)) is not None
            ):
                length, offset, line_bases, line_bytes = entry
                if 1 <= position <= length and line_bases > 0 and line_bytes > 0:
                    idx = position - 1
                    byte_pos = (
                        offset + (idx // line_bases) * line_bytes + (idx % line_bases)
                    )
                    plain_fh.seek(byte_pos)
                    raw_base = plain_fh.read(1)
                    if raw_base and raw_base not in (b"\n", b"\r"):
                        return raw_base.decode("ascii", errors="replace").upper() or "N"
            fetched = run_command(
                ["samtools", "faidx", fasta[0], f"{{{contig}}}:{position}-{position}"],
                capture_output=True,
            )
            return "".join(fetched.stdout.splitlines()[1:]).upper() or "N"

        errors = Path(work, "stderr.txt")
        opener = gzip.open if source.lower().endswith((".gz", ".bgz")) else open
        try:
            with (
                opener(source, "rt", encoding="utf-8", errors="surrogateescape", newline="") as reader,
                Path(output).open("wb") as sink,
                errors.open("w+", encoding="utf-8", newline="\n") as stderr,
                popen(bgzip_command("-c"), stdin=subprocess.PIPE, stdout=sink, stderr=stderr) as writer,
            ):  # fmt: skip
                assert writer.stdin is not None
                with suppress(BrokenPipeError):
                    for line in reader:
                        if not line.startswith("#"):
                            line = _cut_record(line, spans, owned, base)
                        writer.stdin.write(
                            line.encode("utf-8", errors="surrogateescape")
                        )
                with suppress(BrokenPipeError):
                    writer.stdin.close()
                if writer.wait():
                    stderr.seek(0)
                    raise OSError(stderr.read().strip()[-500:] or "bgzip failed")
        except (EOFError, OSError) as exc:
            raise WGSExtractError(
                f"Cutting the gVCF {source} to its partition failed: {exc}"
            ) from exc
    ensure_vcf_indexed(output)


def _spans(intervals: Sequence[PloidyInterval]) -> dict[str, list[tuple[int, int]]]:
    """Each contig's sorted 1-based inclusive spans."""
    spans: dict[str, list[tuple[int, int]]] = {}
    for item in intervals:
        spans.setdefault(item.chrom, []).append((item.start + 1, item.end))
    for ranges in spans.values():
        ranges.sort()
    return spans


_END = re.compile(r"(?<![^;])END=(\d+)")


def _first_ending_after(ranges: list[tuple[int, int]], position: int) -> int:
    """The index of the first of the sorted, disjoint ``ranges`` ending at
    or after ``position``."""
    return bisect.bisect_left(ranges, position, key=lambda span: span[1])


def _cut_record(
    line: str,
    spans: Mapping[str, list[tuple[int, int]]],
    owned: Mapping[str, list[tuple[int, int]]],
    base: Callable[[str, int], str],
) -> str:
    """``line`` (one gVCF record) cut to the sorted, disjoint 1-based
    ``spans``: "" when outside them, else one record per span it covers.
    A record other than a block is kept whole when its POS is in ``spans``,
    or outside ``owned`` while the bases it covers reach into ``spans``."""
    fields = line.split("\t", 8)
    contig, pos = fields[0], int(fields[1])
    ranges = spans.get(contig, [])
    index = _first_ending_after(ranges, pos)
    end_match = _END.search(fields[7])
    end = max(pos + len(fields[3]) - 1, int(end_match.group(1)) if end_match else 0)
    block = end_match is not None and all(
        alt in SYMBOLIC_REFERENCE_ALTS for alt in fields[4].split(",")
    )
    if not block:
        if index < len(ranges) and ranges[index][0] <= pos:
            return line
        claimed = owned.get(contig, [])
        at = _first_ending_after(claimed, pos)
        if at < len(claimed) and claimed[at][0] <= pos:
            return ""  # Its POS is another partition's.
        return line if index < len(ranges) and ranges[index][0] <= end else ""
    pieces = []
    while index < len(ranges) and ranges[index][0] <= end:
        first, last = ranges[index]
        index += 1
        start, stop = max(pos, first), min(end, last)
        if start == pos and stop == end:
            return line
        fields[1] = str(start)
        fields[3] = fields[3] if start == pos else base(contig, start)
        fields[7] = _END.sub(f"END={stop}", fields[7], count=1)
        pieces.append("\t".join(fields))
    return "".join(pieces)


def publish_gathered_gvcf(
    parts: Sequence[str], work: str, output: str, provenance: evidence.Provenance
) -> None:
    """Gather partition gVCFs cut by ``clip_gvcf`` in reference order and
    publish them as ``output`` (+ .tbi) with the provenance header, in one
    stream without a gathered copy. A record starting before the selection
    may reach into two partitions, so each copy after the first (same POS,
    REF and ALT) is dropped. The header is bcftools concat's merge of every
    part's header, the one the gathered stream carries: each part's header
    is read by bcftools, which declares contigs only its index names.
    Every stage must stream the whole gVCF, so any stage's failure,
    SIGPIPE included, stops the rest and fails the publication."""
    headers = []
    for index, part in enumerate(parts):
        header = str(Path(work, f"{index:06d}.header.vcf"))
        run_command(["bcftools", "view", "-h", "--no-version", "-o", header, part])
        headers.append(header)
    merged = run_command(
        ["bcftools", "concat", "--no-version", "-Ov", *headers], capture_output=True
    ).stdout
    text = Path(work, "gvcf-header.txt")
    text.write_text(
        _provenance_header(merged, provenance, evidence.HEADER_KEY),
        encoding="utf-8",
        newline="\n",
    )
    publish_called_vcf(
        output,
        use_compression_budget=True,
        stages=(
            ["bcftools", "concat", "--no-version", "-a", "-Ou", *parts],
            ["bcftools", "sort", "-T", work, "-Ou", "-"],
            ["bcftools", "norm", "--no-version", "-d", "exact", "-Ov"],
            ["bcftools", "reheader", "-h", str(text), "-"],
        ),
        fail_fast=True,
        require_full_stream=True,
    )


def _provenance_header(
    header_text: str, provenance: evidence.Provenance, header_key: str
) -> str:
    """``header_text`` with ``provenance`` as its only ``header_key`` line,
    last before #CHROM."""
    prefix = f"##{header_key}="
    lines = [line for line in header_text.splitlines() if not line.startswith(prefix)]  # fmt: skip
    lines.insert(len(lines) - 1, provenance.header(key=header_key))
    return "\n".join(lines) + "\n"


def publish_gvcf(
    source: str,
    output: str,
    provenance: evidence.Provenance,
    *,
    header_key: str = evidence.HEADER_KEY,
) -> None:
    """Publish a caller's VCF ``source`` as ``output`` (+ .tbi) with the
    provenance header (or ``header_key`` for a variant-only policy).
    Apart from allele case, the records (including reference blocks)
    are kept as the caller wrote them."""
    header = _provenance_header(_read_header(source), provenance, header_key)
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(Path(output).parent), prefix=".wgse_gvcf_"
    ) as work:
        text = Path(work, "header.txt")
        text.write_text(header, encoding="utf-8", newline="\n")
        publish_called_vcf(
            output,
            use_compression_budget=True,
            stages=(
                ["bcftools", "reheader", "-h", str(text), source],
                ["bgzip", "-dc"],
            ),
        )


def publish_callset(staged: Path, vcf: Path, gvcf: Path) -> None:
    """Replace the indexed VCF and gVCF as one output set."""
    from wgsextract_cli.api._runtime import checkpoint
    from wgsextract_cli.core.atomic_output import publish_output_set
    from wgsextract_cli.core.variant_files import indexed_vcf_publication

    evidence, stale_evidence = indexed_vcf_publication(staged / gvcf.name, gvcf)
    calls, stale_calls = indexed_vcf_publication(staged / vcf.name, vcf)
    publish_output_set(
        {**evidence, **calls},
        retire=[*stale_evidence, *stale_calls],
        checkpoint=checkpoint,
    )


def record_gvcf(output: str) -> None:
    """Record a published gVCF and its index as result outputs, with the
    provenance its header records as the gVCF's metrics."""
    header_text = _read_header(output)
    provenance = next(
        (p for line in header_text.splitlines() if (p := evidence.parse_provenance(line))),
        None,
    )  # fmt: skip
    metrics = provenance.metrics() if provenance else None
    current_result().add_output(output, evidence.ROLE, metrics=metrics)
    current_result().add_output(output + ".tbi", evidence.INDEX_ROLE)
