import argparse
import gzip
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.annotate import AnnotateCustomParams
from wgsextract_cli.api._specs.call_variants import VcfIndelParams, VcfSnpParams
from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams
from wgsextract_cli.core import read_scope, ultima
from wgsextract_cli.core.alignment.health import warn_about_alignment
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_groups
from wgsextract_cli.core.alignment.sequencing import (
    input_platform,
    warn_mixed_platforms,
)
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    get_tool_version,
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.genotype_qc import region_targets, warn_low_depth
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.mimalloc import bcftools_environment
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.output_checks import vcf_record_count, warn_if_no_variants
from wgsextract_cli.core.paths import absolute_path, expand_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_access,
)
from wgsextract_cli.core.ref_library.assets import is_fasta_path, read_fai_lengths
from wgsextract_cli.core.reference_resolver import (
    ReferenceLibrary,
    header_contig_lengths,
)
from wgsextract_cli.core.region_selection import (
    Intervals,
    normalized_regions,
    selected_intervals,
)
from wgsextract_cli.core.resource_estimates import (
    estimate_resources,
    preflight_resources,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_ploidy import ploidy_args, sex_samples_args
from wgsextract_cli.core.temp_directory import scratch_parent, warn_workload_storage
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    get_resource_threads,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    ensure_vcf_indexed,
    ensure_vcf_prepared,
    verify_paths_exist,
)
from wgsextract_cli.core.vcf_input import (
    resolve_vcf_input as resolve_vcf_input,
)
from wgsextract_cli.core.vcf_input import (
    select_vcf_input,
)
from wgsextract_cli.core.vcf_repair import ftdna_pipe_mode as ftdna_pipe_mode
from wgsextract_cli.core.warnings import indexed_read_count, print_warning

from .contig_calling import (
    call_small_variants,
    calling_contigs,
    calling_jobs,
    populated_contigs,
)

P = TypeVar("P", bound=Params)

_select_vcf_input = select_vcf_input


def require_vcf_input(params: _VcfFileParams) -> str:
    """The VCF an operation reads: ``vcf_input``, else ``input``."""
    chosen = params.vcf_input or params.input
    if not chosen:
        raise UsageError(SHARED_LOG_MESSAGES["input_required"])
    return os.fspath(chosen)


def vcf_input_handler(
    cls: type[P], impl: Callable[..., None], **render: str
) -> Callable[[argparse.Namespace], None]:
    """``cli_handler`` for an operation on a VCF, after ``resolve_vcf_input``
    (which dispatch also runs before recording the inputs)."""
    handler = cli_handler(cls, impl, **render)

    def cmd(args: argparse.Namespace) -> None:
        resolve_vcf_input(args)
        handler(args)

    cmd.__module__ = impl.__module__
    cmd.__name__ = cmd.__qualname__ = handler.__name__
    cmd.__doc__ = handler.__doc__
    return cmd


@dataclass(frozen=True)
class CallerSetup:
    """What a BAM/CRAM variant caller needs, resolved and checked."""

    threads: str
    outdir: str
    ref: str
    lib: ReferenceLibrary
    platform: str | None
    intervals: Intervals | None = None


