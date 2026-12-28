import logging
import os
import subprocess
import tempfile
from pathlib import Path

from wgsextract_cli.api.vcf_specs.files import VcfFilterParams, VcfTrioParams
from wgsextract_cli.commands.call.setup import record_variants
from wgsextract_cli.commands.vcf.inputs import require_vcf_input, vcf_input_handler
from wgsextract_cli.core.alignment.health import warn_about_alignment
from wgsextract_cli.core.atomic_output import (
    atomic_outputs_enabled,
    publish_output_set,
    safe_output,
)
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.output_checks import vcf_record_count
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import n_count_paths
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.region_selection import bcftools_region_args
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    popen,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    ensure_vcf_indexed,
    indexed_vcf_publication,
    verify_paths_exist,
)
from wgsextract_cli.core.vcf_headers import vcf_header_ids
from wgsextract_cli.core.vcf_input import (
    _read_header,
    has_spanning_symbolic_variant,
    is_gvcf,
)

from .._extract_helpers import cleanup_files
from .panel_slice import indexed_vcf, resolve_panel_slice
from .trio_alignments import (
    CLUSTER_DISTANCE,
    DEFAULT_MIN_DEPTH,
    is_alignment,
    joint_filter,
    joint_trio_vcf,
    nonpar_x_expression,
    split_multiallelic,
    trio_contig_lengths,
    write_isolated_denovo,
)
from .trio_inputs import TrioInput, read_trio_input, verify_trio_inputs


def _text(path: Path | None) -> str | None:
    return os.fspath(path) if path else None


def write_gaps_bed(ref_path: str, bed_path: str) -> bool:
    """
    Convert the reference's Count-Ns ``_nbin.csv`` sidecar to a BED of N runs.

    The sidecar is tab-separated with ``#`` comment/header lines and columns
    SN, BinID, Start (0-based), Size; numbers carry thousands separators.
    Returns False when the sidecar is missing.
    """
    nbin_file = n_count_paths(ref_path)[1]
    if not Path(nbin_file).exists():
        return False
    with (
        open(nbin_file, encoding="utf-8", newline="\n") as f_in,
        open(bed_path, "w", encoding="utf-8", newline="\n") as f_out,
    ):
        for line in f_in:
            parts = line.rstrip("\n").split("\t")
            if line.startswith("#") or len(parts) < 4:
                continue
            try:
                start = int(parts[2].replace(",", ""))
                size = int(parts[3].replace(",", ""))
            except ValueError:
                continue
            f_out.write(f"{parts[0]}\t{start}\t{start + size}\n")
    return True


def run_filter(params: VcfFilterParams) -> None:
    input_file = require_vcf_input(params)
    verify_paths_exist({"--input": input_file})

    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])

    logging.debug(f"Input file: {str(absolute_path(input_file))}")

    outdir = os.fspath(params.outdir or absolute_path(input_file).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")
    out_vcf = str(Path(outdir, "filtered.vcf.gz"))

    scope = resolve_panel_slice(params, input_file)
    expr_args = ["-i", params.expr] if params.expr else []
    input_vcf = scope.prepared if scope else indexed_vcf(input_file)
    if Path(out_vcf).exists() and any(
        Path(p).exists() and os.path.samefile(out_vcf, p)
        for p in (input_file, input_vcf)
    ):
        raise UsageError(
            f"vcf filter would overwrite its input {input_file}; "
            "choose another --outdir."
        )
    logging.info(LOG_MESSAGES["vcf_filtering"].format(input=input_vcf, output=out_vcf))
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_filter_"
    ) as work:
        region_args = (
            scope.args(work)
            if scope is not None
            else bcftools_region_args(params.region, vcf=input_vcf)
        )
        exclude_args = []
        if params.exclude_near_gaps:
            md5_sig = calculate_bam_md5(input_file, None)
            lib = ReferenceLibrary(params.ref, md5_sig, input_path=input_file)
            gaps_bed = str(Path(work, "gaps.bed"))
            if not lib.fasta:
                warn(
                    "gaps_not_excluded",
                    "Gap exclusion requested but reference genome not resolved.",
                )
            elif write_gaps_bed(lib.fasta, gaps_bed):
                logging.info(f"Excluding variants in reference N runs ({lib.fasta})")
                exclude_args = ["-T", f"^{gaps_bed}"]
            else:
                warn(
                    "gaps_not_excluded",
                    "Gap exclusion requested but Count Ns output (_nbin.csv) not found.",
                )
        partial = [out_vcf, out_vcf + ".tbi", out_vcf + ".csi"]
        try:
            with cleanup_files(
                on_failure=partial, preserve_outputs=atomic_outputs_enabled()
            ):
                with safe_output(out_vcf) as staged:
                    run_command(
                        ["bcftools", "view"]
                        + region_args
                        + expr_args
                        + exclude_args
                        + ["-Oz", "-o", staged, input_vcf]
                    )
                ensure_vcf_indexed(out_vcf)
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            raise WGSExtractError(f"VCF filtering failed: {e}") from e
    record_variants(out_vcf, "filtered_vcf", vcf_record_count(out_vcf))


