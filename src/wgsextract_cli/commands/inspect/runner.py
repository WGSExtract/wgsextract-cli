import contextlib
import csv
import io
import json
import logging
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.api._specs.qc import QcCoverageParams
from wgsextract_cli.commands.inspect._reporting import _print_detailed, _print_fast
from wgsextract_cli.commands.inspect._reporting import (
    reference_model_name as reference_model_name,
)
from wgsextract_cli.commands.inspect._tables import CHROMOSOME_TABLE as CHROMOSOME_TABLE
from wgsextract_cli.commands.inspect._tables import QC_TABLE as QC_TABLE
from wgsextract_cli.commands.inspect._tables import _export_tables
from wgsextract_cli.commands.inspect.cache import (
    info_cache_path,
    input_signature,
    legacy_cache_folders,
)
from wgsextract_cli.commands.inspect.detailed import (
    CHROMOSOME_CSV_COLUMNS,
    _detailed_metrics,
)
from wgsextract_cli.commands.inspect.metrics import (
    LONG_READ_MIN_LEN,
    SEX_INFERENCE_VERSION,
    SEX_MEASUREMENT_UNAVAILABLE,
    IdxStat,
    determine_sequencer,
    get_file_stats,
    is_long_read_library,
    long_read_lengths,
    long_read_mapped_pct,
    parse_idxstats,
    run_body_sample,
)
from wgsextract_cli.commands.inspect.ncounts import (
    n_lengths_digest,
    reference_n_lengths,
)
from wgsextract_cli.commands.inspect.reference_choice import (
    check_genome_matches,
    chosen_reference,
)
from wgsextract_cli.commands.inspect.regional import report_region
from wgsextract_cli.commands.inspect.render import (
    MAPPING_UNAVAILABLE,
    exact_mapped_read_pct,
    region_file_tag,
    sampled_mapped_bases,
    sampled_primary_share,
)
from wgsextract_cli.commands.inspect.sequencing import is_wes, screen_sequencing
from wgsextract_cli.commands.inspect.unaligned import UNALIGNED_REFERENCE
from wgsextract_cli.commands.qc import coverage as reports
from wgsextract_cli.core.alignment.health import alignment_health
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
)
from wgsextract_cli.core.command_messages.info import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.file_origin import extract_alignment_origin
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import is_fasta_path
from wgsextract_cli.core.ref_library.models import identify_reference, sequence_lengths
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.table_writer import (
    check_format,
    provenance,
)
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    header_sort_order,
    is_sorted,
    is_unaligned,
    verify_paths_exist,
)

# Invalidate read-length metrics and derived depth tables from older sampling.
BODY_SAMPLE_VERSION = 1


def _load_cache(path: str, signature: dict[str, int | str] | None) -> dict[str, Any]:
    """Load the metrics cache, discarding it unless it was built from this exact input.

    Caches written before input signatures were recorded are treated as stale.
    """
    from wgsextract_cli.core import execution_context, read_scope

    if (
        signature is None
        or not read_scope.may_follow(path)
        or not execution_context.current().share_measurements
    ):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        logging.debug(f"No cache file at {path}")
        return {}
    except (OSError, ValueError) as e:
        logging.debug(f"Ignoring unreadable cache {path}: {e}")
        return {}
    if not isinstance(data, dict) or data.get("input_signature") != signature:
        logging.debug(f"Ignoring stale cache {path} (input changed or old format)")
        return {}
    if (
        "avg_read_len" in data
        and data.get("body_sample_version") != BODY_SAMPLE_VERSION
    ):
        return {}
    if (
        data.get("gender")
        and data.get("sex_inference_version") != SEX_INFERENCE_VERSION
    ):
        return {}
    logging.debug(f"Cache file found: {path}")
    return data