def caller_setup(
    input_file: str | None,
    *,
    threads: int | str | None,
    outdir: str | None,
    ref: str | None,
    region: str | None,
    qc_min_depth: float | None,
    allow_reference_subset: bool = False,
    resolve_regions: Callable[[str, str, str], Intervals] | None = None,
    dry_run: bool = False,
) -> CallerSetup:
    """Resolve threads, output folder and reference FASTA for a BAM/CRAM caller,
    and warn about alignment problems and low depth."""
    if not input_file:
        raise UsageError(SHARED_LOG_MESSAGES["input_required"])

    if ref and is_fasta_path(ref) and not Path(expand_path(ref)).exists():
        raise _reference_missing(ref, f"Reference FASTA not found: {ref}")

    logging.debug(f"Input file: {str(absolute_path(input_file))}")
    thread_count = get_resource_threads(threads, stage="calling")
    outdir = outdir or str(absolute_path(input_file).parent)
    if not dry_run:
        Path(outdir).mkdir(parents=True, exist_ok=True)
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")

    header = get_bam_header(input_file)
    lib = ReferenceLibrary(
        ref,
        calculate_bam_md5(input_file, header=header),
        input_path=input_file,
        header=header,
    )
    resolved_ref = lib.fasta
    logging.debug(f"Resolved reference: {resolved_ref}")

    verify_paths_exist({"--input": input_file})
    if resolved_ref:
        try:
            verify_paths_exist({"--ref": resolved_ref})
        except WGSExtractError as error:
            raise _reference_missing(resolved_ref, str(error)) from error
    if not resolved_ref or not Path(resolved_ref).is_file():
        raise _reference_missing(input_file, header=header, ref=ref)
    warn_workload_storage(outdir, resolved_ref, library=lib.root)
    from wgsextract_cli.core.artifact_checks import require_consumable
    from wgsextract_cli.core.calling_reference import validate_calling_reference

    # A region is read through the index; whole-file calling streams the reads.
    require_consumable([("input", input_file)], need_index=["input"] * bool(region))
    reference_build = validate_calling_reference(
        input_file, resolved_ref, allow_reference_subset=allow_reference_subset
    )
    lib.set_validated_fasta_build(reference_build)
    platform = input_platform(input_file, resolved_ref)
    warn_mixed_platforms(
        input_file,
        resolved_ref,
        "no single platform's model or defaults is chosen from the reads.",
    )
    if platform == "ont":
        logging.info(
            "Detected ONT input. Short-read variant callers are not validated "
            "for ONT; use a platform-specific model/caller where available."
        )

    if not resolved_ref or not Path(resolved_ref).is_file():
        raise _reference_missing(input_file, header=header, ref=ref)
    current_result().set_reference(resolved_ref, lib.build)
    warn_about_alignment(input_file, resolved_ref)
    intervals = (
        resolve_regions(input_file, resolved_ref, region)
        if resolve_regions is not None and region is not None
        else None
    )
    warn_low_depth(
        input_file,
        region_targets(region, intervals=intervals),
        outdir=outdir,
        ref=resolved_ref,
        min_depth=qc_min_depth,
        region=region,
        intervals=intervals,
    )
    return CallerSetup(thread_count, outdir, resolved_ref, lib, platform, intervals)


def _reference_missing(
    path: str,
    message: str | None = None,
    *,
    header: str | None = None,
    ref: str | None = None,
) -> CodedError:
    from wgsextract_cli.core.ref_library.needs import missing_reference_error

    error: CodedError = missing_reference_error(
        "variant calling",
        input_path=path,
        header=header,
        ref=ref,
        message=message,
    )
    return error


class CallerParams(Protocol):
    """The fields every BAM/CRAM caller's Params has."""

    @property
    def input(self) -> Path: ...
    @property
    def ref(self) -> Path | None: ...
    @property
    def outdir(self) -> Path | None: ...
    @property
    def threads(self) -> int | None: ...
    @property
    def region(self) -> str | None: ...
    @property
    def qc_min_depth(self) -> float | None: ...


def setup_caller(
    params: CallerParams,
    *,
    allow_reference_subset: bool = False,
    resolve_regions: Callable[[str, str, str], Intervals] | None = None,
) -> CallerSetup:
    """``caller_setup`` for a BAM/CRAM caller's Params."""
    return caller_setup(
        os.fspath(params.input),
        threads=params.threads,
        outdir=os.fspath(params.outdir) if params.outdir else None,
        ref=os.fspath(params.ref) if params.ref else None,
        region=params.region,
        qc_min_depth=params.qc_min_depth,
        allow_reference_subset=allow_reference_subset,
        resolve_regions=resolve_regions,
        dry_run=bool(getattr(params, "dry_run", False)),
    )


@contextmanager
def plain_reference(
    ref: str,
    outdir: str,
    *,
    compressed: bool | None = None,
    reuse_sibling: bool = True,
) -> Iterator[str]:
    """
    Yield an uncompressed, faidx-indexed FASTA for tools that cannot read .fa.gz.

    The uncompressed sibling can be reused only when compression was inferred
    from the suffix and the caller has opted into reuse. Otherwise decompress
    the exact FASTA into a temporary directory under outdir, removed on exit.
    """
    if not (ref.lower().endswith(".gz") if compressed is None else compressed):
        yield ref
        return
    sibling = ref[:-3] if compressed is None and reuse_sibling else None
    # A server job may read only its allowed folders; the sibling or its
    # index can be a link elsewhere.
    if (
        sibling is not None
        and Path(sibling).is_file()
        and all(read_scope.may_follow(p) for p in (sibling, f"{sibling}.fai"))
    ):
        if not Path(sibling + ".fai").is_file():
            try:
                from wgsextract_cli.core.fasta_index import build_fasta_indexes

                build_fasta_indexes(sibling)
            except (OSError, subprocess.SubprocessError) as e:
                logging.debug(f"Could not index {sibling} in place: {e}")
        if Path(sibling + ".fai").is_file():
            yield sibling
            return
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_ref_"
    ) as tmp:
        target = str(Path(tmp, Path(sibling).name if sibling else "reference.fa"))
        logging.info(f"Decompressing reference for this tool to {target}...")
        try:
            with gzip.open(ref, "rb") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
            run_command(["samtools", "faidx", target], capture_output=True)
        except (OSError, EOFError, subprocess.SubprocessError) as e:
            raise WGSExtractError(
                f"Failed to prepare uncompressed reference: {e}"
            ) from e
        yield target


