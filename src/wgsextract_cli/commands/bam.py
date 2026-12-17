import gzip
import logging
import subprocess
import tempfile
import zlib
from os import fspath
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.bam import _InputParams
from wgsextract_cli.api._specs.inspect import InspectBuildParams
from wgsextract_cli.api._specs.reads import (
    ReadsConvertParams,
    ReadsIndexParams,
    ReadsMergeParams,
    ReadsSortParams,
    ReadsUnindexParams,
    ReadsUnsortParams,
)
from wgsextract_cli.commands._messages.bam import LOG_MESSAGES
from wgsextract_cli.core.alignment.metadata import read_group_records
from wgsextract_cli.core.alignment.publication import (
    alignment_format,
    guard_alignment_output,
    refuse_output_aliases,
    retired_alignment_indexes,
    staged_alignment_index,
    staged_alignment_output,
)
from wgsextract_cli.core.alignment.sambamba import run_sam_index, sambamba_crash_signal
from wgsextract_cli.core.alignment.samtools_commands import (
    SamtoolsSortLimitError,
    _use_sambamba,
    alignment_index,
    get_sam_sort_cmd,
    indexed_output,
    regular_files_bytes,
    sort_memory,
    written_index,
)
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.mimalloc import samtools_cram_executable
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.output_checks import record_alignment_output
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.pipeline_status import PipelineError
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.region_selection import is_region_file, normalized_regions
from wgsextract_cli.core.resource_estimates import (
    estimate_resources,
    preflight_resources,
)
from wgsextract_cli.core.resource_policy import (
    configured_compression_threads,
    samtools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.temp_directory import (
    configured_temp_directory,
    warn_workload_storage,
)
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    popen,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    get_bam_header,
    is_unaligned,
    resolve_reference,
    verify_paths_exist,
)
from wgsextract_cli.core.warnings import (
    check_free_space,
    get_free_space_needed,
    indexed_read_count,
    print_warning,
)

from ._bam_merge import run_merge
from ._extract_helpers import (
    BaseArgs,
    alignments_to_fastq,
    base_args,
    derive_output_path,
    named_output_path,
    region_or_gene,
    samtools_region_args,
)


def _require_input(params: _InputParams | InspectBuildParams) -> str:
    input_path = fspath(params.input)
    verify_paths_exist({"--input": input_path})
    return input_path


def _refuse_unaligned(input_path: str, cram_opt: list[str] | None, why: str) -> None:
    """Refuse an unaligned BAM (uBAM) where only an aligned file makes sense."""
    if is_unaligned(input_path, cram_opt):
        raise UsageError(f"{Path(input_path).name} is an unaligned BAM (uBAM): {why}")


_UNALIGNED_NO_COORDINATES = (
    "its reads have no coordinates to {}. Align it first ('wgsextract reads realign')."
)


def _alignment_format(path: str) -> tuple[str, str]:
    """Return (samtools format name, file extension) matching an input file."""
    return ("CRAM", ".cram") if path.lower().endswith(".cram") else ("BAM", ".bam")


def _preflight_sort_space(
    input_path: str,
    outdir: str,
    sort_type: str,
    app_name: str,
    region: str | None,
    action_key: str,
    threads: str,
) -> None:
    """Warn about, or refuse, a whole-file sort that cannot fit in outdir.

    The space and time estimates are for the whole file, so a region skips them.
    A name sort is done by `samtools collate`, which deletes each temp file as it
    writes that part of the output, so it peaks at the larger of the two.
    """
    if region:
        return
    temp_needed, final_needed = get_free_space_needed(
        Path(input_path).stat().st_size,
        sort_type,
        is_cram=input_path.lower().endswith(".cram"),
        reads=indexed_read_count(input_path, threads),
    )
    print_warning(
        "infoFreeSpace", app_name=app_name, size_gb=temp_needed, final_gb=final_needed
    )
    if sort_type == "Name":
        needed = max(temp_needed, final_needed)
    else:
        needed = temp_needed + final_needed
    scratch = configured_temp_directory()
    requirements = (
        [(scratch, temp_needed), (outdir, final_needed)]
        if scratch and Path(scratch).stat().st_dev != Path(outdir).stat().st_dev
        else [(outdir, needed)]
    )
    for directory, gigabytes in requirements:
        if not check_free_space(directory, gigabytes):
            raise WGSExtractError(
                f"Insufficient free disk space at {directory} (needs ~{gigabytes} GB)."
            )
    print_warning(action_key, threads=threads)


