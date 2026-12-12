from __future__ import annotations

import contextlib
import gzip
import logging
import subprocess
import tempfile
import time
from array import array
from bisect import bisect_left, bisect_right
from concurrent.futures import Future
from functools import partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, TextIO

from wgsextract_cli.core import ultima
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.bgzf import bgzip_command
from wgsextract_cli.core.download_progress import CancelEvent
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.imputed_vcf import (
    LOW_CONFIDENCE_FILTER,
    describe,
    imputation_info,
)
from wgsextract_cli.core.microarray.quality import quality_policy
from wgsextract_cli.core.progress import ContigProgress
from wgsextract_cli.core.resource_policy import (
    bcftools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.stop import completed
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
    match_chromosome_name,
    vcf_header_chromosomes,
    vcf_index_chromosomes,
)
from wgsextract_cli.core.variant_sample import (
    ensure_sample_vcf_indexed,
    subset_vcf_sample,
)

from .combined import _command_lines, _fasta_chromosomes, _open_text

if TYPE_CHECKING:
    from wgsextract_cli.api._specs.microarray import MicroarrayParams

# Reads with MAPQ under 10 could belong elsewhere in the genome. With them, a
# marker where every read has MAPQ 0 (a duplicated region, or ALT-unaware
# alignment) is called homozygous reference with no evidence; without them it
# is a no-call. On a real genome against its own chip, chr1-3: 99.54% -> 99.84%
# agreement, 0.7% fewer markers called.
MPILEUP_ARGS = ["-B", "-I", "-C", "50", "-q", "10"]


def targeted_genotype_pipeline(
    input_path: str,
    ref_fasta: str,
    region_args: list[str],
    mpileup_args: list[str],
    ploidy_args: list[str],
    output_args: list[str],
    *,
    targets_file: str | None = None,
    include_indels: bool = False,
) -> list[list[str]]:
    """The microarray caller, optionally retaining sequence-defined indels."""
    if include_indels:
        mpileup_args = [arg for arg in mpileup_args if arg != "-I"]
    targets_args = ["--targets-file", targets_file] if targets_file else []
    return [
        ["bcftools", "mpileup", *region_args, *mpileup_args, "-f", ref_fasta]
        + [*targets_args, input_path],
        ["bcftools", "call", *ploidy_args, "-m"]
        + ([] if include_indels else ["-V", "indels"])
        + output_args,
    ]


def split_snps_by_chrom(ref_vcf_tab: str, outdir: str) -> dict[str, str]:
    """Splits the master SNP list into per-chromosome files for parallel processing."""
    chrom_files: dict[str, str] = {}

    # We use tabix to list chromosomes efficiently if possible
    try:
        # Get list of chromosomes from the index
        res = run_command(["tabix", "-l", ref_vcf_tab], capture_output=True)
        chroms = res.stdout.strip().splitlines()

        for chrom in chroms:
            chrom_out = str(Path(outdir, f"snps_{chrom}.tab"))
            # tabix extraction is very fast
            with open(chrom_out, "w", encoding="utf-8", newline="\n") as f:
                run_command(["tabix", ref_vcf_tab, chrom], stdout=f)
            chrom_files[chrom] = chrom_out

    except (
        OSError,
        gzip.BadGzipFile,
        subprocess.SubprocessError,
        WGSExtractError,
    ) as e:
        logging.warning(
            f"Failed to split SNPs using tabix: {e}. Falling back to linear scan."
        )
        # Fallback: one linear scan, one open handle per chromosome.
        chrom_files.clear()
        with contextlib.ExitStack() as stack:
            handles: dict[str, TextIO] = {}
            f_in = stack.enter_context(_open_text(ref_vcf_tab))
            for line in f_in:
                if line.startswith("#"):
                    continue
                chrom = line.split("\t", 1)[0]
                if chrom not in handles:
                    chrom_files[chrom] = str(Path(outdir, f"snps_{chrom}.tab"))
                    handles[chrom] = stack.enter_context(
                        open(chrom_files[chrom], "w", encoding="utf-8", newline="\n")
                    )
                handles[chrom].write(line)

    return chrom_files