def _calling_scope(region: str | None, header: str) -> float | None:
    if region is None:
        return 1.0
    lengths = header_contig_lengths(header)
    total = sum(lengths.values())
    if total <= 0:
        return None
    try:
        intervals = selected_intervals(region, lengths, commas=True, files=False)
    except ValueError:
        return None
    return (
        sum(end - start for spans in intervals.values() for start, end in spans) / total
    )


def run_small_variants(
    params: VcfSnpParams | VcfIndelParams,
    *,
    variants: bool = True,
    multi_pass: bool = False,
) -> None:
    """``call small`` / ``call small --variants indel``: bcftools mpileup | call into the output folder.

    Without ``variants`` (``call all`` asked only for the gVCF, which holds
    SNPs and indels) the variant VCF isn't written, only the gVCF."""
    indels = isinstance(params, VcfIndelParams)
    task: Literal["snp", "indel"] = "indel" if indels else "snp"
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file = str(params.input)
    current_result().provenance.params["baq"] = bool(params.baq)
    if params.baq:
        version = get_tool_version("bcftools") or ""
        match = re.search(r"(\d+)\.(\d+)", version)
        if not match or tuple(map(int, match.groups())) < (1, 13):
            raise MissingDependencyError(
                "--baq requires bcftools 1.13 or newer for heuristic BAQ "
                f"(detected: {version or 'unknown'}). Use --no-baq otherwise."
            )
    if params.baq and ultima.alignment_is_ultima(input_file):
        raise UsageError(
            "--baq is not supported for Ultima input: bcftools' Ultima "
            "profile disables BAQ. Use --no-baq."
        )
    setup = setup_caller(params)
    threads, outdir, ref = setup.threads, setup.outdir, setup.ref
    try:
        region = (
            ",".join(
                normalized_regions(
                    params.region, read_fai_lengths(ref) or None, brace_contigs=True
                )
            )
            if params.region
            else None
        )
    except ValueError as exc:
        raise UsageError(f"--region: {exc}") from exc
    parallel = int(threads) > 1 if params.parallel is None else params.parallel
    contigs = calling_contigs(input_file, ref, threads, region, parallel)
    # One bcftools stream uses one core however many threads were given (#583).
    _, workers = calling_jobs(contigs, threads)

    from ._naming import vcf_output_name

    out_vcf = str(
        Path(outdir, vcf_output_name(input_file, "indel" if indels else "snp"))
    )
    gvcf = params.reference_evidence == "gvcf"
    if params.dry_run:
        from wgsextract_cli.core.results import human_output

        planned_outputs: list[str] = []
        steps: list[dict[str, object]] = []
        if variants:
            planned_outputs.extend([out_vcf, f"{out_vcf}.tbi"])
            steps.append(
                {
                    "step": f"call_{task}",
                    "decision": "run",
                    "reason": "dry run",
                    "outputs": [out_vcf, f"{out_vcf}.tbi"],
                }
            )
        if gvcf:
            gvcf_path = str(Path(outdir, "bcftools.g.vcf.gz"))
            planned_outputs.extend([gvcf_path, f"{gvcf_path}.tbi"])
            steps.append(
                {
                    "step": "reference_evidence",
                    "decision": "run",
                    "reason": "dry run",
                    "outputs": [gvcf_path, f"{gvcf_path}.tbi"],
                }
            )
        plan: dict[str, object] = {
            "dry_run": True,
            "caller": "bcftools",
            "variants": task,
            "input": str(absolute_path(input_file)),
            "reference": ref,
            "build": setup.lib.build,
            "region": region,
            "threads": int(threads),
            "workers": workers,
            "parallel": bool(parallel and workers > 1),
            "tools": ["bcftools", "tabix"],
            "outputs": planned_outputs,
            "steps": steps,
        }
        current_result().set_details(plan)
        human_output(f"Dry run: call small (--caller bcftools --variants {task})")
        human_output(f"  Input:     {plan['input']}")
        human_output(
            f"  Reference: {ref}" + (f" ({setup.lib.build})" if setup.lib.build else "")
        )
        if region:
            human_output(f"  Region:    {region}")
        human_output(f"  Workers:   {workers} (threads={threads})")
        human_output("  Tools:     bcftools, tabix")
        for output in planned_outputs:
            human_output(f"  Output:    {output}")
        return
    alignment_header = get_bam_header(input_file)
    estimate = preflight_resources(
        lambda: estimate_resources(
            task,
            input_paths=[input_file],
            output_dir=outdir,
            temp_dir=scratch_parent(outdir),
            reference=ref,
            threads=threads,
            reads=(
                indexed_read_count(input_file, threads)
                if Path(input_file).suffix.lower() == ".bam"
                else None
            ),
            region=region,
            parallel=parallel,
            bcftools_contigs=contigs,
            alignment_header=alignment_header,
            reference_evidence=gvcf,
        )
    )
    environment = bcftools_environment(params.mimalloc)
    print_warning(
        "ButtonInDelVCF" if indels else "ButtonSNPVCF",
        threads=str(workers) if workers > 1 else None,
    )
    profile, prior = ultima.bcftools_options(input_file)
    # A flat prior beat bcftools' 1.1e-3 for indels on GIAB HG002 and matches it
    # for SNPs after QUAL>30 (#860, docs/variant-confidence.md).
    prior = ["-P", "0"] if prior is None else prior
    message = "vcf_calling_indels" if indels else "vcf_calling_snps"
    if variants:
        logging.info(LOG_MESSAGES[message].format(output=out_vcf))
    ploidy = ploidy_args(
        params.ploidy,
        str(params.ploidy_file) if params.ploidy_file else None,
        setup.lib,
    )

    from wgsextract_cli.core.atomic_output import atomic_output, safe_output
    from wgsextract_cli.core.space_free_paths import restore_vcf_paths
    from wgsextract_cli.core.working_copies import (
        AccessPattern,
        working_alignment,
        working_path,
    )

    gvcf = params.reference_evidence == "gvcf"
    gvcf_contigs = populated_contigs(input_file, ref) if gvcf and not region else {}
    access: AccessPattern
    if (variants and workers > 1) or (int(threads) > 1 and len(gvcf_contigs) > 1):
        access = "concurrent-regions"
    elif multi_pass or (variants and gvcf):
        access = "multi-pass"
    elif region:
        access = "sampled"
    else:
        access = "sequential-once"
    with (
        ExitStack() as copies,
        sex_samples_args(
            input_file, outdir, ploidy, region=region, reference=ref
        ) as sex_args,
    ):
        reads, tool_ref = input_file, ref
        if estimate:
            scope_fraction = (
                _calling_scope(region, alignment_header)
                if access in ("multi-pass", "concurrent-regions")
                else None
            )
            disk = [
                (resource.paths[0], resource.estimated_bytes)
                for resource in estimate.resources
                if resource.resource == "disk" and resource.paths
            ]
            # Reheader needs a second unpublished VCF on the output device.
            disk += [
                (
                    outdir,
                    sum(
                        size
                        for resource in estimate.resources
                        for part, size in resource.components.items()
                        if part in {"output", "reference_evidence"}
                    ),
                )
            ]
            # Without a stable SM, bcftools uses the alignment path as the
            # sample name, including in the male ploidy selection file.
            groups = read_groups(alignment_header)
            if groups and all(group.get("SM") for group in groups):
                reads = working_alignment(
                    copies,
                    input_file,
                    access=access,
                    scope_fraction=scope_fraction,
                    disk=disk,
                    indexed=bool(region or contigs or gvcf_contigs),
                )
            tool_ref = working_path(
                copies,
                ref,
                "fasta",
                access=access,
                scope_fraction=scope_fraction,
                disk=disk,
            )
        originals = {
            copy: original
            for copy, original in ((reads, input_file), (tool_ref, ref))
            if copy != original
        }
        if variants:
            publish = atomic_output if originals else safe_output
            with publish(out_vcf) as staged:
                call_small_variants(
                    reads,
                    ref,
                    staged,
                    threads=threads,
                    region=region,
                    profile=profile,
                    call_args=[*ploidy, *sex_args, *prior],
                    indels=indels,
                    baq=bool(params.baq),
                    contigs=contigs,
                    environment=environment,
                    tool_ref=tool_ref,
                )
                if originals:
                    with tempfile.TemporaryDirectory(
                        dir=outdir, prefix=".wgse_header_"
                    ) as work:
                        named = restore_vcf_paths(staged, originals, work)
                        if named != staged:
                            Path(named).replace(staged)
            ensure_vcf_indexed(out_vcf)
            record_variants(
                out_vcf,
                "indels" if indels else "snps",
                warn_if_no_variants(out_vcf, ref, region),
            )
        if gvcf:
            from .reference_evidence import write_gvcf

            write_gvcf(
                reads,
                ref,
                outdir,
                threads=threads,
                region=region,
                profile=profile,
                ploidy_args=ploidy,
                sex_args=sex_args,
                prior_args=prior,
                baq=bool(params.baq),
                environment=environment,
                original_paths=originals,
                contigs=gvcf_contigs,
                tool_ref=tool_ref,
                source_path=input_file,
            )