def _setup(
    params: ReadsSortParams | ReadsConvertParams,
    *,
    sort: bool = False,
) -> tuple[str, BaseArgs, str | None]:
    """The input, its resources and reference, and the region or gene's
    coordinates."""
    assert params.input is not None
    verify_dependencies(["samtools"])
    log_dependency_info(["samtools"])
    base = base_args(
        params.input,
        ref=params.ref,
        outdir=params.outdir,
        threads=params.threads,
        memory=getattr(params, "memory", None),
        region=params.region,
        stage="sort" if sort else "compression",
        budget_memory=sort
        or (isinstance(params, ReadsConvertParams) and params.to == "fastq"),
    )
    region = region_or_gene(params.region, params.gene, params.input, base.ref)
    if region and not is_region_file(region):
        try:
            lengths = sequence_lengths(get_bam_header(params.input, base.cram_opt))
            region = ",".join(
                normalized_regions(region, lengths or None, brace_contigs=True)
            )
        except ValueError as exc:
            raise UsageError(f"--region: {exc}") from exc
    return fspath(params.input), base, region


def run_identify(params: InspectBuildParams) -> None:
    verify_dependencies(["samtools"])
    log_dependency_info(["samtools"])
    input_path = _require_input(params)
    logging.debug(f"Input file: {str(absolute_path(input_path))}")

    # Auto-resolve ref if a directory was provided
    resolved_ref = resolve_reference(fspath(params.ref) if params.ref else None, "")
    logging.debug(f"Resolved reference: {resolved_ref}")

    md5_sig = calculate_bam_md5(input_path, resolved_ref)
    current_result().add_metrics(reference_md5_signature=md5_sig)
    logging.info(
        LOG_MESSAGES["ref_md5_signature"].format(input=input_path, sig=md5_sig)
    )
    if params.header:
        _print_header(input_path)


def _print_header(input_path: str) -> None:
    """Print the input's header as stored (v4's Header button): --no-PG keeps
    samtools from adding its own @PG line for this very view."""
    # A CRAM header reads without its reference.
    header = run_command(
        ["samtools", "view", "-H", "--no-PG", "--", input_path], capture_output=True
    ).stdout
    if not header.strip():
        raise WGSExtractError(
            LOG_MESSAGES["header_unreadable"].format(input=input_path)
        )
    human_output(header.rstrip("\n"))


