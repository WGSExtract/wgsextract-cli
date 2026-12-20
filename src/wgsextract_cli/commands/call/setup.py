import gzip
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.health import warn_about_alignment
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.sequencing import (
    input_platform,
    warn_mixed_platforms,
)
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.genotype_qc import region_targets, warn_low_depth
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.paths import absolute_path, expand_path
from wgsextract_cli.core.ref_library.assets import is_fasta_path
from wgsextract_cli.core.reference_resolver import (
    ReferenceLibrary,
)
from wgsextract_cli.core.region_selection import (
    Intervals,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.temp_directory import scratch_parent, warn_workload_storage
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    get_resource_threads,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    verify_paths_exist,
)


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


def record_variants(out_vcf: str, role: str, count: int | None) -> None:
    """Register a called VCF and its record count on the result manifest."""
    current_result().add_output(out_vcf, role, metrics={"variants": count})
    current_result().add_metrics(variants=count)