def _target_tab_chromosomes(ref_vcf_tab: str) -> list[str]:
    try:
        res = run_command(["tabix", "-l", ref_vcf_tab], capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        logging.debug(f"Could not list target chromosomes for {ref_vcf_tab}: {e}")
        return []
    return [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]


def _report_contig(progress: ContigProgress, chrom: str, future: Future[Any]) -> None:
    if not future.cancelled() and future.exception() is None:
        progress.done(chrom)


def _parallel_contigs(
    params: MicroarrayParams,
    threads: str,
    ref_vcf_tab: str,
    input_chroms: list[str] | None,
) -> list[str]:
    """Target contigs to call in separate workers, in alignment order, or none
    for one stream: parallel calling is the default with more than one thread."""
    parallel = params.parallel
    if parallel is None:
        parallel = int(threads) > 1
    if not parallel or params.region or not input_chroms:
        return []
    if not alignment_index(str(params.input)):
        logging.info("Calling serially: per-chromosome calling needs an index.")
        return []
    targets = set(_target_tab_chromosomes(ref_vcf_tab))
    contigs = [chrom for chrom in input_chroms if chrom in targets]
    return contigs if len(contigs) > 1 else []


def _normalize_region_args_for_input(
    region_args: list[str], input_chroms: list[str]
) -> list[str]:
    if len(region_args) != 2 or region_args[0] != "-r":
        return region_args

    from wgsextract_cli.core.region_selection import bcftools_region_args

    return bcftools_region_args(region_args[1], lengths=dict.fromkeys(input_chroms))


def _alignment_chromosomes(input_path: str, ref_fasta: str) -> list[str]:
    header = get_bam_header(input_path, ref_fasta)
    chroms: list[str] = []
    for line in header.splitlines():
        if not line.startswith("@SQ"):
            continue
        for field in line.split("\t")[1:]:
            if field.startswith("SN:"):
                chroms.append(field.removeprefix("SN:"))
                break
    return chroms


def _prepare_vcf_target_tab_for_input(
    ref_vcf_tab: str,
    input_vcf: str,
    outdir: str,
    input_chroms: list[str] | None = None,
) -> str:
    """Return a target tab whose chromosome names match the input."""
    if input_chroms is None:
        input_chroms = vcf_index_chromosomes(input_vcf)
    target_chroms = _target_tab_chromosomes(ref_vcf_tab)
    if not input_chroms or not target_chroms:
        return ref_vcf_tab

    input_chrom_set = set(input_chroms)
    chrom_map = {
        chrom: matched
        for chrom in target_chroms
        if (matched := match_chromosome_name(chrom, input_chrom_set))
    }
    if not chrom_map or all(chrom_map.get(chrom) == chrom for chrom in target_chroms):
        return ref_vcf_tab

    normalized_tab = str(Path(outdir, "input_chrom_targets.tab"))
    with (
        _open_text(ref_vcf_tab) as source,
        open(normalized_tab, "w", encoding="utf-8", newline="\n") as destination,
    ):
        for line in source:
            if line.startswith("#") or not line.strip():
                destination.write(line)
                continue
            parts = line.rstrip("\n").split("\t")
            if not parts:
                continue
            mapped_chrom = chrom_map.get(parts[0])
            if not mapped_chrom:
                continue
            parts[0] = mapped_chrom
            destination.write("\t".join(parts) + "\n")

    normalized_tab_gz = normalized_tab + ".gz"
    run_command(bgzip_command("-f", normalized_tab))
    run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", normalized_tab_gz])
    logging.info(
        "Normalized microarray target chromosome names to match input "
        f"({len(chrom_map)} contigs)."
    )
    return normalized_tab_gz


def process_chrom(
    chrom: str,
    snp_file: str,
    chrom_tmp_dir: str,
    ref_fasta: str,
    ref_vcf_tab: str,
    ploidy_args: list[str],
    input_path: str,
    mpileup_args: list[str],
    call_format_args: list[str] | None = None,
    cancel_event: CancelEvent | None = None,
) -> tuple[str, tuple[int, ...]]:
    """Call one chromosome; returns its annotated VCF and deep site positions."""
    logging.debug(f"Processing chromosome {chrom}...")
    annotated = str(Path(chrom_tmp_dir, f"{chrom}_ann.vcf.gz"))
    _call_annotated(
        ["-r", chrom],
        snp_file,
        annotated,
        f"Variant calling and annotation for {chrom}",
        ref_fasta=ref_fasta,
        ref_vcf_tab=ref_vcf_tab,
        ploidy_args=ploidy_args,
        input_path=input_path,
        mpileup_args=mpileup_args,
        call_format_args=call_format_args or [],
        cancel_event=cancel_event,
    )
    return annotated, _deep_positions(annotated)


def _call_annotated(
    region_args: list[str],
    targets_file: str,
    output: str,
    description: str,
    *,
    ref_fasta: str,
    ref_vcf_tab: str,
    ploidy_args: list[str],
    input_path: str,
    mpileup_args: list[str],
    call_format_args: list[str],
    annotate_threads: int | str = 1,
    cancel_event: CancelEvent | None = None,
) -> None:
    # Keep both VCF text round-trips so QUAL rounding matches serial.
    run_pipeline(
        [
            *targeted_genotype_pipeline(
                input_path,
                ref_fasta,
                region_args,
                mpileup_args,
                ploidy_args,
                [*call_format_args, "-Ov"],
                targets_file=targets_file,
            ),
            [
                "bcftools",
                "annotate",
                *bcftools_thread_args(annotate_threads),
                "-a",
                ref_vcf_tab,
                "-c",
                "CHROM,POS,ID",
                "-Oz",
                "-o",
                output,
                "-",
            ],
        ],
        stdout=subprocess.DEVNULL,
        description=description,
        cancel_event=cancel_event,
        stderr_dir=Path(output).parent,
        fail_fast=True,
    )


# htslib's errmod_cal randomly subsamples a site with more than 255 bases,
# drawing from one random stream that bcftools mpileup seeds once per process.
# Its INFO/DP counts every read before the base-quality filter, so it is never
# below the number of bases sampled from.
SUBSAMPLED_DEPTH = 255
# Lead-in bases before each deep target site so mpileup's pileup depth cap
# reproduces the exact reads kept by a full-chromosome serial scan.
_DEEP_LEAD_IN = 10_000


def _deep_positions(vcf: str) -> tuple[int, ...]:
    """Sorted positions whose likelihoods depend on the random stream."""
    result = run_command(
        ["bcftools", "query", "-i", f"INFO/DP>{SUBSAMPLED_DEPTH}", "-f", "%POS\\n"]
        + [vcf],
        capture_output=True,
    )
    return tuple(sorted({int(pos) for pos in (result.stdout or "").split()}))


def _deep_windows(
    deep: dict[str, tuple[int, ...]], *, lead_in: int = _DEEP_LEAD_IN
) -> dict[str, list[tuple[int, int]]]:
    """Disjoint, merged 1-based lead-in windows covering every deep site."""
    windows: dict[str, list[tuple[int, int]]] = {}
    for chrom, positions in deep.items():
        merged: list[tuple[int, int]] = []
        for pos in positions:
            start = max(1, pos - lead_in)
            if merged and start <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], pos))
            else:
                merged.append((start, pos))
        windows[chrom] = merged
    return windows


