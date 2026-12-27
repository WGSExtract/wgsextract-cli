import logging
import re
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from wgsextract_cli.api._specs.call_variants import VcfIndelParams, VcfSnpParams
from wgsextract_cli.commands.call.contig_calling import (
    call_small_variants,
    calling_contigs,
    calling_jobs,
    fitting_workers,
    populated_contigs,
)
from wgsextract_cli.commands.call.setup import record_variants, setup_caller
from wgsextract_cli.core import ultima
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_groups
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    get_tool_version,
    log_dependency_info,
    reported_tool_version,
    verify_dependencies,
)
from wgsextract_cli.core.mimalloc import bcftools_environment
from wgsextract_cli.core.output_checks import warn_if_no_variants
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.reference_resolver import (
    header_contig_lengths,
)
from wgsextract_cli.core.region_selection import (
    normalized_regions,
    selected_intervals,
)
from wgsextract_cli.core.resource_estimates import (
    estimate_resources,
    preflight_resources,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_ploidy import ploidy_args, sex_samples_args
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
)
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
)
from wgsextract_cli.core.warnings import indexed_read_count, print_warning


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
                f"(detected: {reported_tool_version(version) or 'version not reported'}). Use --no-baq otherwise."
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
    fitting = fitting_workers(contigs, workers)
    memory_workers = fitting if fitting < workers else None
    workers = fitting
    if memory_workers == 1:
        contigs, workers = {}, 0

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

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
    gvcf_contigs = populated_contigs(input_file, ref) if gvcf and not region else {}
    # The gVCF keeps one process per contig, so its records don't change, but
    # --no-parallel runs them one at a time.
    gvcf_workers = min(int(threads) if parallel else 1, len(gvcf_contigs))
    if memory_workers is None:
        gvcf_workers = fitting_workers(gvcf_contigs, gvcf_workers)
    else:
        gvcf_workers = min(gvcf_workers, memory_workers)
    estimate = preflight_resources(
        lambda: estimate_resources(
            task,
            input_paths=[input_file],
            output_dir=outdir,
            temp_dir=scratch_parent(outdir),
            reference=ref,
            threads=str(workers or 1) if contigs else threads,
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
            gvcf_contigs=gvcf_contigs,
            gvcf_workers=gvcf_workers,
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

    access: AccessPattern
    if (variants and workers > 1) or gvcf_workers > 1:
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
                    workers=workers,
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
            from wgsextract_cli.commands.vcf.reference_evidence import write_gvcf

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
                workers=gvcf_workers,
                tool_ref=tool_ref,
                source_path=input_file,
            )