def run_sort(params: ReadsSortParams) -> None:
    input_path, base, region = _setup(params, sort=True)
    threads, memory, outdir, cram_opt, resolved_ref = base
    _refuse_unaligned(input_path, cram_opt, _UNALIGNED_NO_COORDINATES.format("sort by"))
    warn_workload_storage(outdir, resolved_ref)
    assert memory is not None
    input_bytes = regular_files_bytes([input_path])
    memory = sort_memory(threads, memory, input_bytes=input_bytes)

    fmt, ext = _alignment_format(input_path)
    preflight_resources(
        lambda: estimate_resources(
            "sort",
            input_paths=[input_path],
            output_dir=outdir,
            temp_dir=configured_temp_directory(),
            threads=threads,
            memory=memory,
            output_format=fmt,
            region=region,
        )
    )
    _preflight_sort_space(
        input_path, outdir, "Coord", "Coord Sort", region, "GenSortedBAM", threads
    )

    out_file = derive_output_path(input_path, outdir, f"_sorted{ext}")
    guard_alignment_output(
        out_file,
        *(p for p in (resolved_ref, region if is_region_file(region) else None) if p),
    )
    region_options, regions = samtools_region_args(region)
    view_cmd = ["samtools", "view", "-uh", "--no-PG", *cram_opt, *region_options,
                "--", input_path, *regions]  # fmt: skip

    def sort_and_index(*, fallback: bool = False) -> None:
        with (
            staged_alignment_output(out_file) as staged,
            tempfile.TemporaryDirectory(
                dir=configured_temp_directory() or outdir, prefix=".sort_"
            ) as tempdir,
        ):

            def sort_command(decoded_bytes: int | None = None) -> list[str]:
                return get_sam_sort_cmd(
                    staged,
                    threads,
                    memory,
                    fmt=fmt,
                    reference=resolved_ref,
                    temp_dir=tempdir,
                    write_index=fallback,
                    prefer_sambamba=not fallback,
                    input_bytes=input_bytes,
                    decoded_bytes=decoded_bytes,
                )

            try:
                sort_cmd = sort_command()
            except SamtoolsSortLimitError:
                # Compressed bytes do not bound highly compressible BAM/CRAM.
                # A BAM record is at least 36 bytes on disk; 4× covers the in-memory
                # bam1_t, its alignment padding, and the unchanged payload.
                decoded_bytes = 0
                with popen(view_cmd, stdout=subprocess.PIPE) as reader:
                    assert reader.stdout is not None
                    try:
                        while block := reader.stdout.read(4 * 1024**2):
                            decoded_bytes += 4 * len(block)
                            sort_command(decoded_bytes)
                        if reader.wait():
                            raise WGSExtractError(
                                "samtools view failed while sizing sort input."
                            )
                    finally:
                        if reader.poll() is None:
                            reader.kill()
                sort_cmd = sort_command(decoded_bytes)
            run_pipeline([view_cmd, sort_cmd], description="Coordinate sort")
            if not alignment_index(staged):
                run_sam_index(staged, threads=threads)

    logging.info(LOG_MESSAGES["sorting_file"].format(input=input_path, output=out_file))
    try:
        sort_and_index()
    except PipelineError as error:
        checkpoint()
        if len(error.failed_stages) != 1:
            raise
        ((name, code),) = error.failed_stages
        if name != "sambamba sort" or not (crash_signal := sambamba_crash_signal(code)):
            raise
        warn(
            "sort_fallback",
            f"sambamba sort crashed ({crash_signal}); retrying once with samtools sort.",
            sorter="samtools",
            failed_tool="sambamba",
            signal=crash_signal,
        )
        # Replay the view in a fresh staging directory, including a new index.
        sort_and_index(fallback=True)
    current_result().set_reference(resolved_ref)
    current_result().add_metrics(
        **record_alignment_output(out_file, "sorted_alignment")
    )


def _index_threads() -> str:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.execution_context import current
    from wgsextract_cli.core.resource_policy import stage_thread_plan
    from wgsextract_cli.core.thread_count import parse_thread_count

    threads: int | str | None = current().compression_threads
    if threads is None:
        try:
            threads = parse_thread_count(settings.get("cpu_threads"))
        except ValueError:
            pass
    return str(max(1, stage_thread_plan(threads).compression))


def run_index(params: ReadsIndexParams) -> None:
    verify_dependencies(["samtools"])
    log_dependency_info(["samtools"])
    input_path = _require_input(params)
    if params.verify:
        from wgsextract_cli.core.verify_index import verify_alignment_index

        source = Path(input_path)
        outcome = verify_alignment_index(source, touch=params.touch)
        metrics: dict[str, str | int | float | bool | None] = {
            "index_valid": outcome.valid,
            "inconclusive": outcome.inconclusive,
            "contigs_sampled": outcome.contigs_sampled,
            "timestamp_refreshed": outcome.timestamp_refreshed,
        }
        if outcome.index_path is not None:
            metrics["index_path"] = str(outcome.index_path)
        if outcome.reason:
            metrics["reason"] = outcome.reason
        current_result().add_metrics(**metrics)
        if outcome.inconclusive or outcome.valid is None:
            raise WGSExtractError(
                f"Index verification was inconclusive for {source.name}: {outcome.reason}"
            )
        if not outcome.valid:
            raise WGSExtractError(
                f"Index verification failed for {source.name}: {outcome.reason}"
            )
        assert outcome.index_path is not None
        if outcome.timestamp_refreshed:
            human_output(
                f"Verified {source.name} ({outcome.index_path.name}; "
                f"{outcome.contigs_sampled} contigs sampled): index is valid and "
                "timestamp refreshed."
            )
        elif outcome.reason:
            human_output(
                f"Verified {source.name} ({outcome.index_path.name}; "
                f"{outcome.contigs_sampled} contigs sampled): {outcome.reason}"
            )
        else:
            human_output(
                f"Verified {source.name} ({outcome.index_path.name}; "
                f"{outcome.contigs_sampled} contigs sampled): index is valid."
            )
        return
    _refuse_unaligned(input_path, None, _UNALIGNED_NO_COORDINATES.format("index"))

    print_warning("GenBAMIndex")

    logging.info(LOG_MESSAGES["indexing_file"].format(path=input_path))
    threads = configured_compression_threads()
    try:
        with staged_alignment_index(input_path) as (staged, index):
            if index.suffix == ".crai":
                run_command(
                    [
                        "samtools",
                        "index",
                        *samtools_thread_args(threads),
                        input_path,
                        staged,
                    ]
                )
            else:
                run_sam_index(input_path, threads=str(threads), index=staged)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Indexing failed: {e}") from e
    current_result().add_output(index, "alignment_index")