cmd_filter = vcf_input_handler(VcfFilterParams, run_filter)


# bcftools genotype classes: "mis" is a missing genotype (a parent with no record
# here is ./. after the merge; GT="." never matches it), "AA" is diploid hom-alt
# ("hom" would also match 0/0), and "A" is haploid alt (gated to male non-PAR X).
_TRIO_MODES = ("denovo", "recessive", "comphet")


def _vcf_trio_expressions(
    mode: str, merged_vcf: str, *, header: str | None = None
) -> tuple[str, str | None]:
    # Each input was reduced to its selected sample; bcftools merge preserves
    # input order, even when --force-samples renames duplicate labels.
    p_idx, m_idx, f_idx = 0, 1, 2
    p, m, f = (f"GT[{i}]" for i in (p_idx, m_idx, f_idx))
    if header is None:
        header = run_command(
            ["bcftools", "view", "-h", merged_vcf], capture_output=True
        ).stdout
    nonpar_x = nonpar_x_expression(header)
    if mode == "recessive":
        # Autosomal recessive, X-linked recessive in a son (carrier mother on
        # non-PAR X, regardless of father's genotype), or X-linked recessive in
        # a daughter (carrier mother and hemizygous alt father on non-PAR X).
        if nonpar_x:
            pattern = (
                f'({p}="AA" && {m}="het" && '
                f'({f}="het" || ({nonpar_x} && {f}="A"))) || '
                f'({nonpar_x} && {p}="A" && {m}="het")'
            )
        else:
            pattern = f'{p}="AA" && {m}="het" && {f}="het"'
        return pattern, None
    formats = vcf_header_ids(header, "FORMAT")

    def confidence(idx: int) -> tuple[str, str]:
        if "GQ" not in formats:
            # Valid expressions even without a GQ field.
            return (
                f'(GT[{idx}]="ref" && GT[{idx}]="het")',
                f'(GT[{idx}]="ref" || GT[{idx}]!="ref")',
            )
        assessed = f'(GT[{idx}]!~"\\." && GQ[{idx}]!="." && GQ[{idx}]>=20)'
        uncertain = f'(GT[{idx}]~"\\." || GQ[{idx}]="." || GQ[{idx}]<20)'
        if "FT" in formats:
            passed = f'(FT[{idx}]="PASS" || FT[{idx}]=".")'
            failed = f'(FT[{idx}]!="PASS" && FT[{idx}]!=".")'
            assessed = f"({assessed} && {passed})"
            uncertain = f"({uncertain} || {failed})"
        return assessed, uncertain

    (ma, mu), (fa, fu) = confidence(m_idx), confidence(f_idx)
    confident = f"({ma} && {fa})"
    uncertain = f"({mu} || {fu})"
    mr, fr = f'({m}="ref" || {mu})', f'({f}="ref" || {fu})'
    if mode == "denovo":
        child_dn = (
            f'({p}="het" || ({nonpar_x} && {p}="A"))' if nonpar_x else f'{p}="het"'
        )
        pattern = f'{child_dn} && {m}="ref" && {f}="ref"'
        child_assessed, _ = confidence(p_idx)
        confident = f"({child_assessed} && {confident})"
        possible = f"{child_dn} && {mr} && {fr}"
    elif mode == "comphet":
        father_carrier = (
            f'({f}="het" || ({nonpar_x} && {f}="A"))' if nonpar_x else f'{f}="het"'
        )
        pattern = (
            f'{p}="het" && (({m}="het" && {f}="ref") || '
            f'({m}="ref" && {father_carrier}))'
        )
        mh = f'({m}="het" || {mu})'
        fh = (
            f'({f}="het" || ({nonpar_x} && {f}="A") || {fu})'
            if nonpar_x
            else f'({f}="het" || {fu})'
        )
        possible = f'{p}="het" && (({mh} && {fr}) || ({mr} && {fh}))'
    else:
        raise KeyError(mode)
    return f"({pattern}) && {confident}", f"({possible}) && {uncertain}"