def _save_cache(path: str, data: dict[str, Any]) -> bool:
    from wgsextract_cli.core import execution_context, read_scope
    from wgsextract_cli.core.results import MANIFESTS_DIR

    if not execution_context.current().share_measurements:
        logging.debug(f"Not writing metrics cache {path}: names of mixed inputs")
        return False
    if not read_scope.may_follow(path):
        logging.debug(f"Not writing metrics cache {path}: outside the allowed folders")
        return False
    try:
        cache_path = Path(path)
        if (
            cache_path.parent.name == MANIFESTS_DIR
            and cache_path.parent.parent.is_dir()
        ):
            cache_path.parent.mkdir(exist_ok=True)
        # Atomic: concurrent info calls may read the cache while one writes it.
        # Readable like the plain write it replaced: other users and tools
        # (Install Lab's oracle) read this cache.
        atomic_write(path, json.dumps(data, indent=2).encode("utf-8"), new_mode=0o666)
    except (OSError, TypeError) as exc:
        logging.warning(f"Failed to write metrics cache {path}: {exc}")
        return False
    logging.debug(f"Metrics cached to {path}")
    return True


def _missing_cram_ref_error(
    mode_label: str, ref_model: tuple[str, str], md5_sig: str | None
) -> UsageError:
    """Build a UsageError naming the missing CRAM reference when identifiable."""
    from wgsextract_cli.commands.inspect._reporting import (
        missing_reference_advice,
        reference_model_name,
    )

    model = reference_model_name(ref_model[0])
    if model and model != "Unknown":
        advice = missing_reference_advice(md5_sig, ref_model[1])
        return UsageError(
            f"--ref required for {mode_label} with CRAM: the {model} reference "
            f"is not installed. {advice} pass --ref with its FASTA."
        )
    return UsageError(f"--ref required for {mode_label} with CRAM.")


def _guess_ref_model(
    md5_sig: str | None, header: str, user_fasta: str | None
) -> tuple[str, str]:
    """Return (reference model description, suggested reference filename).

    A FASTA name counts as evidence only when the user named that FASTA; one a
    library search picked says nothing about the input.
    """
    num_sns = len(sequence_lengths(header))
    if num_sns == 0:
        return UNALIGNED_REFERENCE, ""
    model = identify_reference(header, md5_sig, user_fasta)
    if model is None:
        return f"Unknown, {num_sns} SNs", ""
    logging.debug(f"Reference identified as {model.name} by {model.evidence}")
    return model.describe(), model.fasta


_LEGACY_INT_BREADTH_RE = re.compile(r"^~?\d+\s*%$")


def _has_legacy_breadth_precision(chrom_table_csv: str) -> bool:
    """True when cached breadth strings lack two decimal digits (e.g. '100 %')."""
    for row in csv.DictReader(io.StringIO(chrom_table_csv)):
        breadth = (row.get("Breadth Coverage") or "").strip()
        if breadth and _LEGACY_INT_BREADTH_RE.match(breadth):
            return True
    return False