def run_unindex(params: ReadsUnindexParams) -> None:
    input_path = _require_input(params)
    if not Path(input_path).is_file():
        raise WGSExtractError(f"Input is not a valid file: {input_path}")

    removed = 0
    source = Path(input_path)
    indexes = dict.fromkeys(
        (
            *retired_alignment_indexes(
                source, fmt=alignment_format(source), unknown_format=True
            ),
            *(Path(input_path + suffix) for suffix in (".bai", ".crai", ".csi")),
        )
    )
    refuse_output_aliases(tuple(indexes), [source], input_indexes=False)
    for index_path in indexes:
        if index_path.exists():
            index_path.unlink()
            removed += 1
            logging.info(
                LOG_MESSAGES["delete_success"].format(filename=index_path.name)
            )
    current_result().add_metrics(removed_indexes=removed)


def run_unsort(params: ReadsUnsortParams) -> None:
    """Name-sort a copy: mates side by side, as in an interleaved FASTQ, and
    SO:queryname in its header. Relabelling a coordinate-sorted file unsorted
    would leave its mates apart."""
    verify_dependencies(["samtools"])
    log_dependency_info(["samtools"])
    input_path = fspath(params.input)
    threads, memory, outdir, cram_opt, resolved_ref = base_args(
        input_path,
        ref=params.ref,
        outdir=params.outdir,
        threads=None,
        memory=None,
        stage="sort",
    )
    _refuse_unaligned(input_path, cram_opt, "its reads are in read-name order already.")
    warn_workload_storage(outdir, resolved_ref)
    assert memory is not None
    memory = sort_memory(threads, memory, input_bytes=regular_files_bytes([input_path]))

    fmt, ext = _alignment_format(input_path)
    preflight_resources(
        lambda: estimate_resources(
            "sort",
            input_paths=[input_path],
            output_dir=outdir,
            temp_dir=configured_temp_directory(),
            threads=threads,
            memory=memory,
            output_format=fmt,
        )
    )
    # samtools sort keeps its spill files until the output is written, like
    # the coordinate sort.
    _preflight_sort_space(
        input_path, outdir, "Coord", "Name Sort", None, "GenSortedBAM", threads
    )

    out_file = derive_output_path(input_path, outdir, f"_unsorted{ext}")
    if resolved_ref:
        guard_alignment_output(out_file, resolved_ref)
    logging.info(
        LOG_MESSAGES["converting_file"].format(input=input_path, output=out_file)
    )
    view_t, sort_t = split_pipeline_threads(threads, (1, 3), caps=(4, None))
    view_cmd = [
        "samtools",
        "view",
        "-uh",
        "--no-PG",
        *samtools_thread_args(view_t),
        *cram_opt,
        input_path,
    ]
    with (
        staged_alignment_output(out_file, indexed=False) as staged,
        tempfile.TemporaryDirectory(
            dir=configured_temp_directory() or outdir, prefix=".sort_"
        ) as tempdir,
    ):
        # contract: -N is Picard/GATK queryname order (strcmp), the order of
        # uBAMs (reads convert --to ubam) and what GATK's tools check for.
        sort_cmd = [
            "samtools",
            "sort",
            "-N",
            *samtools_thread_args(sort_t),
            "-m",
            memory,
        ]
        sort_cmd += ["-T", str(Path(tempdir, "sort")), "-O", fmt]
        if fmt == "CRAM" and resolved_ref:
            sort_cmd += ["--reference", resolved_ref]
        run_pipeline(
            [view_cmd, sort_cmd + ["-o", staged, "-"]], description="Name sort"
        )
    current_result().set_reference(resolved_ref)
    current_result().add_metrics(
        **record_alignment_output(out_file, "unsorted_alignment")
    )


