import contextlib
import gzip
import logging
import subprocess
import tempfile
from contextlib import nullcontext
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.extract import (
    CallMtParams,
    CallYParams,
    ConsensusMtParams,
    ReadsExtractParams,
    _ExtractParams,
)
from wgsextract_cli.api._specs.reads import ExtractRegionParams, ReadsSubsetParams
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.publication import (
    guard_alignment_output,
    retired_alignment_indexes,
    staged_alignment_output,
)
from wgsextract_cli.core.alignment.sambamba import run_sam_index
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.atomic_output import atomic_outputs_enabled
from wgsextract_cli.core.command_messages.extract import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.output_checks import (
    bam_has_reads,
    warn_if_no_reads,
    warn_if_no_variants,
)
from wgsextract_cli.core.raw.cfasta_evidence import (
    extract_cfasta_consensus_fasta,
    extract_cfasta_region_vcf,
)
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.catalog import catalog_genome_for
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.region_selection import (
    READS_EXTRACT_PRESETS,
    is_region_file,
    normalized_regions,
    region_output_suffix,
)
from wgsextract_cli.core.resource_policy import samtools_thread_args
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    ensure_vcf_indexed,
    get_chr_name,
    publish_indexed_vcf,
)
from wgsextract_cli.core.vcf_output import uppercase_vcf
from wgsextract_cli.core.warnings import print_warning
from wgsextract_cli.core.y_contigs import ContigSelection, select_contigs

from ._extract_helpers import (
    BaseArgs,
    alignments_to_fastq,
    base_args,
    cleanup_files,
    derive_output_path,
    region_or_gene,
)
from ._extract_locus import extracted_locus
from ._extract_region import run_region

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
        hint = ""
        if input_path:
            header = get_bam_header(input_path) or ""
            signature = calculate_bam_md5(input_path, header=header)
            genome = catalog_genome_for(header, signature)
            if genome:
                hint = f" Install the matching reference explicitly: wgsextract ref get {genome['code']}"
        if not hint:
            hint = " Select the matching reference with wgsextract ref list, then pass its FASTA with --ref."
        raise UsageError(
            SHARED_LOG_MESSAGES["ref_required_for"].format(task=task) + hint
        )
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
    from wgsextract_cli.policy import y_dna_sex_gate_policy

    from .info.metrics import (
        SEX_MEASUREMENT_UNAVAILABLE,
        SEX_SAMPLING_INCOMPLETE,
        sample_sex_evidence,
    )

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


def run_mito_fasta(params: ConsensusMtParams) -> None:
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        Path(outdir).mkdir(parents=True, exist_ok=True)
        out_fasta = derive_output_path(input_path, outdir, "_MT.fasta")
        extract_cfasta_consensus_fasta(input_path, ["chrM"], out_fasta)
        _published(out_fasta, "mt_fasta")
        return
    base = _setup(params, _CALLING_TOOLS)
    ref = require_reference(base.ref, "mitochondrial extraction", input_path)

    print_warning("ButtonMitoFASTA", threads=base.threads)

    chr_m = get_chr_name(input_path, "MT", base.cram_opt)
    out_bam = derive_output_path(input_path, base.outdir, "_MT_temp.bam")
    out_vcf = derive_output_path(input_path, base.outdir, "_MT_temp.vcf.gz")
    out_fasta = derive_output_path(input_path, base.outdir, "_MT.fasta")
    guard_alignment_output(out_bam, ref)

    temp = [out_bam, out_bam + ".bai", out_vcf, out_vcf + ".tbi"]
    try:
        with cleanup_files(
            temp=temp,
            on_failure=[out_fasta],
            preserve_outputs=atomic_outputs_enabled(),
        ):
            _extract_regions(base, input_path, out_bam, [chr_m], temporary=True)
            _call_haploid_variants(out_bam, ref, out_vcf)

            logging.info(
                SHARED_LOG_MESSAGES["generating_consensus"].format(output=out_fasta)
            )
            from wgsextract_cli.core.atomic_output import safe_output

            with safe_output(out_fasta) as staged, open(staged, "wb") as f:
                run_pipeline(
                    [
                        ["samtools", "faidx", ref, chr_m],
                        ["bcftools", "consensus", "-f", "-", "-H", "1", out_vcf],
                    ],
                    stdout=f,
                    description="Consensus generation",
                )
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Mito FASTA extraction failed: {e}") from e
    _published(out_fasta, "mt_fasta")