def record_variants(out_vcf: str, role: str, count: int | None) -> None:
    """Register a called VCF and its record count on the result manifest."""
    current_result().add_output(out_vcf, role, metrics={"variants": count})
    current_result().add_metrics(variants=count)


def _annotation_columns(ann_vcf: str) -> str:
    """Infer bcftools annotate -c columns from a tab file header or VCF header."""
    if ann_vcf.lower().endswith(
        (".tab", ".tab.gz", ".txt", ".txt.gz", ".csv", ".csv.gz")
    ):
        col_map = {
            "CHROM": "CHROM",
            "CHR": "CHROM",
            "POS": "POS",
            "ID": "ID",
            "HG": "INFO/HG",
            "RSID": "ID",
        }
        try:
            open_func = gzip.open if ann_vcf.endswith(".gz") else open
            with open_func(ann_vcf, "rt", encoding="utf-8") as f:
                header = f.readline().strip().lstrip("#")
            found_cols = [
                col_map.get(col.upper().lstrip("#"), "-") for col in header.split()
            ]
            if "CHROM" in found_cols and "POS" in found_cols:
                cols = ",".join(found_cols)
                logging.info(f"Auto-resolved columns from header: {cols}")
                return cols
        except (OSError, UnicodeError, ValueError):
            logging.debug("Failed to parse tab header.", exc_info=True)

    if ann_vcf.lower().endswith((".vcf", ".vcf.gz")):
        try:
            res = run_command(["bcftools", "view", "-h", ann_vcf], capture_output=True)
            cols = "ID,INFO/HG" if "ID=HG," in res.stdout else "ID"
            logging.info(f"Auto-resolved VCF columns: {cols}")
            return cols
        except (OSError, subprocess.SubprocessError):
            logging.debug(
                "Failed to inspect VCF header for annotation columns.", exc_info=True
            )

    logging.info("Using default annotation column: ID")
    return "ID"