def _fast_metrics(
    input_p: str,
    header: str,
    md5_sig: str | None,
    resolved_ref: str | None,
    ref_model: tuple[str, str],
    unaligned: bool = False,
) -> dict[str, Any]:
    from wgsextract_cli.core.variant_files import get_file_version

    cram_opt = (
        ["-T", resolved_ref] if resolved_ref and Path(resolved_ref).is_file() else []
    )

    t0 = time.time()
    sorted_status = is_sorted(input_p, cram_opt, header=header)
    logging.debug(f"Sort check: {sorted_status} (took {time.time() - t0:.3f}s)")

    size_gb, indexed = get_file_stats(input_p)
    ref_model_str, ref_fname = ref_model

    t0 = time.time()
    sample = run_body_sample(input_p, cram_opt)
    logging.debug(f"Body sampling took {time.time() - t0:.3f}s")
    avg_len, first_qname = sample.avg_len, sample.first_qname
    # No reads could be read (a CRAM without its reference, say): what they
    # would have told us is unknown, not zero or single-end.
    unread = sample.reads == 0
    sequencer = determine_sequencer(first_qname, header)
    resolved_sequencer = None if unread and sequencer == "Unknown" else sequencer
    resolved_insert = None if unread or unaligned else sample.avg_tlen
    file_origin = extract_alignment_origin(
        header,
        first_qname=first_qname,
        sequencer=resolved_sequencer,
        filename=input_p,
        ref_model_str=ref_model_str,
        avg_read_len=None if unread else avg_len,
        is_paired=None if unread else sample.is_paired,
        avg_insert_size=resolved_insert,
    )

    return {
        "filename": Path(input_p).name,
        "md5_signature": md5_sig,
        "file_stats": {
            "sorted": sorted_status,
            "sort_order": header_sort_order(header),
            "unaligned": unaligned,
            "indexed": indexed,
            "size_gb": size_gb,
            "version": get_file_version(input_p),
        },
        "ref_model_str": ref_model_str,
        "suggested_ref_file": ref_fname,
        "body_sample_version": BODY_SAMPLE_VERSION,
        "avg_read_len": avg_len,
        "std_read_len": None if unread else sample.std_len,
        "is_paired": None if unread else sample.is_paired,
        # Unaligned reads have no template length to measure.
        "avg_insert_size": resolved_insert,
        "std_insert_size": None if unread or unaligned else sample.std_tlen,
        "read_lengths": long_read_lengths(sample)
        if not unread and is_long_read_library(avg_len, header, first_qname)
        else None,
        "sequencer": resolved_sequencer,
        "file_origin": file_origin,
        "read_sample_error": sample.error if unread else None,
        "first_qname": first_qname,
        "alignment_health": {}
        if unaligned
        else alignment_health(input_p, cram_opt[1] if cram_opt else None),
    }


def _warn_depth_needs_index(input_file: str) -> None:
    logging.warning(
        f"{Path(input_file).name} has no index, so long reads' depth is "
        "estimated from their records and overstated; index it "
        "(samtools index) to measure it."
    )


InfoLikeParams = InspectParams | QcCoverageParams


# Up to this many records, the mapped percentage is counted exactly: a
# whole-file flagstat that takes seconds and needs no sampled read starts.
EXACT_MAPPING_MAX_RECORDS = 200_000


def _mapped_reads(
    input_file: str,
    ref: str | None,
    idx_stats: Sequence[IdxStat],
    temp_parent: str,
) -> dict[str, Any] | None:
    """Long reads' mapped percentage (#338): counted when the file is small,
    else from idxstats and the primary share of records sampled through the
    index. None when it failed, so the next run tries again."""
    records = sum(s["mapped"] + s["unmapped"] for s in idx_stats)
    try:
        if records <= EXACT_MAPPING_MAX_RECORDS:
            return {
                "mapped_read_pct": exact_mapped_read_pct(input_file, ref, temp_parent),
                "mapped_read_method": f"exact, from all {records:,} records",
            }
        sampled = sampled_primary_share(input_file, ref, idx_stats, temp_parent)
    except (OSError, WGSExtractError) as e:
        logging.warning(f"Could not measure the mapped reads of {input_file}: {e}")
        return None
    if sampled is None:
        return {"mapped_read_pct": None, "mapped_read_method": MAPPING_UNAVAILABLE}
    share, starts = sampled
    return {
        "mapped_read_pct": long_read_mapped_pct(idx_stats, share),
        "mapped_read_method": f"estimate from {starts:,} sampled records",
    }