def _summarize_trio_output(
    mode: str, out_vcf: str, *, has_csq: bool | None = None
) -> int | None:
    """Log the mode's variant (and HIGH impact) counts and record its output."""
    metrics: dict[str, int | None] = {"variants": None}
    try:
        metrics["variants"] = vcf_record_count(out_vcf)
        summary = f"{mode.upper()} results: {metrics['variants']} total variants"
        if has_csq is None:
            has_csq = "ID=CSQ," in _read_header(out_vcf)
        if has_csq:
            command = ["bcftools", "query", "-i", 'CSQ~"HIGH"', "-f", "%POS\n", out_vcf]
            with tempfile.TemporaryFile(dir=Path(out_vcf).parent) as err:
                with popen(
                    command, stdout=subprocess.PIPE, stderr=err, text=True
                ) as proc:
                    assert proc.stdout is not None
                    metrics["high_impact"] = sum(1 for _ in proc.stdout)
                    if proc.wait():
                        raise subprocess.CalledProcessError(proc.returncode, command)
            summary += f", {metrics['high_impact']} HIGH impact"
        logging.info(summary)
    except (OSError, subprocess.SubprocessError) as e:
        logging.debug("Could not summarize trio filter output %s: %s", out_vcf, e)
    current_result().add_output(out_vcf, f"trio_{mode}", metrics=metrics)
    current_result().add_metrics(**{f"{mode}_variants": metrics["variants"]})
    return metrics["variants"]


def _gvcf_reference(
    params: VcfTrioParams, inputs: dict[str, TrioInput], proband: str
) -> str | None:
    """Resolve the FASTA for `--gvcf`: bcftools then fills each sample's
    reference block in at the other samples' sites. Without it, a block
    that starts before the child's site cannot establish a parental call."""
    if not any(is_gvcf(item.prepared, item.header) for item in inputs.values()):
        return None
    ref = ReferenceLibrary(params.ref, None, input_path=proband).fasta
    if not ref:
        warn(
            "gvcf_reference_missing",
            "The trio includes gVCFs but no reference was found (--ref); their "
            "reference blocks only count where they start at a variant.",
        )
    return ref