def _record_info_dp(line: str) -> str | None:
    fields = line.split("\t", 8)
    if len(fields) < 8:
        return None
    for item in fields[7].split(";"):
        if item.startswith("DP="):
            return item[3:]
    return None


def _partition_vcf_records(
    vcf: str, contigs: dict[str, list[tuple[int, int]]]
) -> dict[str, list[str]]:
    by_chrom: dict[str, list[str]] = {chrom: [] for chrom in contigs}
    with gzip.open(vcf, "rt", encoding="utf-8", newline="\n") as source:
        for line in source:
            if line.startswith("#"):
                continue
            chrom = line.split("\t", 1)[0]
            if chrom in by_chrom:
                by_chrom[chrom].append(line)
    return by_chrom


def _verify_first_contig_windows(
    chunk_path: str,
    windows: list[tuple[int, int]],
    replayed: list[str],
    *,
    verify_content: bool,
) -> bool:
    """Confirm the first deep contig's replay matches its worker (no rewrite)."""
    w_idx = 0
    r_idx = 0
    with gzip.open(chunk_path, "rt", encoding="utf-8", newline="\n") as source:
        for line in source:
            if line.startswith("#"):
                continue
            pos = int(line.split("\t", 2)[1])
            while w_idx < len(windows) and pos > windows[w_idx][1]:
                w_idx += 1
            if w_idx >= len(windows):
                break
            if pos < windows[w_idx][0]:
                continue
            if r_idx >= len(replayed):
                return False
            rep = replayed[r_idx]
            r_idx += 1
            if verify_content:
                if rep != line:
                    return False
            elif int(rep.split("\t", 2)[1]) != pos:
                return False
    return r_idx == len(replayed)


def _splice_contig_windows(
    chrom: str,
    chunk_path: str,
    windows: list[tuple[int, int]],
    replayed: list[str],
    deep_set: frozenset[int],
    work_dir: str,
    *,
    verify: bool,
    bgzip_threads: int,
    cancel_event: CancelEvent | None = None,
    abort_event: Event | None = None,
) -> tuple[bool, Path | None]:
    """Stream-splice ``replayed`` records inside ``windows`` into a new BGZF."""
    staged = Path(work_dir, f"{chrom}_deep.vcf.gz")
    w_idx = 0
    r_idx = 0
    ok = True
    with (
        gzip.open(chunk_path, "rt", encoding="utf-8", newline="\n") as source,
        staged.open("wb") as out_fh,
        tempfile.TemporaryFile() as err_fh,
    ):
        proc = popen(
            bgzip_command("-c", threads=bgzip_threads),
            stdin=subprocess.PIPE,
            stdout=out_fh,
            stderr=err_fh,
        )
        assert proc.stdin is not None
        try:
            for line in source:
                if (cancel_event is not None and cancel_event.is_set()) or (
                    abort_event is not None and abort_event.is_set()
                ):
                    ok = False
                    break
                if line.startswith("#"):
                    proc.stdin.write(line.encode("utf-8"))
                    continue
                pos = int(line.split("\t", 2)[1])
                while w_idx < len(windows) and pos > windows[w_idx][1]:
                    w_idx += 1
                if (
                    w_idx < len(windows)
                    and windows[w_idx][0] <= pos <= windows[w_idx][1]
                ):
                    if r_idx >= len(replayed):
                        ok = False
                        break
                    rep = replayed[r_idx]
                    r_idx += 1
                    if int(rep.split("\t", 2)[1]) != pos:
                        ok = False
                        break
                    if verify:
                        if pos in deep_set:
                            if _record_info_dp(rep) != _record_info_dp(line):
                                ok = False
                                break
                        elif rep != line:
                            ok = False
                            break
                    proc.stdin.write(rep.encode("utf-8"))
                else:
                    proc.stdin.write(line.encode("utf-8"))
            if ok and r_idx != len(replayed):
                ok = False
        except BaseException:
            ok = False
            raise
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if not ok and proc.poll() is None:
                proc.kill()
            code = proc.wait()
        if ok and code != 0:
            err_fh.seek(0)
            detail = err_fh.read().decode(errors="replace").strip()[-2000:]
            staged.unlink(missing_ok=True)
            raise WGSExtractError(
                f"Compressing recalled deep sites on {chrom} failed (exit {code}): {detail}"
            )
    if not ok:
        staged.unlink(missing_ok=True)
        return False, None
    return True, staged