def run_annotate(params: AnnotateCustomParams) -> None:
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file = require_vcf_input(params)
    logging.debug(f"Input file: {str(absolute_path(input_file))}")

    outdir = params.outdir or absolute_path(input_file).parent
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")
    out_vcf = str(Path(outdir, "annotated.vcf.gz"))

    ann_vcf = os.fspath(params.ann_vcf) if params.ann_vcf else None
    if not ann_vcf:
        md5_sig = (
            calculate_bam_md5(input_file, None)
            if input_file.lower().endswith((".bam", ".cram"))
            else None
        )
        lib = ReferenceLibrary(params.ref, md5_sig, input_path=input_file)
        if not lib.ref_vcf_tab:
            raise WGSExtractError(
                "--ann-vcf is required and could not be auto-resolved."
            )
        ann_vcf = lib.ref_vcf_tab
        logging.info(f"Auto-resolved annotation file: {ann_vcf}")

    require_annotation_access(ann_vcf)
    verify_paths_exist({"--input": input_file, "--ann-vcf": ann_vcf})
    with reference_read(ann_vcf):
        cols = params.cols or _annotation_columns(ann_vcf)
    current_result().add_input(ann_vcf, "annotation")

    input_vcf = ensure_vcf_prepared(input_file)
    with reference_read(ann_vcf):
        ann_vcf = ensure_vcf_prepared(ann_vcf)

    logging.info(LOG_MESSAGES["vcf_annotating"].format(input=input_vcf, output=out_vcf))
    try:
        run_command(
            [
                "bcftools",
                "annotate",
                "-a",
                ann_vcf,
                "-c",
                cols,
                "-Oz",
                "-o",
                out_vcf,
                input_vcf,
            ]
        )
        ensure_vcf_indexed(out_vcf)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Annotation failed: {e}") from e
    record_variants(out_vcf, "annotated", vcf_record_count(out_vcf))


cmd_annotate = vcf_input_handler(AnnotateCustomParams, run_annotate)