def run_trio(params: VcfTrioParams) -> None:
    verify_dependencies(["bcftools", "tabix"])

    proband = _text(params.proband or params.vcf_input or params.input)
    mother = _text(params.mother)
    father = _text(params.father)
    if not proband or not mother or not father:
        raise WGSExtractError(
            "Proband (--proband, --vcf-input, or --input), --mother, and --father "
            "(VCFs, or BAM/CRAMs) are all required."
        )
    verify_paths_exist({"--proband": proband, "--mother": mother, "--father": father})

    outdir = os.fspath(params.outdir or absolute_path(proband).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    result = current_result()
    result.set_manifest_stem(Path(outdir, "trio"))
    for path, role in ((proband, "proband"), (mother, "mother"), (father, "father")):
        result.add_input(path, role)
    modes = [params.mode] if params.mode != "all" else list(_TRIO_MODES)

    alignments = [is_alignment(p) for p in (proband, mother, father)]
    selections = (params.proband_sample, params.mother_sample, params.father_sample)
    if all(alignments):
        if any(s is not None for s in selections):
            raise UsageError("The trio --*-sample options are only for VCF inputs.")
        _trio_from_alignments(params, [proband, mother, father], outdir, modes)
        return
    if any(alignments):
        raise WGSExtractError(
            "Give all three as VCFs or all three as BAM/CRAMs; a trio can't mix them."
        )

    roles = ("proband", "mother", "father")
    sources = (proband, mother, father)
    for mode in modes:
        names = [f"trio_{mode}.vcf.gz"]
        if mode in ("denovo", "comphet"):
            names.append(f"trio_{mode}_inconclusive.vcf.gz")
        for name in names:
            output = Path(outdir, name)
            if output.exists() and any(output.samefile(path) for path in sources):
                raise UsageError(
                    f"vcf trio would overwrite its input {output}; "
                    "choose another --outdir."
                )
    inputs = {
        role: read_trio_input(path, sample, role)
        for role, path, sample in zip(roles, sources, selections, strict=True)
    }
    reference = _gvcf_reference(params, inputs, proband)
    mappings, lengths = verify_trio_inputs(inputs, reference)
    region_args = bcftools_region_args(params.region, lengths=lengths)
    region = region_args[1] if region_args else None
    gvcf_args = ["--gvcf", reference] if reference else []

    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_trio_"
    ) as work:
        merged_vcf = str(Path(work, "merged_trio.vcf.gz"))
        try:
            normalized = [
                inputs[role].select(work, role, region, mappings[role])
                for role in roles
            ]
            if gvcf_args and any(
                has_spanning_symbolic_variant(vcf, region) for vcf in normalized
            ):
                raise UsageError(
                    "vcf trio cannot merge gVCF reference blocks with spanning symbolic "
                    "variants: bcftools would discard their INFO/END. Remove those "
                    "variants for the gVCF trio and analyze them separately."
                )
            run_command(
                ["bcftools", "merge", "--force-samples", *gvcf_args, "-Oz", "-o"]
                + [merged_vcf]
                + region_args
                + normalized,
                capture_output=True,
            )
            ensure_vcf_indexed(merged_vcf)
            # One record per ALT: merging a child's A>T with a mother's A>G
            # makes ALT T,G, where "het" can't tell the mother's G from the T.
            merged_vcf = split_multiallelic(
                merged_vcf, str(Path(work, "merged_split.vcf.gz"))
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"VCF trio merge failed: {e}") from e

        merged_header = _read_header(merged_vcf)
        has_csq = "ID=CSQ," in merged_header
        for mode in modes:
            out_vcf = str(Path(outdir, f"trio_{mode}.vcf.gz"))
            logging.info(
                LOG_MESSAGES["vcf_trio_analysis"].format(mode=mode, output=out_vcf)
            )
            filter_expr, inconclusive_expr = _vcf_trio_expressions(
                mode, merged_vcf, header=merged_header
            )
            _publish_trio_mode(
                mode, merged_vcf, outdir, filter_expr, inconclusive=inconclusive_expr
            )
            logging.info(LOG_MESSAGES["vcf_trio_complete"].format(output=out_vcf))
            _summarize_trio_output(mode, out_vcf, has_csq=has_csq)
            if inconclusive_expr:
                inconclusive = str(Path(outdir, f"trio_{mode}_inconclusive.vcf.gz"))
                count = _summarize_trio_output(
                    f"{mode}_inconclusive", inconclusive, has_csq=has_csq
                )
                if count:
                    warn(
                        "inconclusive_parent_genotypes",
                        f"{count:,} {mode} candidates have inconclusive inheritance: "
                        "a parental genotype is missing, partial, filtered, "
                        "or lacks GQ >=20. "
                        f"They are not classified as {mode}; see {inconclusive}.",
                        count=count,
                        mode=mode,
                    )


cmd_trio = vcf_input_handler(VcfTrioParams, run_trio)


def _trio_from_alignments(
    params: VcfTrioParams, alignments: list[str], outdir: str, modes: list[str]
) -> None:
    from wgsextract_cli.commands.inspect.metrics import sample_sex
    from wgsextract_cli.core.sample_ploidy import (
        accession_ploidy_args,
        ploidy_args,
        sex_dependent_ploidy,
    )
    from wgsextract_cli.core.utils import get_resource_threads

    verify_dependencies(["bcftools", "tabix", "samtools"])
    proband = alignments[0]
    # Joint calling compares reads at the same positions: the chromosomes being
    # called must have the same names and lengths in all three (extra decoy or
    # alt contigs don't matter).
    from wgsextract_cli.core.region_selection import normalized_regions

    region = params.region
    try:
        called = [trio_contig_lengths(a, region) for a in alignments]
        if region:
            region = ",".join(normalized_regions(region, called[0]))
    except ValueError as exc:
        raise UsageError(f"--region: {exc}") from exc
    if not called[0]:
        raise WGSExtractError(
            f"{proband} has none of the chromosomes to call "
            f"({region or 'chr1-22, chrX'})."
        )
    for role, alignment, contigs in zip(
        ("mother", "father"), alignments[1:], called[1:], strict=True
    ):
        if contigs != called[0]:
            differing = sorted(
                name
                for name in set(called[0]) | set(contigs)
                if called[0].get(name) != contigs.get(name)
            )
            raise WGSExtractError(
                f"The {role}'s alignment {Path(alignment).name} isn't on the same "
                f"reference as the proband's (chromosomes differ: "
                f"{', '.join(differing[:5])}); realign them to one reference."
            )
    lib = ReferenceLibrary(
        params.ref, calculate_bam_md5(proband, None), input_path=proband
    )
    if not lib.fasta:
        raise WGSExtractError(
            "Reference genome required to genotype the trio's alignments; pass --ref."
        )
    ploidy = ploidy_args(None, None, lib, options=None)

    sex_dependent = sex_dependent_ploidy(ploidy, contigs=set(called[0]))
    # An arbitrary sex code is harmless only when all called ploidies agree.
    proband_sex = params.proband_sex
    if not proband_sex and sex_dependent:
        inferred = sample_sex(proband, outdir, reference=lib.fasta)
        if inferred not in ("Male", "Female"):
            raise WGSExtractError(
                f"Couldn't tell the proband's sex from {proband}'s chrX/chrY coverage; "
                "pass --proband-sex male or female."
            )
        proband_sex = inferred.lower()
    proband_sex = "M" if proband_sex == "male" else "F"
    for alignment in alignments:
        warn_about_alignment(alignment, lib.fasta)
    threads = int(get_resource_threads(params.threads))
    with accession_ploidy_args(ploidy, called[0], outdir) as named_ploidy:
        joint = joint_trio_vcf(
            alignments,
            [proband_sex, "F", "M"],
            lib.fasta,
            named_ploidy or ploidy,
            str(Path(outdir, "trio_joint.vcf.gz")),
            region,
            threads,
        )
    logging.info(f"Joint trio genotypes: {joint}")
    current_result().set_reference(lib.fasta, lib.build)
    current_result().add_output(joint, "trio_joint")
    min_depth = params.min_depth or DEFAULT_MIN_DEPTH
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_trio_"
    ) as work:
        split = split_multiallelic(joint, str(Path(work, "split.vcf.gz")))
        split_header = run_command(
            ["bcftools", "view", "-h", split], capture_output=True
        ).stdout
        nonpar_x = nonpar_x_expression(split_header)
        for mode in modes:
            _filter_joint_trio(mode, split, outdir, min_depth, nonpar_x=nonpar_x)