def _replay_deep_windows(
    deep: dict[str, tuple[int, ...]],
    windows: dict[str, list[tuple[int, int]]],
    chunks: dict[str, str],
    work_dir: str,
    *,
    tag: str,
    verify: bool,
    workers: int,
    threads: str,
    ref_fasta: str,
    ref_vcf_tab: str,
    ploidy_args: list[str],
    input_path: str,
    mpileup_args: list[str],
    call_format_args: list[str],
    cancel_event: CancelEvent | None = None,
) -> tuple[bool, str | None]:
    """Replay ``windows`` in one stream and parallel-splice into ``chunks``."""
    regions_file = Path(work_dir, f"deep_{tag}_regions.tsv")
    regions_file.write_text(
        "".join(
            f"{chrom}\t{start}\t{end}\n"
            for chrom, spans in windows.items()
            for start, end in spans
        ),
        encoding="utf-8",
        newline="\n",
    )
    annotated = str(Path(work_dir, f"deep_{tag}_ann.vcf.gz"))
    _call_annotated(
        ["-R", str(regions_file)],
        ref_vcf_tab,
        annotated,
        "Variant calling and annotation for deep sites",
        ref_fasta=ref_fasta,
        ref_vcf_tab=ref_vcf_tab,
        ploidy_args=ploidy_args,
        input_path=input_path,
        mpileup_args=mpileup_args,
        call_format_args=call_format_args,
        annotate_threads=threads,
        cancel_event=cancel_event,
    )
    by_chrom = _partition_vcf_records(annotated, windows)
    chroms = list(deep)
    first_chrom = chroms[0]
    to_splice = chroms[1:]
    splice_workers = max(1, min(workers, len(chroms)))
    per_worker_bgzip = max(1, int(threads) // max(1, min(workers, len(to_splice))))
    staged_paths: dict[str, Path] = {}
    failed_chrom: str | None = None
    abort = Event()

    with ContextThreadPoolExecutor(max_workers=splice_workers) as executor:
        futures: dict[Future[tuple[bool, Path | None]], str] = {}
        futures[
            executor.submit(
                lambda: (
                    _verify_first_contig_windows(
                        chunks[first_chrom],
                        windows[first_chrom],
                        by_chrom[first_chrom],
                        verify_content=verify,
                    ),
                    None,
                )
            )
        ] = first_chrom
        for chrom in to_splice:
            futures[
                executor.submit(
                    _splice_contig_windows,
                    chrom,
                    chunks[chrom],
                    windows[chrom],
                    by_chrom[chrom],
                    frozenset(deep[chrom]),
                    work_dir,
                    verify=verify,
                    bgzip_threads=per_worker_bgzip,
                    cancel_event=cancel_event,
                    abort_event=abort,
                )
            ] = chrom
        try:
            for future in completed(futures):
                chrom = futures[future]
                ok, staged = future.result()
                if not ok:
                    failed_chrom = failed_chrom or chrom
                    abort.set()
                elif staged is not None:
                    staged_paths[chrom] = staged
        except BaseException:
            abort.set()
            for future in futures:
                future.cancel()
            for staged in staged_paths.values():
                staged.unlink(missing_ok=True)
            raise

    if failed_chrom is not None:
        for staged in staged_paths.values():
            staged.unlink(missing_ok=True)
        return False, failed_chrom

    # Commit in deterministic alignment order.
    for chrom in to_splice:
        move_file(str(staged_paths[chrom]), chunks[chrom])
    return True, None


def _recall_deep_contigs(
    deep: dict[str, tuple[int, ...]],
    chunks: dict[str, str],
    work_dir: str,
    *,
    ref_fasta: str,
    ref_vcf_tab: str,
    ploidy_args: list[str],
    input_path: str,
    mpileup_args: list[str],
    call_format_args: list[str],
    workers: int = 1,
    threads: str = "1",
    cancel_event: CancelEvent | None = None,
) -> None:
    """Make per-contig calls identical to one stream.

    A contig worker restarts bcftools' subsampling stream, so its deep sites
    differ from a serial run once an earlier contig has drawn from that stream.
    Only deep sites draw from it, so one process replays merged lead-in windows
    around the deep target sites in alignment order, verifies parity with the
    per-contig workers, and splices the updated records in parallel. If any
    window disagrees with the workers, falls back to replaying each deep contig
    from base 1 through its last deep site.
    """
    windows = _deep_windows(deep)
    window_count = sum(len(spans) for spans in windows.values())
    window_bases = sum(
        end - start + 1 for spans in windows.values() for start, end in spans
    )
    logging.info(
        f"Recalling {window_count} deep-site window(s) ({window_bases:,} bp) "
        f"across {len(deep)} contigs to match serial calling."
    )
    ok, _ = _replay_deep_windows(
        deep,
        windows,
        chunks,
        work_dir,
        tag="windows",
        verify=True,
        workers=workers,
        threads=threads,
        ref_fasta=ref_fasta,
        ref_vcf_tab=ref_vcf_tab,
        ploidy_args=ploidy_args,
        input_path=input_path,
        mpileup_args=mpileup_args,
        call_format_args=call_format_args,
        cancel_event=cancel_event,
    )
    if ok:
        return
    if cancel_event is not None and cancel_event.is_set():
        return
    logging.warning(
        "Deep-site replay windows disagreed with per-contig calls; "
        f"replaying {len(deep)} deep contigs up to their last deep site."
    )
    full_windows = {chrom: [(1, positions[-1])] for chrom, positions in deep.items()}
    ok, failed_chrom = _replay_deep_windows(
        deep,
        full_windows,
        chunks,
        work_dir,
        tag="full",
        verify=False,
        workers=workers,
        threads=threads,
        ref_fasta=ref_fasta,
        ref_vcf_tab=ref_vcf_tab,
        ploidy_args=ploidy_args,
        input_path=input_path,
        mpileup_args=mpileup_args,
        call_format_args=call_format_args,
        cancel_event=cancel_event,
    )
    if not ok:
        raise WGSExtractError(
            f"Recalling deep sites on {failed_chrom} produced different sites."
        )


# Reference-block ALTs: GATK, DeepVariant/bcftools, DRAGEN.
_REFERENCE_BLOCK_ALTS = {".", *SYMBOLIC_REFERENCE_ALTS}
_EXPANDED = "WGSE_EXPANDED"


def _target_positions(ref_vcf_tab: str) -> dict[str, array[int]]:
    positions: dict[str, array[int]] = {}
    with _open_text(ref_vcf_tab) as targets:
        for line in targets:
            if line.strip() and not line.startswith("#"):
                chrom, pos, *_ = line.split("\t", 2)
                positions.setdefault(chrom, array("l")).append(int(pos))
    return {chrom: array("l", sorted(p)) for chrom, p in positions.items()}


def _view_vcf_targets(
    vcf: str,
    output: Path,
    ref_vcf_tab: str,
    selection: list[str],
    outdir: str,
    *,
    sample: str | None,
    original_ref_vcf_tab: str | None,
    gvcf: bool = False,
    trim_alt_alleles: bool = False,
) -> str:
    output_type = "-Ov" if gvcf else "-Oz"
    overlap = ["--targets-overlap", "1"] if gvcf else []

    def targets(chroms: list[str] | None = None) -> list[str]:
        nonlocal ref_vcf_tab
        if chroms is not None and original_ref_vcf_tab is not None:
            ref_vcf_tab = _prepare_vcf_target_tab_for_input(
                original_ref_vcf_tab, vcf, outdir, chroms
            )
        return ["--targets-file", ref_vcf_tab, *overlap, *selection]

    if sample:
        subset_vcf_sample(
            vcf,
            sample,
            output,
            selection=targets,
            output_type=output_type,
            trim_alt_alleles=trim_alt_alleles,
        )
    else:
        run_command(
            ["bcftools", "view", *targets()]
            + (["--trim-alt-alleles"] if trim_alt_alleles else [])
            + [output_type, "-o", output, vcf]
        )
    return ref_vcf_tab


def _expand_gvcf_targets(
    gvcf: str,
    out_vcf: str,
    *,
    ref_vcf_tab: str,
    ref_fasta: str,
    selection: list[str],
    outdir: str,
    threads: str = "1",
    trim_alt_alleles: bool = True,
    sample: str | None = None,
    original_ref_vcf_tab: str | None = None,
) -> str:
    """Write the gVCF's call at every target it covers. A reference block
    covering targets becomes one record per target (a 0/0 or ./. call with the
    FASTA's base as REF). When the SNP exporter disables trimming, variant
    records retain their ALTs to distinguish indels from reference records.
    Targets no record covers stay uncalled. Only target positions are
    expanded: a whole-genome gVCF's blocks span billions of bases."""
    from wgsextract_cli.core.reference_evidence import reference_depth

    fasta_chroms = _fasta_chromosomes(ref_fasta)
    fasta_names: dict[str, str | None] = {}
    expanded = 0
    with tempfile.TemporaryDirectory(
        prefix="gVCF_", dir=scratch_parent(outdir)
    ) as work:
        overlapping = Path(work, "overlapping.vcf")
        records = Path(work, "records.vcf")
        regions = Path(work, "regions.txt")
        ref_vcf_tab = _view_vcf_targets(
            gvcf,
            overlapping,
            ref_vcf_tab,
            selection,
            outdir,
            sample=sample,
            original_ref_vcf_tab=original_ref_vcf_tab,
            gvcf=True,
            trim_alt_alleles=trim_alt_alleles,
        )
        targets = _target_positions(ref_vcf_tab)
        # A variant record overlapping a block (DRAGEN writes some) outranks it.
        called: dict[str, set[int]] = {}
        with overlapping.open(encoding="utf-8") as source:
            for line in source:
                if not line.startswith("#"):
                    chrom, start, _, _, alt, _, _, info, _ = line.split("\t", 8)
                    if alt not in _REFERENCE_BLOCK_ALTS or "END=" not in info:
                        called.setdefault(chrom, set()).add(int(start))
        # Pass 1: block records per target, REF left for one samtools pass.
        with (
            overlapping.open(encoding="utf-8") as source,
            records.open("w", encoding="utf-8", newline="\n") as out,
            regions.open("w", encoding="utf-8", newline="\n") as wanted,
        ):
            depth_defined = False
            for line in source:
                if line.startswith("##FORMAT=<ID=DP,"):
                    depth_defined = True
                if line.startswith("#CHROM") and not depth_defined:
                    out.write(
                        "##FORMAT=<ID=DP,Number=1,Type=Integer,"
                        'Description="Conservative block depth">\n'
                    )
                fields = line.rstrip("\n").split("\t")
                end = None
                if not line.startswith("#") and fields[4] in _REFERENCE_BLOCK_ALTS:
                    end = next(
                        (
                            int(item[4:])
                            for item in fields[7].split(";")
                            if item.startswith("END=")
                        ),
                        None,
                    )
                if end is not None and fields[0] not in fasta_names:
                    fasta_names[fields[0]] = match_chromosome_name(
                        fields[0], fasta_chroms
                    )
                fasta_chrom = fasta_names.get(fields[0])
                if end is None or not fasta_chrom:
                    out.write(line)
                    continue
                # MIN_DP is a block-wide lower bound; DP may describe only
                # its first base and must not certify every interior target.
                formats = fields[8].split(":")
                depth = formats.index("DP") if "DP" in formats else len(formats)
                if depth == len(formats):
                    formats.append("DP")
                    fields[8] = ":".join(formats)
                block_info = dict(
                    item.partition("=")[::2] for item in fields[7].split(";")
                )
                for sample_column in range(9, len(fields)):
                    values = fields[sample_column].split(":")
                    values += ["."] * (len(formats) - len(values))
                    minimum = reference_depth(
                        block_info,
                        dict(zip(formats, values, strict=True)),
                        block=True,
                    )
                    values[depth] = str(minimum) if minimum is not None else "."
                    fields[sample_column] = ":".join(values)
                inside = targets.get(fields[0], array("l"))
                variants = called.get(fields[0], set())
                first = bisect_left(inside, int(fields[1]))
                for pos in inside[first : bisect_right(inside, end)]:
                    if pos in variants:
                        continue
                    fields[1], fields[7] = str(pos), _EXPANDED
                    out.write("\t".join(fields) + "\n")
                    wanted.write(f"{fasta_chrom}:{pos}-{pos}\n")
                    expanded += 1
        # Pass 2: fill in REF bases (faidx answers in request order).
        filled = Path(work, "filled.vcf")
        faidx = ["samtools", "faidx", "--region-file", str(regions), ref_fasta]
        bases = (
            line.strip().upper()
            for line in (_command_lines(faidx, work) if expanded else [])
            if not line.startswith(">")
        )
        with (
            records.open(encoding="utf-8") as source,
            filled.open("w", encoding="utf-8", newline="\n") as out,
        ):
            for line in source:
                fields = line.split("\t", 8)
                if len(fields) > 7 and fields[7] == _EXPANDED:
                    fields[3], fields[7] = next(bases), "."
                    line = "\t".join(fields)
                out.write(line)
        sort_t, view_t = split_pipeline_threads(threads, (1, 3))
        run_pipeline(
            [
                [
                    "bcftools",
                    "sort",
                    *bcftools_thread_args(sort_t),
                    "-T",
                    work,
                    "-Ou",
                    str(filled),
                ],
                [
                    "bcftools",
                    "view",
                    *bcftools_thread_args(view_t),
                    "--targets-file",
                    ref_vcf_tab,
                ]
                + ["--targets-overlap", "1", "-Oz", "-o", out_vcf, "-"],
            ],
            description="gVCF target expansion",
        )
    return ref_vcf_tab


def _no_call_low_confidence_imputed(
    vcf: str, outdir: str, base_name: str, *, threads: str = "1"
) -> str:
    """For a `call impute` VCF, its low-confidence genotypes as no-calls: left
    out, the kit would fill them in as homozygous reference."""
    header = run_command(["bcftools", "view", "-h", vcf], capture_output=True)
    imputed = imputation_info(header.stdout.splitlines())
    if imputed is None:
        return vcf
    warn(
        "imputed_vcf",
        f"{Path(vcf).name} is {describe(imputed)}: the kit's genotypes are "
        f"predicted from a reference panel; those marked {LOW_CONFIDENCE_FILTER} "
        "are exported as no-calls.",
        tool=imputed.get("Tool"),
        panel=imputed.get("Panel"),
    )
    out = str(Path(outdir, f"{base_name}_imputed_hits.vcf.gz"))
    run_command(
        ["bcftools", "filter", *bcftools_thread_args(threads), "--set-GTs", ".", "-e",
         f'FILTER~"{LOW_CONFIDENCE_FILTER}"', "-Oz", "-o", out, vcf]
    )  # fmt: skip
    ensure_vcf_indexed(out)
    return out


def _prepare_microarray_vcf(
    *,
    params: MicroarrayParams,
    outdir: str,
    base_name: str,
    is_vcf: bool,
    ref_vcf_tab: str,
    region_args: list[str],
    ploidy_args: list[str],
    ref_fasta: str,
    threads: str,
    start_vcf: float,
    out_vcf: str,
    input_chroms: list[str] | None = None,
    sample: str | None = None,
    gvcf: bool = False,
) -> tuple[str, str]:
    original_ref_vcf_tab = ref_vcf_tab

    try:
        if input_chroms is None:
            if is_vcf and sample:
                # Target-only selection can stream a VCF without building an index.
                input_chroms = vcf_index_chromosomes(
                    params.input
                ) or vcf_header_chromosomes(get_bam_header(params.input))
            elif is_vcf:
                ensure_vcf_indexed(str(params.input))
                input_chroms = vcf_index_chromosomes(str(params.input))
            else:
                input_chroms = _alignment_chromosomes(str(params.input), ref_fasta)

        if input_chroms:
            ref_vcf_tab = _prepare_vcf_target_tab_for_input(
                ref_vcf_tab, str(params.input), outdir, input_chroms
            )
            region_args = _normalize_region_args_for_input(region_args, input_chroms)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Microarray target normalization failed: {e}") from e

    mpileup_args = (
        []
        if is_vcf
        else [*ultima.bcftools_options(str(params.input))[0], *MPILEUP_ARGS]
    )
    policy = quality_policy(params)
    call_format_args = []
    if not is_vcf and policy.needs_fields:
        mpileup_args += ["-a", "FORMAT/DP"]
        call_format_args = ["-f", "GQ"]
    if is_vcf:
        logging.info(
            f"VCF input detected. Extracting target SNPs from {str(params.input)}..."
        )
        # Missing targets stay absent; the exporter applies the explicit
        # callability policy instead of inferring reference from absence.
        try:
            # Step 1: Get actual variants from the input VCF that match our targets
            hit_vcf = str(Path(outdir, f"{base_name}_hits.vcf.gz"))
            # Keep uncalled ALTs: trimming can turn an indel site's 0/0 into
            # an apparently explicit reference call (#1249).
            if gvcf:
                ref_vcf_tab = _expand_gvcf_targets(
                    str(params.input),
                    hit_vcf,
                    ref_vcf_tab=ref_vcf_tab,
                    ref_fasta=ref_fasta,
                    selection=region_args,
                    outdir=outdir,
                    threads=threads,
                    trim_alt_alleles=False,
                    sample=sample,
                    original_ref_vcf_tab=original_ref_vcf_tab,
                )
            else:
                ref_vcf_tab = _view_vcf_targets(
                    str(params.input),
                    Path(hit_vcf),
                    ref_vcf_tab,
                    region_args,
                    outdir,
                    sample=sample,
                    original_ref_vcf_tab=original_ref_vcf_tab,
                )
            if sample:
                ensure_sample_vcf_indexed(Path(hit_vcf))
            else:
                ensure_vcf_indexed(hit_vcf)
            hit_vcf = _no_call_low_confidence_imputed(
                hit_vcf, outdir, base_name, threads=threads
            )

            # Step 2: Since we need a complete file for the templates, we'll
            # handle the "Reference Filling" during the extraction to CombinedKit.txt
            # to save the overhead of building a massive reference-filled VCF.
            out_vcf = hit_vcf  # We use the hits for extraction
            vcf_duration = time.time() - start_vcf
            logging.info(f"VCF extraction took {vcf_duration:.2f}s")

            # For VCF input, annotation is usually already present, but we run it
            # to ensure RSIDs match our master tab file
            annotated_vcf = str(Path(outdir, f"{base_name}_annotated.vcf.gz"))
            run_command(
                [
                    "bcftools",
                    "annotate",
                    *bcftools_thread_args(threads),
                    "-a",
                    ref_vcf_tab,
                    "-c",
                    "CHROM,POS,ID",
                    "-Oz",
                    "-o",
                    annotated_vcf,
                    out_vcf,
                ]
            )
            out_vcf = annotated_vcf
            ensure_vcf_indexed(out_vcf)

        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"Microarray VCF extraction failed: {e}") from e

    elif contigs := _parallel_contigs(params, threads, ref_vcf_tab, input_chroms):
        workers = min(int(threads), len(contigs))
        logging.info(
            f"Calling {len(contigs)} chromosomes in parallel with {workers} workers..."
        )
        with tempfile.TemporaryDirectory(
            prefix="chrom_chunks_", dir=scratch_parent(outdir)
        ) as chrom_tmp_dir:
            chrom_snps = split_snps_by_chrom(ref_vcf_tab, chrom_tmp_dir)
            # Workers only drive bcftools, so threads suffice and library
            # callers need no __main__ guard; an API cancel stops their tools
            # through the shared process registry.
            stop = Event()
            progress = ContigProgress(contigs)
            with ContextThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    chrom: executor.submit(
                        process_chrom,
                        chrom,
                        chrom_snps[chrom],
                        chrom_tmp_dir,
                        ref_fasta,
                        ref_vcf_tab,
                        ploidy_args,
                        str(params.input),
                        mpileup_args,
                        call_format_args,
                        stop,
                    )
                    for chrom in contigs
                }
                for chrom, future in futures.items():
                    future.add_done_callback(partial(_report_contig, progress, chrom))
                try:
                    results = {
                        chrom: future.result() for chrom, future in futures.items()
                    }
                except BaseException:
                    stop.set()
                    for future in futures.values():
                        future.cancel()
                    raise
            vcf_chunks = {chrom: path for chrom, (path, _) in results.items()}
            deep = {chrom: pos for chrom, (_, pos) in results.items() if pos}
            # The first contig with a deep site starts the stream as serial does.
            if len(deep) > 1:
                _recall_deep_contigs(
                    deep,
                    vcf_chunks,
                    chrom_tmp_dir,
                    ref_fasta=ref_fasta,
                    ref_vcf_tab=ref_vcf_tab,
                    ploidy_args=ploidy_args,
                    input_path=str(params.input),
                    mpileup_args=mpileup_args,
                    call_format_args=call_format_args,
                    workers=workers,
                    threads=threads,
                    cancel_event=stop,
                )

            logging.info(f"Merging {len(vcf_chunks)} chromosome VCFs...")
            # Alignment order, as one stream writes it.
            run_command(
                [
                    "bcftools",
                    "concat",
                    *bcftools_thread_args(threads),
                    "--verbosity",
                    "0",
                    "-Oz",
                    "-o",
                    out_vcf,
                    *vcf_chunks.values(),
                ]  # fmt: skip
            )
        ensure_vcf_indexed(out_vcf)
        logging.info(
            f"Parallel VCF generation and annotation took {time.time() - start_vcf:.2f}s"
        )

    else:
        try:
            run_pipeline(
                targeted_genotype_pipeline(
                    str(params.input),
                    ref_fasta,
                    region_args,
                    mpileup_args,
                    ploidy_args,
                    [*call_format_args, "-Oz", "-o", out_vcf],
                    targets_file=ref_vcf_tab,
                ),
                stdout=subprocess.DEVNULL,
                description="Microarray variant calling",
            )
            ensure_vcf_indexed(out_vcf)
            logging.info(f"VCF generation took {time.time() - start_vcf:.2f}s")

            # Annotate the VCF with RSIDs from the reference tab file
            annotated_vcf = str(Path(outdir, f"{base_name}_annotated.vcf.gz"))
            logging.info(f"Annotating VCF with RSIDs from {ref_vcf_tab}...")
            start_ann = time.time()
            run_command(
                [
                    "bcftools",
                    "annotate",
                    *bcftools_thread_args(threads),
                    "-a",
                    ref_vcf_tab,
                    "-c",
                    "CHROM,POS,ID",
                    "-Oz",
                    "-o",
                    annotated_vcf,
                    out_vcf,
                ]
            )
            out_vcf = annotated_vcf
            ensure_vcf_indexed(out_vcf)
            logging.info(f"Annotation took {time.time() - start_ann:.2f}s")
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"Microarray variant calling failed: {e}") from e

    return out_vcf, original_ref_vcf_tab if is_vcf else ref_vcf_tab