def run_mito_vcf(params: CallMtParams) -> None:
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        verify_dependencies(["bcftools", "samtools", "tabix"])
        log_dependency_info(["bcftools", "samtools", "tabix"])
        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        Path(outdir).mkdir(parents=True, exist_ok=True)
        out_vcf = derive_output_path(input_path, outdir, "_MT.vcf.gz")
        if params.ref is not None and params.ref.expanduser().is_file():
            with ConsensusFastaReader(input_path) as reader:
                chr_m = (
                    reader.resolve_contig("MT")
                    if reader.indexed
                    else next(
                        (
                            h.name
                            for h, _, _ in reader.iter_contigs()
                            if h.name.lower() in ("chrm", "mt", "m")
                        ),
                        None,
                    )
                )
            if chr_m is None:
                raise WGSExtractError(
                    f"{input_path} has no mitochondrial contig (chrM/MT)."
                )
            extract_cfasta_region_vcf(
                input_path, params.ref.expanduser(), [chr_m], out_vcf, haploid=True
            )
        else:
            from wgsextract_cli.commands._lineage.cfasta_mt import cfasta_mt_vcf
            from wgsextract_cli.core.atomic_output import safe_output

            with scratch_directory(outdir, prefix=".cfasta_mt_vcf_") as work:
                raw_vcf, _mapped = cfasta_mt_vcf(
                    input_path, params.ref, Path(work), str(Path(work, "mt.vcf.gz"))
                )
                with safe_output(out_vcf) as staged:
                    run_command(["bcftools", "view", "-Oz", "-o", staged, raw_vcf])
                ensure_vcf_indexed(out_vcf)
        _published(out_vcf, "mt_vcf")
        return
    base = _setup(params, _CALLING_TOOLS)
    ref = require_reference(base.ref, "mitochondrial extraction", input_path)

    print_warning("ButtonMitoVCF", threads=base.threads)

    chr_m = get_chr_name(input_path, "MT", base.cram_opt)
    out_bam = derive_output_path(input_path, base.outdir, "_MT_temp.bam")
    out_vcf = derive_output_path(input_path, base.outdir, "_MT.vcf.gz")
    guard_alignment_output(out_bam, ref)

    try:
        with cleanup_files(
            temp=[out_bam, out_bam + ".bai"],
            on_failure=[out_vcf],
            preserve_outputs=atomic_outputs_enabled(),
        ):
            _extract_regions(base, input_path, out_bam, [chr_m], temporary=True)
            logging.info(LOG_MESSAGES["calling_mito_variants"].format(output=out_vcf))
            _call_haploid_variants(out_bam, ref, out_vcf)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Mito VCF extraction failed: {e}") from e
    _published(out_vcf, "mt_vcf")


def run_mt_bam(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)

    mt_chr = get_chr_name(input_path, "MT", base.cram_opt)
    out_file = derive_output_path(input_path, base.outdir, "_mtDNA.bam")

    logging.info(LOG_MESSAGES["extracting_mt"].format(mt_chr=mt_chr, output=out_file))
    try:
        _extract_regions(
            base, input_path, out_file, [mt_chr], contents=f"{mt_chr} reads"
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"mtDNA extraction failed: {e}") from e
    _published(out_file, "mt_bam")