def _current_cached_metrics(
    input_file: str,
    header: str,
    resolved_ref: str | None,
    model_description: str,
    outdir: str,
    json_cache: str,
    signature: dict[str, int | str] | None,
    *,
    unaligned: bool,
    save_upgrades: bool,
) -> tuple[dict[str, Any], bool]:
    data = _load_cache(json_cache, signature)
    # Earlier releases cached beside the output folder's files, or, without
    # --outdir, beside the input or in the wgse/ folder beside it.
    for folder in (outdir, *legacy_cache_folders(input_file)):
        if data:
            break
        data = _load_cache(
            str(Path(folder, f"{Path(input_file).name}.wgse_info.json")), signature
        )
    call = data.get("sex_call")
    sex_unavailable = (
        isinstance(call, list)
        and len(call) == 3
        and call[1] == SEX_MEASUREMENT_UNAVAILABLE
    )
    # Classifying the header is cheap, so it is redone every run. A cache made
    # when it said otherwise (older detection, or a different --ref) is stale,
    # including its chromosome table, which depends on the build.
    if data and data.get("ref_model_str") != model_description:
        logging.debug(
            f"Ignoring cache {json_cache}: it was made for reference "
            f"{data.get('ref_model_str')!r}, not {model_description!r}"
        )
        data = {}
    # Older caches are assumed aligned. Discard a cache for the other file
    # kind before running the aligned-only cache migrations below.
    cached_unaligned = (data.get("file_stats") or {}).get("unaligned") is True
    if data and cached_unaligned != unaligned:
        logging.debug(
            f"Ignoring cache {json_cache}: it was made for an "
            f"{'unaligned' if cached_unaligned else 'aligned'} file"
        )
        data = {}
    # Long reads' length QC is part of the fast metrics since #338.
    if (
        data.get("avg_read_len")
        and is_long_read_library(data["avg_read_len"], header, data.get("first_qname"))
        and not data.get("read_lengths")
    ):
        logging.debug(f"Ignoring cache {json_cache}: it has no read-length QC")
        data = {}
    # Likewise the sequencer, from the cached first read name and the header.
    if data.get("avg_read_len"):
        data["sequencer"] = determine_sequencer(data.get("first_qname"), header)
    # Single-end caches written before insert size fell back to read length
    # stored 0 bp (SD=0 bp); refresh them from the cached read-length stats.
    if (
        not unaligned
        and data.get("avg_read_len")
        and data.get("is_paired") is False
        and not data.get("avg_insert_size")
    ):
        data["avg_insert_size"] = data["avg_read_len"]
        data["std_insert_size"] = data.get("std_read_len", 0)
        if save_upgrades:
            _save_cache(json_cache, data)

    if (
        not unaligned
        and data.get("avg_read_len")
        and "map_quality" not in data.get("alignment_health", {})
    ):
        # A cache from before these checks (or the quality ones) existed.
        cram_ref = (
            resolved_ref if resolved_ref and Path(resolved_ref).is_file() else None
        )
        data["alignment_health"] = alignment_health(input_file, cram_ref)
        if save_upgrades:
            _save_cache(json_cache, data)

    # Derive file_origin after all cache migrations so insert_size matches top-level metrics.
    if data.get("avg_read_len"):
        data["file_origin"] = extract_alignment_origin(
            header,
            first_qname=data.get("first_qname"),
            sequencer=data.get("sequencer"),
            filename=input_file,
            ref_model_str=model_description,
            avg_read_len=data.get("avg_read_len"),
            is_paired=data.get("is_paired"),
            avg_insert_size=None if unaligned else data.get("avg_insert_size"),
        )

    return data, sex_unavailable


def _unaligned_info(
    data: dict[str, Any],
    input_file: str,
    header: str,
    md5_sig: str | None,
    resolved_ref: str | None,
    ref_model: tuple[str, str],
    *,
    detailed: bool,
    as_csv: bool,
    ignored_tables: bool,
) -> None:
    """Report an unaligned BAM (uBAM): its reads, sequencer and file state.
    With no alignments there is no chromosome table, depth, sex or coverage;
    detailed info adds the read count, from the whole file, and its CSV is
    the table's header with no rows. ``data`` is the cache, updated in place."""
    if not data.get("avg_read_len") or not data["file_stats"].get("unaligned"):
        data.clear()
        data.update(
            _fast_metrics(
                input_file, header, md5_sig, resolved_ref, ref_model, unaligned=True
            )
        )
    # The cache migrations above fill these for aligned reads (a single-end
    # insert size from the read length); unaligned reads have none.
    data.update(avg_insert_size=None, std_insert_size=None, alignment_health={})
    if isinstance(data.get("file_origin"), dict):
        data["file_origin"].pop("insert_size", None)
    if ignored_tables:
        logging.warning(
            f"{Path(input_file).name} is an unaligned BAM (uBAM), which has no "
            "chromosome table to write."
        )
    if detailed and data.get("unaligned_reads") is None:
        cram_opt = (
            ["-T", resolved_ref]
            if resolved_ref and Path(resolved_ref).is_file()
            else []
        )
        count = run_command(
            ["samtools", "view", "-c", *cram_opt, input_file], capture_output=True
        )
        data["unaligned_reads"] = int(str(count.stdout).strip() or 0)
    if detailed and as_csv:
        # The same columns as an aligned file's, and no reference sequences.
        stream = io.StringIO()
        csv.writer(stream).writerow(CHROMOSOME_CSV_COLUMNS)
        data["chrom_table_csv"] = stream.getvalue()
    if detailed:
        _print_detailed(data, as_csv, (input_file, header))
    else:
        _print_fast(data, (input_file, header))