def validate_crai_order(crai_path: Path) -> None:
    """Reject an inline ``--write-index`` CRAI whose same-reference containers
    have descending start coordinates (matching HTSlib ``cram_index.c``)."""
    prev_ref_id = -2
    prev_start = 0
    cur_offset: int | None = None
    cur_ref_id: int | None = None
    cur_min_start = 0

    def _flush_container() -> None:
        nonlocal prev_ref_id, prev_start
        if cur_offset is None:
            return
        if cur_ref_id is not None and cur_ref_id >= 0:
            if prev_ref_id == cur_ref_id and cur_min_start < prev_start:
                raise WGSExtractError(
                    "CRAM file is not sorted by chromosome / position; "
                    "cannot publish CRAM index."
                )
            prev_ref_id = cur_ref_id
            prev_start = cur_min_start
        else:
            prev_ref_id = -2
            prev_start = 0

    try:
        with gzip.open(crai_path, "rt", encoding="ascii") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) < 6:
                    raise ValueError("Malformed CRAI entry.")
                ref_id = int(parts[0])
                start = int(parts[1])
                offset = int(parts[3])
                if cur_offset != offset:
                    _flush_container()
                    cur_offset = offset
                    cur_ref_id = ref_id
                    cur_min_start = start
                elif cur_ref_id != ref_id:
                    cur_ref_id = -2
                elif start < cur_min_start:
                    cur_min_start = start
            _flush_container()
    except WGSExtractError:
        raise
    except (OSError, EOFError, zlib.error, ValueError) as exc:
        raise WGSExtractError(f"Invalid CRAM index {crai_path}: {exc}") from exc


def run_to_cram(params: ReadsConvertParams) -> None:
    from wgsextract_cli.core.execution_context import current

    input_path, base, region = _setup(params)
    threads, _, outdir, cram_opt, resolved_ref = base
    cram_version = params.cram_version or "3.0"

    preflight_resources(
        lambda: estimate_resources(
            "to-cram",
            input_paths=[input_path],
            output_dir=outdir,
            threads=threads,
            output_format="CRAM",
            reference=resolved_ref,
            region=region,
        )
    )
    print_warning("BAMtoCRAM", threads=threads)

    out_file = derive_output_path(input_path, outdir, ".cram")
    guard_alignment_output(
        out_file,
        *(p for p in (resolved_ref, region if is_region_file(region) else None) if p),
    )
    logging.info(
        LOG_MESSAGES["converting_file"].format(input=input_path, output=out_file)
    )
    encoder = samtools_cram_executable(
        params.mimalloc, version=cram_version, reference=resolved_ref
    )
    preserve_tags = (
        ["--output-fmt-option", "store_md=1", "--output-fmt-option", "store_nm=1"]
        if current().server_job
        else []
    )
    try:
        with staged_alignment_output(out_file) as staged:
            region_options, regions = samtools_region_args(region)
            run_command(
                [
                    encoder,
                    "view",
                    "-Ch",
                    "--write-index",
                    "--output-fmt-option",
                    f"version={cram_version}",
                    *preserve_tags,
                    *cram_opt,
                    "-@",
                    threads,
                    "-o",
                    indexed_output(staged),
                    *region_options,
                    "--",
                    input_path,
                    *regions,
                ]
            )
            validate_crai_order(Path(written_index(staged)))
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Conversion to CRAM failed: {e}") from e
    current_result().set_reference(resolved_ref)
    current_result().add_metrics(**record_alignment_output(out_file, "alignment"))