def run_bam_subset(params: ReadsSubsetParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)
    if params.wes:
        _wes_subset(params, base, input_path)
        return
    assert params.fraction is not None
    region = region_or_gene(params.region, params.gene, input_path, base.ref)
    bed = is_region_file(region)
    regions = (
        _samtools_regions(input_path, region, base.cram_opt)
        if region and not bed
        else []
    )

    out_file = derive_output_path(input_path, base.outdir, "_subset.bam")
    guard_alignment_output(
        out_file, *(p for p in (base.ref, region if bed else None) if p)
    )
    logging.info(
        LOG_MESSAGES["subsetting_file"].format(
            fraction=params.fraction, output=out_file
        )
    )
    try:
        with staged_alignment_output(out_file, indexed=False) as staged:
            run_command(
                [
                    "samtools",
                    "view",
                    "-bh",
                    "-s",
                    str(params.fraction),
                    *base.cram_opt,
                    *samtools_thread_args(base.threads),
                ]
                + (
                    [*_bed_multi_args(input_path, region), "-L", region]
                    if bed and region
                    else ["-M"]
                    if len(regions) > 1
                    else []
                )
                + ["-o", staged, "--", input_path, *regions]
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"BAM subsetting failed: {e}") from e
    _published(out_file, "subset_bam")


def _wes_subset(params: ReadsSubsetParams, base: BaseArgs, input_path: str) -> None:
    """The reads in the library's exome regions, optionally a fraction of them."""
    from wgsextract_cli.core.wes_regions import wes_bed

    fraction = params.fraction
    sampled = fraction is not None and fraction < 1
    suffix = "_WES_subset.bam" if sampled else "_WES.bam"
    out_file = derive_output_path(input_path, base.outdir, suffix)
    contigs = sequence_lengths(get_bam_header(input_path, base.cram_opt))
    logging.info(LOG_MESSAGES["subsetting_wes"].format(output=out_file))
    try:
        with wes_bed(contigs, base.outdir, base.ref) as bed:
            if sampled:
                guard_alignment_output(out_file, *(p for p in (base.ref, bed) if p))
                multi = _bed_multi_args(input_path, bed)
                with staged_alignment_output(out_file) as staged:
                    run_command(
                        ["samtools", "view", "-bh", *multi, "-s", str(fraction)]
                        + [*base.cram_opt, "-@", base.threads, "-L", bed]
                        + ["-o", staged, "--", input_path]
                    )
                    run_sam_index(staged, threads=base.threads)
                warn_if_no_reads(out_file, "reads in the exome regions")
            else:
                _extract_regions(
                    base,
                    input_path,
                    out_file,
                    [],
                    bed=bed,
                    contents="reads in the exome regions",
                )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"WES extraction failed: {e}") from e
    _published(out_file, "wes_bam")