_KIND_COMMANDS = {
    "fastq": "inspect",
    "vcf": "inspect",
    "microarray": "microarray identify",
    "fasta": "ref check",
    "cfasta": "inspect",
    "hfasta": "inspect",
}


def _fasta(reference: str | None) -> str | None:
    """``reference`` when it names a file; a --ref folder with no matching
    FASTA decodes nothing."""
    return reference if reference and Path(reference).is_file() else None


def _require_alignment(params: InfoLikeParams) -> None:
    """Ensure alignment-only commands receive a BAM/CRAM."""
    from wgsextract_cli.core.input_kinds import input_kind

    if params.input is None or not Path(params.input).is_file():
        return
    kind = input_kind(params.input)
    if kind != "alignment":
        raise UsageError(
            f"{Path(params.input).name} isn't a BAM/CRAM; describe it with "
            f"'{_KIND_COMMANDS[kind]}'."
        )


def run_info(params: InfoLikeParams, *, as_csv: bool = False) -> None:
    """``inspect`` (BAM/CRAM) and ``qc coverage``; ``as_csv``
    prints the detailed table as CSV (CLI only)."""
    from wgsextract_cli.core.variant_files import resolve_reference
    from wgsextract_cli.core.warnings import print_warning

    if isinstance(params, QcCoverageParams) and params.status:
        reports.coverage_status(params)
        return
    _require_alignment(params)
    start_time = time.time()
    verify_dependencies(["samtools"])
    log_dependency_info(["samtools"])
    input_file = str(params.input)
    ref = str(params.ref) if params.ref else None
    genome_id = None
    if ref and params.explicitly_set("ref"):
        # Checked before any cached metrics are used: an explicit --ref the
        # run can't use is an error, never ignored (#2859).
        ref, genome_id = chosen_reference(ref)
    outdir_arg = str(params.outdir) if params.outdir else None

    verify_paths_exist({"--input": input_file})
    logging.debug(f"Input file: {str(absolute_path(input_file))}")

    table_format = params.table_format
    check_format(table_format)
    coverage_mode = (
        None
        if isinstance(params, InspectParams)
        else ("quick" if params.quick else "exact")
    )
    region = None if isinstance(params, InspectParams) else params.region
    detailed = (
        not isinstance(params, InspectParams) or params.detailed or bool(table_format)
    )
    bins = isinstance(params, QcCoverageParams) and params.bins
    from wgsextract_cli.core import execution_context

    # Only `inspect` can be told not to save its cache, and read-only server
    # executions suppress cache writes at runtime regardless of file extension.
    cache = not execution_context.current().read_only and (
        not isinstance(params, InspectParams) or params.cache is not False
    )

    # If it's a CRAM and we have a ref, resolve it early so samtools can read the header
    initial_ref = None
    if input_file.lower().endswith(".cram") and ref:
        resolved = resolve_reference(ref, None)
        if resolved and Path(resolved).is_file():
            initial_ref = resolved
        else:
            logging.debug("CRAM detected, but reference is not installed or invalid.")

    t0 = time.time()
    header = get_bam_header(input_file, cram_opt=initial_ref)
    if not header:
        raise WGSExtractError(
            f"Could not read header from {input_file}. Samtools might be missing, "
            "the file is corrupt, or it requires a reference (--ref)."
        )
    logging.debug(f"Header fetch took {time.time() - t0:.3f}s")

    unaligned = is_unaligned(
        input_file, ["-T", initial_ref] if initial_ref else None, header
    )
    if unaligned and coverage_mode is not None:
        raise UsageError(
            f"{Path(input_file).name} is an unaligned BAM (uBAM): its reads have no "
            "coordinates, so it has no coverage. Align it first ('wgsextract "
            "reads realign')."
        )

    # A header without sequences has no reference to sign.
    md5_sig = (
        calculate_bam_md5(input_file, header=header)
        if sequence_lengths(header)
        else None
    )
    user_fasta = ref if ref and is_fasta_path(ref) else None
    if genome_id and ref:
        check_genome_matches(genome_id, ref, md5_sig, header, Path(input_file).name)
    resolved_ref = resolve_reference(ref, md5_sig, header=header)
    # resolve_reference hands back a --ref folder as is when no FASTA in it
    # matches; only a file is a resolved reference.
    if resolved_ref and Path(resolved_ref).is_file():
        ref_note = resolved_ref
    elif resolved_ref:
        ref_note = f"none (no matching FASTA in {resolved_ref})"
    else:
        ref_note = "none"
    logging.debug(f"MD5 signature: {md5_sig}; resolved reference: {ref_note}")
    build = build_from_chr1_length(sequence_lengths(header))
    if resolved_ref and Path(resolved_ref).is_file():
        build = build or build_from_path(Path(resolved_ref).name)
        current_result().set_reference(resolved_ref, build)
    ref_model = _guess_ref_model(md5_sig, header, user_fasta)
    # Only a FASTA the user chose names the N counts; one found to decode the
    # input says nothing the header's signature doesn't.
    reference_ns = reference_n_lengths(sequence_lengths(header), md5_sig, user_fasta)
    n_lengths = reference_ns.n_lengths
    by_targets = isinstance(params, QcCoverageParams) and (
        params.by is not None or params.wes
    )
    # A partial span keeps every coordinate, so its N counts don't matter.
    partial = bool(region) and ":" in str(region)
    if (detailed or bins) and not by_targets and not partial and reference_ns.problem:
        warn(*reference_ns.problem)
    metadata = provenance(
        [input_file],
        reference_build=build,
        sorted_by="the reference's contig order",
        region=region or "",
    )

    if bins:
        from wgsextract_cli.commands.qc.bins import run_depth_bins

        if input_file.lower().endswith(".cram") and (
            not resolved_ref or not Path(resolved_ref).is_file()
        ):
            raise _missing_cram_ref_error("detailed mode", ref_model, md5_sig)
        bins_tsv = run_depth_bins(
            input_file,
            resolved_ref,
            sequence_lengths(header),
            outdir_arg or str(absolute_path(input_file).parent),
            region,
            table_format or "tsv",
            metadata,
            n_lengths=n_lengths,
            display="csv" if as_csv else "tsv",
        )
        current_result().add_output(bins_tsv, "coverage_bins")
        return

    if isinstance(params, QcCoverageParams) and by_targets:
        from wgsextract_cli.commands.qc.targets import run_target_coverage

        flag = "--wes" if params.wes else "--by"
        if input_file.lower().endswith(".cram") and (
            not resolved_ref or not Path(resolved_ref).is_file()
        ):
            raise _missing_cram_ref_error(flag, ref_model, md5_sig)
        target_outdir = outdir_arg or str(absolute_path(input_file).parent)
        with contextlib.ExitStack() as stack:
            if params.wes:
                from wgsextract_cli.core.wes_regions import find_wes_bed, wes_bed

                source = find_wes_bed(
                    build_from_chr1_length(sequence_lengths(header)), resolved_ref
                )
                by = Path(
                    stack.enter_context(
                        wes_bed(sequence_lengths(header), target_outdir, resolved_ref)
                    )
                )
            else:
                assert params.by is not None
                by = source = Path(params.by).expanduser()
                verify_paths_exist({"--by": str(by)})
            run_target_coverage(
                input_file,
                resolved_ref,
                sequence_lengths(header),
                by,
                target_outdir,
                params.min_depth,
                table_format or "tsv",
                metadata,
                region=region,
                recorded_bed=source,
            )
        return

    if (
        detailed
        and input_file.lower().endswith(".cram")
        and (not resolved_ref or not Path(resolved_ref).is_file())
    ):
        raise _missing_cram_ref_error("detailed mode", ref_model, md5_sig)

    from wgsextract_cli.core.config import output_directory as configured_outdir

    default_outdir = None if outdir_arg else configured_outdir([input_file])
    outdir = outdir_arg or default_outdir or str(absolute_path(input_file).parent)
    if (outdir_arg or default_outdir) and (cache or detailed):
        Path(outdir).mkdir(parents=True, exist_ok=True)
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")

    if region:
        report_region(
            input_file,
            resolved_ref,
            header,
            outdir,
            region,
            n_lengths,
            metadata,
            coverage_mode=coverage_mode,
            table_format=table_format,
            as_csv=as_csv,
            with_bins=isinstance(params, QcCoverageParams) and params.with_bins,
        )
        return

    json_cache = str(info_cache_path(input_file, outdir))
    table_stem = Path(outdir, Path(input_file).name + region_file_tag(region))
    signature = input_signature(input_file)
    cache = cache and signature is not None
    data, sex_unavailable = _current_cached_metrics(
        input_file,
        header,
        resolved_ref,
        ref_model[0],
        outdir,
        json_cache,
        signature,
        unaligned=unaligned,
        save_upgrades=cache,
    )

    if data.get("file_stats"):
        # Older caches lack these; both come from the header, so are cheap.
        data["file_stats"]["sort_order"] = header_sort_order(header)
        data["file_stats"]["unaligned"] = unaligned

    if unaligned:
        cached = json.dumps(data, sort_keys=True, default=str)
        _unaligned_info(
            data,
            input_file,
            header,
            md5_sig,
            resolved_ref,
            ref_model,
            detailed=detailed,
            as_csv=as_csv,
            ignored_tables=bool(table_format),
        )
        data["input_signature"] = signature
        # Rewritten only when something changed, so a rerun reuses it (#440).
        if cache and json.dumps(data, sort_keys=True, default=str) != cached:
            _save_cache(json_cache, data)
        logging.debug(f"Total info time: {time.time() - start_time:.3f}s")
        return

    if coverage_mode is None:
        if not detailed and data.get("avg_read_len"):
            logging.debug("Cache hit for fast metrics.")
            _print_fast(data, (input_file, header))
            return
        # The chromosome table hides chrY for a Female, so it is redone along
        # with the sex when the cached call came from an older infer_sex.
        # Likewise a table from before long reads' depth was measured.
        # Long reads' depth that couldn't be sampled for want of an index is
        # redone only once the index exists: without one, idxstats reads the
        # whole file again for the same answer. A mapped percentage that failed
        # to be measured is retried.
        if (
            detailed
            and data.get("chrom_table_csv")
            and (
                isinstance(data.get("contig_bases"), dict)
                or (
                    data.get("depth_needs_index")
                    and alignment_index(input_file) is None
                )
            )
            and not data.get("mapping_failed")
            and not _has_legacy_breadth_precision(data["chrom_table_csv"])
            and data.get("n_lengths_digest") == n_lengths_digest(n_lengths)
            and data.get("sex_inference_version") == SEX_INFERENCE_VERSION
            and (not sex_unavailable or alignment_index(input_file) is None)
        ):
            logging.debug("Cache hit for detailed metrics.")
            if data.get("depth_needs_index"):
                _warn_depth_needs_index(input_file)
            # Caches from before the WES screen get it now.
            if (
                screen_sequencing(
                    data, input_file, header, _fasta(resolved_ref), outdir
                )
                and cache
            ):
                _save_cache(json_cache, data)
            _print_detailed(data, as_csv, (input_file, header))
            if table_format:
                _export_tables(data, table_stem, table_format, metadata)
            return

    if not data.get("avg_read_len"):
        logging.debug("Generating fast metrics...")
        data = _fast_metrics(input_file, header, md5_sig, resolved_ref, ref_model)
    data["input_signature"] = signature

    if not detailed:
        _print_fast(data, (input_file, header))
        if cache:
            _save_cache(json_cache, data)
        logging.debug(f"Total info time: {time.time() - start_time:.3f}s")
        return

    t0 = time.time()
    idx_stats, _genome_len, _total_mapped, total_unmapped = parse_idxstats(input_file)
    logging.debug(f"Idxstats took {time.time() - t0:.3f}s")

    coverage_map = reports.coverage_map(
        coverage_mode,
        input_file,
        resolved_ref,
        idx_stats,
        outdir,
        region,
        n_lengths,
    )
    mapped_bases = None
    long_reads = data.get("avg_read_len", 0) > LONG_READ_MIN_LEN
    temp_parent = configured_temp_directory() or outdir
    # Sampling fetches windows through the index. Unaligned reads need none:
    # no contig has any, so their depth is measured as zero.
    data["depth_needs_index"] = (
        long_reads
        and alignment_index(input_file) is None
        and any(s["mapped"] for s in idx_stats)
    )
    if data["depth_needs_index"]:
        _warn_depth_needs_index(input_file)
    elif long_reads:
        try:
            mapped_bases = sampled_mapped_bases(
                input_file, resolved_ref, idx_stats, temp_parent
            )
        except (OSError, WGSExtractError) as e:
            logging.warning(
                f"Could not sample the depth of {Path(input_file).name}, so long "
                f"reads' depth is estimated from their records and overstated: {e}"
            )
    # Unaligned or unindexed reads have no mapped percentage to measure.
    data.pop("mapping_failed", None)
    if (
        data.get("read_lengths")
        and any(s["mapped"] for s in idx_stats)
        and alignment_index(input_file) is not None
    ):
        mapping = _mapped_reads(input_file, resolved_ref, idx_stats, temp_parent)
        if mapping is None:
            data["mapping_failed"] = True
        else:
            data["read_lengths"].update(mapping)
    data.update(
        _detailed_metrics(
            data,
            idx_stats,
            total_unmapped,
            coverage_map,
            n_lengths,
            mapped_bases,
            input_file,
            resolved_ref,
        )
    )

    if data.get("avg_read_len", 0) > LONG_READ_MIN_LEN:
        print_warning("LongReadSequenceWarning")
    screen_sequencing(data, input_file, header, _fasta(resolved_ref), temp_parent)
    if data["metrics"]["ard_mapped"] < 10 and not is_wes(data):
        print_warning("LowCoverageWarning")

    with_bins = isinstance(params, QcCoverageParams) and params.with_bins
    # With bins, their table is the report; the chromosome table, breadth and
    # all, is cached for `inspect --detailed`.
    _print_detailed(data, as_csv, (input_file, header), show=not with_bins)
    if table_format:
        _export_tables(data, table_stem, table_format, metadata)
    if with_bins:
        from wgsextract_cli.commands.qc.bins import run_depth_bins

        bins_tsv = run_depth_bins(
            input_file,
            resolved_ref,
            sequence_lengths(header),
            outdir,
            region,
            "tsv",
            metadata,
            reuse=True,
            n_lengths=n_lengths,
            display="csv" if as_csv else "table",
        )
        current_result().add_output(bins_tsv, "coverage_bins")
    # A region-limited coverage table describes only part of the file, so it
    # must not replace the whole-file cache.
    if cache and not region and _save_cache(json_cache, data):
        logging.info(LOG_MESSAGES["info_metrics_cached"].format(path=json_cache))
    logging.debug(f"Total info time: {time.time() - start_time:.3f}s")