def run_to_bam(params: ReadsConvertParams) -> None:
    input_path, base, region = _setup(params)
    threads, _, outdir, cram_opt, resolved_ref = base

    preflight_resources(
        lambda: estimate_resources(
            "to-bam",
            input_paths=[input_path],
            output_dir=outdir,
            threads=threads,
            output_format="BAM",
            region=region,
        )
    )
    print_warning("CRAMtoBAM", threads=threads)

    out_file = derive_output_path(input_path, outdir, ".bam")
    guard_alignment_output(
        out_file,
        *(p for p in (resolved_ref, region if is_region_file(region) else None) if p),
    )
    logging.info(
        LOG_MESSAGES["converting_file"].format(input=input_path, output=out_file)
    )
    try:
        with staged_alignment_output(out_file) as staged:
            region_options, regions = samtools_region_args(region)
            if _use_sambamba():
                run_command(
                    ["samtools", "view", "-bh", *cram_opt, "-@", threads, "-o", staged]
                    + [*region_options, "--", input_path, *regions]
                )
                run_sam_index(staged, threads=threads)
            else:
                run_command(
                    [
                        "samtools",
                        "view",
                        "-bh",
                        "--write-index",
                        *cram_opt,
                        "-@",
                        threads,
                        "-o",
                        indexed_output(staged),
                    ]
                    + [*region_options, "--", input_path, *regions]
                )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Conversion to BAM failed: {e}") from e
    current_result().set_reference(resolved_ref)
    current_result().add_metrics(**record_alignment_output(out_file, "alignment"))


def run_unalign(params: ReadsConvertParams) -> None:
    input_path, base, region = _setup(params)
    threads, memory, outdir, cram_opt, resolved_ref = base
    assert memory is not None

    _preflight_sort_space(
        input_path, outdir, "Name", "Name Sort", region, "ButtonUnalignBAM", threads
    )

    read_groups = _read_groups(get_bam_header(input_path) or "")
    if len(read_groups) > 1:
        # FASTQ has nowhere to keep them; aligning the FASTQs makes one group.
        warn(
            "read_groups_mixed",
            f"{input_path} has {len(read_groups)} read groups "
            f"({', '.join(read_groups)}); the FASTQs mix them. Use "
            "'wgsextract reads convert --to ubam' to keep each read's group.",
            read_groups=len(read_groups),
        )

    logging.info(LOG_MESSAGES["unaligning_reads"])
    stem = input_stem(input_path)
    fastqs = {
        "fastq_r1": named_output_path(
            fspath(params.r1) if params.r1 else f"{stem}_R1.fastq.gz", outdir
        ),
        "fastq_r2": named_output_path(
            fspath(params.r2) if params.r2 else f"{stem}_R2.fastq.gz", outdir
        ),
    }
    if params.se:
        fastqs["fastq_single"] = named_output_path(params.se, outdir)
    refuse_output_aliases(
        list(fastqs.values()),
        [
            p
            for p in (
                input_path,
                resolved_ref,
                region if is_region_file(region) else None,
            )
            if p
        ],
    )
    alignments_to_fastq(
        input_path,
        fastqs["fastq_r1"],
        fastqs["fastq_r2"],
        threads=threads,
        memory=memory,
        temp_parent=outdir,
        cram_opt=cram_opt,
        region=region,
        out_other=fastqs.get("fastq_single"),
    )
    for role, path in fastqs.items():
        current_result().add_output(path, role)
    current_result().add_metrics(read_groups=len(read_groups))


def run_convert(params: ReadsConvertParams) -> None:
    if params.to == "cram":
        run_to_cram(params)
    elif params.to == "bam":
        run_to_bam(params)
    elif params.to == "fastq":
        run_unalign(params)
    else:
        from ._bam_ubam import run_to_ubam

        run_to_ubam(params)


def _read_groups(header: str) -> dict[str, str]:
    """@RG lines keyed by ID."""
    return {
        value: line
        for line, fields in read_group_records(header)
        for tag, value in fields
        if tag == "ID"
    }


cmd_convert = cli_handler(ReadsConvertParams, run_convert)
cmd_sort = cli_handler(ReadsSortParams, run_sort)
cmd_index = cli_handler(ReadsIndexParams, run_index)
cmd_unindex = cli_handler(ReadsUnindexParams, run_unindex)
cmd_unsort = cli_handler(ReadsUnsortParams, run_unsort)
cmd_build = cli_handler(InspectBuildParams, run_identify)
cmd_merge = cli_handler(ReadsMergeParams, run_merge)