def run_ydna_bam(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)

    print_warning("ButtonYOnlyBAM", threads=base.threads)
    _warn_if_female(input_path, base.outdir, base.ref)

    use_poz = params.poz
    selection = y_selection(input_path, base, params.y_scope)
    chr_y = selection.contigs[0]
    suffix = "_Y_poz.bam" if use_poz else f"_Y{_scope_suffix(params.y_scope)}.bam"
    out_bam = derive_output_path(input_path, base.outdir, suffix)

    read = chr_y if use_poz else ", ".join(selection.contigs)
    logging.info(LOG_MESSAGES["extracting_y"].format(chr_y=read, output=out_bam))
    try:
        if use_poz:
            from ._extract_poz import poz_bed

            contigs = sequence_lengths(get_bam_header(input_path, base.cram_opt))
            with poz_bed(contigs, chr_y, base.outdir) as bed:
                _extract_regions(
                    base,
                    input_path,
                    out_bam,
                    [chr_y],
                    bed=bed,
                    contents=f"{chr_y} reads overlapping Poz regions",
                    empty_hint="the Poz preset covers only selected Y regions",
                )
        else:
            _extract_regions(
                base,
                input_path,
                out_bam,
                selection.contigs,
                contents=f"{', '.join(selection.contigs)} reads",
                empty_hint="a female sample has none",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y BAM extraction failed: {e}") from e
    _published_y(out_bam, "y_bam", selection, bam=out_bam)


def run_ydna_vcf(params: CallYParams) -> None:
    use_ybrowse = params.ybrowse
    base = _setup(params, [*_CALLING_TOOLS, "bgzip"] if use_ybrowse else _CALLING_TOOLS)
    input_path = str(params.input)
    if use_ybrowse:
        from ._extract_ybrowse import call_ybrowse

        call_ybrowse(input_path, base)
        return
    ref = require_reference(base.ref, "Y extraction", input_path)

    print_warning("ButtonYOnlyVCF", threads=base.threads)
    _warn_if_female(input_path, base.outdir, base.ref)

    selection = y_selection(input_path, base, params.y_scope, calls=True)
    out_vcf = derive_output_path(
        input_path, base.outdir, f"_Y{_scope_suffix(params.y_scope)}.vcf.gz"
    )

    try:
        with scratch_directory(base.outdir, prefix=".ydna_vcf_") as work:
            out_bam = str(Path(work, "y.bam"))
            _extract_regions(
                base, input_path, out_bam, selection.contigs, temporary=True
            )
            logging.info(LOG_MESSAGES["calling_y_variants"].format(output=out_vcf))
            _call_haploid_variants(out_bam, ref, out_vcf, original_alignment=input_path)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Y VCF extraction failed: {e}") from e
    _published_y(out_vcf, "y_vcf", selection)


def _is_variant_input_path(path: str) -> bool:
    lower = path.lower()
    return lower.endswith(
        (
            ".g.vcf.gz",
            ".g.vcf.bgz",
            ".gvcf.gz",
            ".gvcf.bgz",
            ".vcf.gz",
            ".vcf.bgz",
            ".g.vcf",
            ".gvcf",
            ".vcf",
            ".bcf",
        )
    )


def run_y_mt_extract(params: ReadsExtractParams) -> None:
    input_path = str(params.input)
    if is_cfasta_path(input_path):
        from ._extract_yfull import y_mt_from_cfasta

        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        y_mt_from_cfasta(input_path, outdir, ref=params.ref, t2t=params.t2t)
        return
    if _is_variant_input_path(input_path):
        from ._extract_yfull import y_mt_from_gvcf

        outdir = str(
            (params.outdir or Path(input_path).expanduser().absolute().parent)
            .expanduser()
            .absolute()
        )
        y_mt_from_gvcf(input_path, outdir, ref=params.ref, t2t=params.t2t)
        return
    base = _setup(params, _SAMTOOLS)

    print_warning("ButtonYMTBAM", threads=base.threads)
    _warn_if_female(input_path, base.outdir, base.ref)
    if params.t2t:
        from ._extract_yfull import y_mt_t2t

        y_mt_t2t(base, input_path, params.threads, ref=params.ref)
        return

    selection = y_selection(input_path, base, params.y_scope, mt=True)
    out_bam = derive_output_path(
        input_path, base.outdir, f"_Y_MT{_scope_suffix(params.y_scope)}.bam"
    )

    logging.info(LOG_MESSAGES["extracting_y_mt"].format(output=out_bam))
    try:
        _extract_regions(
            base,
            input_path,
            out_bam,
            selection.contigs,
            contents=f"{' or '.join(selection.contigs)} reads",
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y+MT extraction failed: {e}") from e
    _published_y(out_bam, "y_mt_bam", selection, bam=out_bam)


def run_unmapped(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)

    print_warning("ButtonUnmappedBAM", threads=base.threads)

    out_bam = derive_output_path(input_path, base.outdir, "_unmapped.bam")
    if base.ref:
        guard_alignment_output(out_bam, base.ref)

    logging.info(LOG_MESSAGES["extracting_unmapped"].format(output=out_bam))
    try:
        with staged_alignment_output(out_bam, indexed=False) as staged:
            # -f 4 gets unmapped reads
            run_command(
                [
                    "samtools",
                    "view",
                    "-bh",
                    "-f",
                    "4",
                    *base.cram_opt,
                    "-@",
                    base.threads,
                ]
                + ["-o", staged, input_path]
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Unmapped extraction failed: {e}") from e
    _published(out_bam, "unmapped_bam")
    if bam_has_reads(out_bam) is False:
        # Unlike the other extractions, none can be right: an aligner that
        # dropped its unmapped reads.
        logging.info(f"{input_path} has no unmapped reads.")
    if params.fastq:
        assert base.memory is not None
        fastqs = {
            role: derive_output_path(input_path, base.outdir, f"_unmapped_{tag}")
            for role, tag in (
                ("fastq_r1", "R1.fastq.gz"),
                ("fastq_r2", "R2.fastq.gz"),
                ("fastq_other", "SE.fastq.gz"),
                ("fastq_singletons", "singletons.fastq.gz"),
            )
        }
        alignments_to_fastq(
            out_bam,
            fastqs["fastq_r1"],
            fastqs["fastq_r2"],
            threads=base.threads,
            memory=base.memory,
            temp_parent=base.outdir,
            out_other=fastqs["fastq_other"],
            out_singletons=fastqs["fastq_singletons"],
        )
        for role, path in fastqs.items():
            if Path(path).is_file():
                _published(path, role)


def _samtools_regions(path: str, region: str, cram_opt: list[str]) -> list[str]:
    try:
        return normalized_regions(
            region,
            sequence_lengths(get_bam_header(path, cram_opt)) or None,
            brace_contigs=True,
        )
    except ValueError as exc:
        raise UsageError(f"--region: {exc}") from exc


def run_custom(params: ReadsExtractParams) -> None:
    base = _setup(params, _SAMTOOLS)
    input_path = str(params.input)
    region = region_or_gene(
        params.literal_region or params.region, params.gene, input_path, base.ref
    )
    assert region  # ReadsExtractParams requires a region or gene.

    is_bed = is_region_file(region)
    label = Path(region).name if is_bed else region
    region_suffix = region_output_suffix(region)
    out_bam = derive_output_path(input_path, base.outdir, f"_{region_suffix}.bam")

    logging.info(
        LOG_MESSAGES["extracting_region"].format(region=region, output=out_bam)
    )
    try:
        if is_bed:
            _extract_regions(
                base, input_path, out_bam, [], bed=region, contents=f"reads in {label}"
            )
        else:
            _extract_regions(
                base,
                input_path,
                out_bam,
                _samtools_regions(input_path, region, base.cram_opt),
                contents=f"reads in {label}",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Custom extraction failed: {e}") from e
    locus = extracted_locus(region, out_bam)
    current_result().add_output(
        out_bam, "region_bam", metrics={"locus": locus} if locus else None
    )


def run_reads_extract(params: ReadsExtractParams) -> None:
    if params.region == "mt":
        run_mt_bam(params)
    elif params.region == "y":
        run_ydna_bam(params)
    elif params.region == "ymt":
        run_y_mt_extract(params)
    elif params.region == "unmapped":
        run_unmapped(params)
    else:
        run_custom(params)


cmd_reads_extract = cli_handler(ReadsExtractParams, run_reads_extract)
cmd_mito_fasta = cli_handler(ConsensusMtParams, run_mito_fasta)
cmd_mito_vcf = cli_handler(CallMtParams, run_mito_vcf)
cmd_bam_subset = cli_handler(ReadsSubsetParams, run_bam_subset)
cmd_ydna_vcf = cli_handler(CallYParams, run_ydna_vcf)
cmd_region = cli_handler(ExtractRegionParams, run_region)
