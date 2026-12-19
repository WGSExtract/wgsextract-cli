"""Shared regional extraction and haploid calling mechanics."""

import contextlib
import gzip
import logging
import tempfile
from contextlib import nullcontext
from pathlib import Path

from wgsextract_cli.api._specs._extract_common import _ExtractParams
from wgsextract_cli.api._specs.reads import ReadsSubsetParams
from wgsextract_cli.api._specs.reads.extract import ReadsExtractParams
from wgsextract_cli.commands._extract_helpers import (
    BaseArgs,
    base_args,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
    retired_alignment_indexes,
    staged_alignment_output,
)
from wgsextract_cli.core.alignment.sambamba import run_sam_index
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.output_checks import (
    warn_if_no_reads,
    warn_if_no_variants,
)
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.region_selection import (
    READS_EXTRACT_PRESETS,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.utils import (
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
    publish_indexed_vcf,
)
from wgsextract_cli.core.vcf_output import uppercase_vcf
from wgsextract_cli.core.y_contigs import ContigSelection, select_contigs

_SAMTOOLS = ["samtools"]
_CALLING_TOOLS = ["samtools", "bcftools", "tabix"]


def _setup(params: _ExtractParams | ReadsSubsetParams, tools: list[str]) -> BaseArgs:
    verify_dependencies(tools)
    log_dependency_info(tools)
    region = getattr(params, "region", None)
    if isinstance(params, ReadsExtractParams):
        if region in READS_EXTRACT_PRESETS:
            region = None
        region = params.literal_region or region
    base = base_args(
        params.input,
        ref=params.ref,
        outdir=params.outdir,
        threads=params.threads,
        memory=params.memory,
        region=region,
        budget_memory=isinstance(params, ReadsExtractParams) and params.fastq,
        y_mt_reference=isinstance(params, ReadsExtractParams)
        and params.region == "ymt",
    )
    current_result().set_reference(base.ref)
    return base


def _published(path: str, role: str) -> None:
    current_result().add_output(path, role)


def _scope_suffix(scope: str) -> str:
    return "" if scope == "primary" else f"_{scope}"


def y_selection(
    input_path: str,
    base: BaseArgs,
    scope: str,
    *,
    mt: bool = False,
    calls: bool = False,
) -> ContigSelection:
    """The input's Y (and with ``mt`` chrM) contigs under ``scope``, checked
    against the reference when it decodes a CRAM or ``calls`` use it."""
    selection = select_contigs(
        get_bam_header(input_path, base.cram_opt) or "",
        scope,
        mt=mt,
        source=input_path,
    )
    for choice in selection.choices:
        if choice.role == "y_associated":
            logging.info(
                f"{choice.name}: {'included' if choice.included else 'excluded'}"
                f" ({choice.reason})."
            )
    if base.ref and (calls or input_path.lower().endswith(".cram")):
        selection.check_reference(base.ref)
    return selection


def _published_y(
    path: str, role: str, selection: ContigSelection, *, bam: str | None = None
) -> None:
    """Publish a Y output with the contigs it covers; the result's details
    give each considered contig, why, and ``bam``'s records on it."""
    current_result().add_output(
        path,
        role,
        metrics={"y_scope": selection.scope, "contigs": ",".join(selection.contigs)},
    )
    current_result().set_details(selection.record(bam))


def require_reference(
    resolved_ref: str | None, task: str, input_path: str | None = None
) -> str:
    if not resolved_ref:
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(task, input_path=input_path)
    return resolved_ref


def _bed_has_intervals(path: str) -> bool:
    """Whether ``path`` contains at least one BED interval line.

    ``samtools view -M -L`` aborts on an empty region list, whereas linear
    ``-L`` writes an empty BAM.
    """
    opener = gzip.open if path.lower().endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8", errors="replace") as lines:
            for line in lines:
                stripped = line.strip()
                if stripped and not stripped.startswith(("#", "track", "browser")):
                    return True
    except OSError:
        return False
    return False


def _bed_multi_args(input_path: str, bed: str | None) -> list[str]:
    """``["-M"]`` when a BED-only ``samtools view -L`` can seek via the index."""
    if bed and alignment_index(input_path) is not None and _bed_has_intervals(bed):
        return ["-M"]
    return []


def _extract_regions(
    base: BaseArgs,
    input_path: str,
    out_bam: str,
    regions: list[str],
    bed: str | None = None,
    contents: str | None = None,
    empty_hint: str = "",
    *,
    temporary: bool = False,
) -> None:
    """Extract regions into an indexed BAM; warn if it got no reads, naming what
    it should hold (contents), for outputs the user keeps."""
    guard_alignment_output(out_bam, input_path, *(p for p in (base.ref, bed) if p))
    if temporary:
        for index in retired_alignment_indexes(Path(out_bam)):
            index.unlink(missing_ok=True)
    with (
        nullcontext(out_bam) if temporary else staged_alignment_output(out_bam)
    ) as staged:
        # Several regions are read one after another in the order given, so
        # out-of-order ones write an unsorted BAM and overlapping ones repeat
        # reads (#434). The multi-region iterator (-M) sorts and merges them.
        # Not with both -L and positional regions: -M would take the union of
        # the BED and the regions instead of the BED's reads within them. With
        # -L alone on an indexed input, -M seeks through the index instead of
        # linear-scanning the whole alignment (#2653).
        if bed and not regions:
            multi = _bed_multi_args(input_path, bed)
        elif len(regions) > 1 and not bed:
            multi = ["-M"]
        else:
            multi = []
        run_command(
            ["samtools", "view", "-bh", *multi, *base.cram_opt, "-@", base.threads]
            + (["-L", bed] if bed else [])
            + ["-o", staged, input_path, *regions]
        )
        run_sam_index(staged, threads=base.threads)
    if contents:
        warn_if_no_reads(out_bam, contents, empty_hint)


def _call_haploid_variants(
    bam: str, ref: str, out_vcf: str, *, original_alignment: str | None = None
) -> int | None:
    """Call haploid variants; for a scratch BAM, publish the named VCF and index together."""
    from wgsextract_cli.core.atomic_output import safe_output

    if original_alignment is not None:
        final = Path(out_vcf)
        with tempfile.TemporaryDirectory(dir=final.parent, prefix=".y_calls_") as work:
            staged_pair = Path(work, "calls.vcf.gz")
            _write_haploid_variants(bam, ref, str(staged_pair))
            samples = run_command(
                ["bcftools", "query", "-l", staged_pair], capture_output=True
            ).stdout.splitlines()
            if samples == [bam]:
                # bcftools used the scratch path in place of a read-group SM.
                name = "_".join(input_stem(original_alignment).split()) or "sample"
                names = Path(work, "samples.txt")
                names.write_text(f"{name}\n", encoding="utf-8", newline="\n")
                renamed = Path(work, "named.vcf.gz")
                run_command(
                    ["bcftools", "reheader", "-s", names, "-o", renamed, staged_pair]
                )
                staged_pair = renamed
            publish_indexed_vcf(staged_pair, final)
    else:
        if not atomic_outputs_enabled():
            for stale_index in (out_vcf + ".tbi", out_vcf + ".csi"):
                with contextlib.suppress(FileNotFoundError):
                    Path(stale_index).unlink()
        with safe_output(out_vcf) as staged:
            _write_haploid_variants(bam, ref, staged)
        ensure_vcf_indexed(out_vcf)
    count = warn_if_no_variants(out_vcf, ref)
    current_result().add_metrics(variants=count)
    return count


def _write_haploid_variants(bam: str, ref: str, out_vcf: str) -> None:
    run_pipeline(
        [
            ["bcftools", "mpileup", "-Ou", "-f", ref, bam],
            *uppercase_vcf(["bcftools", "call", "--ploidy", "1", "-mv"], out_vcf),
        ],
        description="Variant calling",
    )


def _warn_if_female(input_path: str, outdir: str, reference: str | None = None) -> None:
    """A female sample's chrY reads are mismapped (PAR, X-transposed regions):
    the extraction succeeds but holds no Y DNA, so say so. Say too when the
    depth check couldn't run (#1249), rather than passing over it silently."""
    from wgsextract_cli.commands.inspect.metrics import (
        SEX_MEASUREMENT_UNAVAILABLE,
        SEX_SAMPLING_INCOMPLETE,
        sample_sex_evidence,
    )
    from wgsextract_cli.policy import y_dna_sex_gate_policy

    sex_gate = y_dna_sex_gate_policy()
    sex, call, declared = sample_sex_evidence(input_path, outdir, reference=reference)
    if sex == "Female":
        warn(
            sex_gate.extract_female_warning_code,
            f"{input_path} appears female from sampled non-PAR depth, so "
            "its chrY reads are mismapped ones: this output holds no Y-DNA.",
        )
    elif declared is None and call.method in (
        SEX_MEASUREMENT_UNAVAILABLE,
        SEX_SAMPLING_INCOMPLETE,
    ):
        hint = (
            "For CRAM, check that the reference can be read or pass --ref."
            if call.method == SEX_MEASUREMENT_UNAVAILABLE
            else "Sampling needs supported GRCh37/38 X and Y contigs and an autosomal baseline."
        )
        warn(
            sex_gate.extract_skipped_warning_code,
            f"Could not complete the female-sample check for {input_path}. "
            f"{hint} You can declare the sex with 'wgsextract library facts set --sex'.",
        )