def _publish_trio_mode(
    mode: str,
    source: str,
    outdir: str,
    expression: str,
    *,
    inconclusive: str | None = None,
    isolate: bool = False,
) -> tuple[int, int] | None:
    """Publish a mode's primary VCF and companions only once every index exists."""
    counts = None
    try:
        with tempfile.TemporaryDirectory(dir=outdir, prefix=".wgse_trio_") as work:

            def filtered(label: str, expr: str) -> Path:
                path = Path(work, f"trio_{label}.vcf.gz")
                run_command(
                    ["bcftools", "view", "-i", expr, "-Oz", "-o", str(path), source],
                    capture_output=True,
                )
                ensure_vcf_indexed(str(path))
                return path

            primary = filtered(mode, expression)
            staged = []
            if inconclusive:
                staged.append(filtered(f"{mode}_inconclusive", inconclusive))
            if isolate:
                isolated = Path(work, "trio_denovo_isolated.vcf.gz")
                counts = write_isolated_denovo(str(primary), str(isolated))
                staged.append(isolated)
            outputs = {}
            retire = []
            for path in [*staged, primary]:
                files, obsolete = indexed_vcf_publication(path, Path(outdir, path.name))
                outputs.update(files)
                retire.extend(obsolete)
            publish_output_set(outputs, retire=retire, checkpoint=checkpoint)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"VCF trio filtering failed for {mode}: {e}") from e
    return counts


def _filter_joint_trio(
    mode: str,
    split: str,
    outdir: str,
    min_depth: int,
    *,
    nonpar_x: str | None = None,
) -> None:
    out_vcf = str(Path(outdir, f"trio_{mode}.vcf.gz"))
    logging.info(LOG_MESSAGES["vcf_trio_analysis"].format(mode=mode, output=out_vcf))
    counts = _publish_trio_mode(
        mode,
        split,
        outdir,
        joint_filter(mode, min_depth, nonpar_x=nonpar_x),
        isolate=mode == "denovo",
    )
    logging.info(LOG_MESSAGES["vcf_trio_complete"].format(output=out_vcf))
    _summarize_trio_output(mode, out_vcf)
    if counts is not None:
        isolated_vcf = str(Path(outdir, "trio_denovo_isolated.vcf.gz"))
        isolated, total = counts
        current_result().add_output(
            isolated_vcf, "trio_denovo_isolated", metrics={"variants": isolated}
        )
        current_result().add_metrics(denovo_isolated_variants=isolated)
        logging.info(
            f"{isolated:,} of the {total:,} de novo candidates have no other within "
            f"{CLUSTER_DISTANCE:,} bp (clusters are typically misaligned reads in "
            f"repeats): {isolated_vcf}"
        )
