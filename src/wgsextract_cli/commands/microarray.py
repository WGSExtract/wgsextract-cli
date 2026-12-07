import contextlib
import logging
import re
import subprocess
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from pyliftover import LiftOver

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayParams
from wgsextract_cli.cli.registration.microarray import register as register
from wgsextract_cli.core.aadr_resources import AADR_2M_FILENAME, require_aadr_2m
from wgsextract_cli.core.alignment.health import warn_about_alignment
from wgsextract_cli.core.builds import (
    is_hg37_build,
    is_hg38_build,
    is_t2t_build,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genotype_qc import (
    region_targets,
    warn_about_genotypes,
    warn_low_depth,
)
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.microarray.aadr import (
    aadr_chain,
    aadr_panel,
    build_aadr_target,
    validate_aadr_sample_id,
)
from wgsextract_cli.core.microarray.formats import (
    COMBINED_V3_FORMAT,
    resolve_format_key,
)
from wgsextract_cli.core.microarray.identity import identity_policy, load_rsid_map
from wgsextract_cli.core.microarray.indels import (
    call_manifest_indels,
    indel_manifest_bindings,
)
from wgsextract_cli.core.microarray.quality import quality_policy
from wgsextract_cli.core.microarray.quirks import (
    load_strand_quirks,
    quirks_mode,
)
from wgsextract_cli.core.microarray.targets import (
    build_genome_wide_target,
    fetch_requested_chains,
    installed_lifted_chain,
    is_genome_wide_target,
    lifted_chain,
    output_chain_key,
)
from wgsextract_cli.core.microarray.templates import (
    GenotypeTally,
    _resolve_templates_roots,
    get_template_format,
)
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.raw._io import resolve_ref_for_dfna
from wgsextract_cli.core.raw.dfasta_targets import (
    dfasta_contig_lengths,
    dfasta_to_temp_gvcf,
    extract_dfasta_target_vcf,
    validate_dfasta_microarray_params,
)
from wgsextract_cli.core.raw.reader import is_dfasta_file
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.region_selection import bcftools_region_args
from wgsextract_cli.core.results import FileRecord, current_result
from wgsextract_cli.core.sample_ploidy import ploidy_args, sex_samples_args
from wgsextract_cli.core.table_writer import (
    Column,
    check_format,
    provenance,
    table_path,
    write_table,
)
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    get_resource_threads,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    is_vcf_path,
    verify_paths_exist,
)
from wgsextract_cli.core.variant_sample import indexed_sample_vcf, prepare_input_vcf
from wgsextract_cli.core.warnings import print_warning

from ._microarray import reuse
from ._microarray.combined import (
    _write_microarray_combined_kit,
    record_kept,
    record_microarray_run,
    replay_liftover,
)
from ._microarray.outputs import PACKAGED_ASSETS as PACKAGED_ASSETS
from ._microarray.outputs import (
    _convert_microarray_outputs,
    _liftover_chain_for,
)
from ._microarray.outputs import _template_search_roots as _template_search_roots
from ._microarray.vcf import (
    _alignment_chromosomes,
    _prepare_microarray_vcf,
    _prepare_vcf_target_tab_for_input,
)

_HG19_TO_HG38 = "hg19ToHg38.over.chain.gz"


def _target_root(lib: ReferenceLibrary) -> str | None:
    """Where the genome-wide target is built: beside a FASTA kept outside the
    library when chip templates are found from there (the target is built from
    those), else in the library."""
    if lib.beside_fasta and lib.root:
        library = absolute_path(lib.root)
        if any(
            not absolute_path(t).is_relative_to(library)
            for t in _resolve_templates_roots(lib.beside_fasta)
        ):
            return lib.beside_fasta
    return lib.root


def run_microarray(params: MicroarrayParams) -> None:
    """``microarray``."""
    with contextlib.ExitStack() as cleanup:
        _run(params, cleanup)


def _run(params: MicroarrayParams, cleanup: contextlib.ExitStack) -> None:
    quality_policy(params)
    if quirks_mode(params) == "vendor":
        load_strand_quirks()
    identity = identity_policy(params)
    if identity.resolve_rsids:
        load_rsid_map()
    if identity.needs_alleles:
        logging.warning(
            "Strand masking checks only biallelic input REF/ALT sites. "
            "Reference-only and absent sites cannot be classified without probe alleles; "
            "no vendor or mitochondrial strand is inferred."
        )
    if not params.input:
        raise UsageError(SHARED_LOG_MESSAGES["input_required"])
    input_path = str(params.input)
    verify_paths_exist({"--input": input_path})
    indel_bindings = indel_manifest_bindings(params)

    verify_dependencies(["bcftools", "tabix", "bgzip", "samtools"])
    log_dependency_info(["bcftools", "tabix", "bgzip", "samtools"])
    table_format = params.table_format
    check_format(table_format)
    is_vcf = is_vcf_path(input_path)
    is_dfasta = not is_vcf and is_dfasta_file(input_path)
    is_variant_input = is_vcf or is_dfasta
    if is_dfasta:
        validate_dfasta_microarray_params(
            sample=params.sample, min_dp=params.min_dp, min_gq=params.min_gq
        )
        params = replace(
            params,
            min_dp=0,
            min_gq=0,
            assume_hom_ref=False
            if params.assume_hom_ref is None
            else params.assume_hom_ref,
        )
    elif params.sample and not is_vcf:
        raise UsageError(
            "--sample picks one sample of a multi-sample VCF; BAM/CRAM input "
            "is called as one sample."
        )

    logging.debug(f"Input file: {str(absolute_path(input_path))}")

    threads = get_resource_threads(params.threads)
    outdir = (
        str(params.outdir) if params.outdir else str(absolute_path(input_path).parent)
    )
    calling_outdir = outdir
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")

    if is_dfasta:
        dfna_ref = resolve_ref_for_dfna(params.ref, input_path)
        lib = ReferenceLibrary(
            dfna_ref or (str(params.ref) if params.ref else None), None
        )
    else:
        md5_sig = calculate_bam_md5(input_path, None)
        lib = ReferenceLibrary(
            str(params.ref) if params.ref else None, md5_sig, input_path=input_path
        )

    ref_fasta = lib.fasta
    ref_vcf_tab = str(params.ref_vcf_tab) if params.ref_vcf_tab else lib.ref_vcf_tab
    if params.ref_vcf_tab and not Path(params.ref_vcf_tab).is_file():
        raise WGSExtractError(f"--ref-vcf-tab not found: {params.ref_vcf_tab}")
    ploidy_file = str(params.ploidy_file) if params.ploidy_file else lib.ploidy_file
    requested = params.formats.split(",")
    aadr_panels = [panel for key in requested if (panel := aadr_panel(key))]
    legacy_requested = any(aadr_panel(key) is None for key in requested)
    lifter = None
    aadr_chain_file = None
    if aadr_panels:
        validate_aadr_sample_id(params.aadr_sample_id)
        if "2m" in aadr_panels:
            if not (is_hg37_build(lib.build or "") or is_hg38_build(lib.build or "")):
                raise WGSExtractError(
                    "AADR 2M requires GRCh37 or GRCh38; its CHM13/T2T "
                    "projection is not supported."
                )
            require_aadr_2m(lib.resource_root("aadr/" + AADR_2M_FILENAME))
        # AADR targets, reuse inputs, exports and manifest probes share this chain.
        aadr_chain_file = aadr_chain(
            lib.build,
            outdir,
            lib.resource_root(_HG19_TO_HG38),
            allow_download="2m" not in aadr_panels,
        )
        lifter = LiftOver(aadr_chain_file) if aadr_chain_file else None

    logging.debug(f"Resolved Reference FASTA: {ref_fasta}")
    logging.debug(f"Resolved Target SNP Tab: {ref_vcf_tab}")
    logging.debug(f"Resolved Ploidy File: {ploidy_file}")
    if lib.liftover_chain:
        logging.debug(f"Resolved Liftover Chain: {lib.liftover_chain}")

    if not ref_fasta or not Path(ref_fasta).is_file():
        message = SHARED_LOG_MESSAGES["ref_required_for"].format(
            task="microarray generation"
        )
        raise WGSExtractError(message)
    current_result().set_reference(ref_fasta, lib.build)
    if indel_bindings and not (
        is_hg37_build(lib.build or "")
        or is_hg38_build(lib.build or "")
        or is_t2t_build(lib.build or "")
    ):
        raise WGSExtractError(
            "Indel manifests require a known GRCh37 or GRCh38 reference, "
            "or supported CHM13 for no-call masking."
        )

    vcf_sample, gvcf = None, is_dfasta
    if is_vcf:
        vcf_sample, gvcf, params = _vcf_input_layout(params)
    if is_dfasta:
        from wgsextract_cli.commands.raw_consensus import _strip_raw_suffixes

        base_name = _strip_raw_suffixes(input_path)
    else:
        base_name = input_stem(input_path)
    if vcf_sample:
        base_name += "_" + re.sub(r"[^A-Za-z0-9._-]", "_", vcf_sample)

    def check_depth() -> None:
        if not is_variant_input:
            warn_low_depth(
                input_path,
                region_targets(params.region),
                outdir=outdir,
                ref=ref_fasta,
                min_depth=params.qc_min_depth,
                region=params.region,
            )

    if lib.build and is_t2t_build(lib.build):
        from ._microarray.chm13 import run_chm13

        check_depth()
        try:
            chm13_params = params
            if is_dfasta:
                dfna_tmp = cleanup.enter_context(
                    tempfile.TemporaryDirectory(prefix="wgse_dfasta_chm13_")
                )
                chm13_params = replace(
                    params,
                    input=dfasta_to_temp_gvcf(
                        input_path,
                        ref_fasta,
                        dfna_tmp,
                        region=params.region,
                        threads=threads,
                    ),
                )
            elif vcf_sample:
                chm13_params = replace(
                    params,
                    input=Path(
                        indexed_sample_vcf(input_path, vcf_sample, outdir, cleanup)
                    ),
                )
            combined = run_chm13(
                chm13_params,
                lib,
                ref_fasta,
                outdir,
                threads,
                indel_bindings=indel_bindings,
                base_name=base_name,
                sample=vcf_sample,
                gvcf=gvcf,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise WGSExtractError(f"CHM13 microarray failed: {error}") from error
        if table_format:
            _export_genotypes(
                str(combined),
                table_path(Path(outdir, f"{base_name}_genotypes"), table_format),
                table_format,
                provenance(
                    [input_path],
                    reference_build="GRCh37 (projected from CHM13v2.0)",
                    sorted_by="the CHM13 site map's GRCh37 order",
                ),
            )
        return

    # Calling an alignment needs its build's ploidy; an unrecognised build is
    # refused rather than called all-diploid (#1334). A VCF or dFASTA isn't called.
    ploidy = (
        []
        if is_variant_input
        else ploidy_args(None, ploidy_file, lib, options="--ploidy-file")
    )
    if legacy_requested:
        lib.liftover_chain = _liftover_chain_for(lib, download=params.download is True)

    if (
        not params.ref_vcf_tab
        and (not aadr_panels or legacy_requested)
        and lib.root
        and lib.build
        and (
            not ref_vcf_tab
            or any(
                is_genome_wide_target(ref_vcf_tab, root, lib.build)
                for root in lib.resource_roots
            )
        )
        and (target_root := _target_root(lib))
    ):
        # A library set up with `ref bootstrap` has the chip templates but no
        # genome-wide target: build it from them, and rebuild one an older
        # version of the CLI built. A requested GRCh38 template (FTDNA's Y
        # files) needs its chain installed first for its markers to join it.
        keys = [k for k in params.formats.split(",") if aadr_panel(k) is None]
        fetch_requested_chains(lib.root, keys, lib.resource_roots)
        ref_vcf_tab = build_genome_wide_target(
            target_root,
            lib.build,
            _template_search_roots(ref_fasta, lib),
            lib.resource_roots,
        )

    # Reuse what an earlier run made from these same inputs (see
    # _microarray/reuse.py); regenerate only what changed or is missing.
    if not ref_vcf_tab and not aadr_panels:
        raise WGSExtractError(
            "--ref-vcf-tab is required and could not be auto-resolved."
        )
    if ref_vcf_tab and not Path(ref_vcf_tab).is_file():
        raise WGSExtractError(f"--ref-vcf-tab not found: {ref_vcf_tab}")
    Path(outdir).mkdir(parents=True, exist_ok=True)
    input_chroms = None
    if params.region and is_dfasta:
        region_args = bcftools_region_args(
            params.region, lengths=dfasta_contig_lengths(input_path) or None
        )
    elif params.region and not is_vcf:
        input_chroms = _alignment_chromosomes(input_path, ref_fasta)
        region_args = bcftools_region_args(
            params.region, lengths=dict.fromkeys(input_chroms)
        )
    else:
        region_args = bcftools_region_args(params.region, vcf=input_path)
    # Resolve declarations and evidence before deciding outputs are fresh.
    sex_args = cleanup.enter_context(
        sex_samples_args(
            input_path,
            outdir,
            ploidy,
            region=region_args[1] if region_args else None,
            reference=ref_fasta,
        )
    )
    inputs = reuse.run_inputs(
        params,
        input_path=input_path,
        ref_fasta=ref_fasta,
        build=lib.build,
        ref_vcf_tab=ref_vcf_tab,
        ploidy_file=ploidy_file,
        liftover_chain=lib.liftover_chain,
        sample=vcf_sample,
        aadr_panels=aadr_panels,
        aadr_chain=aadr_chain_file,
    )
    if vcf_sample:
        inputs["vcf_sample_preparation_policy"] = "contig-aware-v1"
    if is_variant_input:
        inputs["vcf_snp_evidence_policy"] = "original-record-alleles-v1"
        # Outputs from before issue #1242 called unindexed VCFs without
        # matching their contig names to the targets'.
        inputs["vcf_preparation_policy"] = "indexed-contig-normalization-v1"
    if is_dfasta:
        inputs["dfasta_target_extraction_policy"] = "indexed-site-vcf-v1"
    units, unit_formats = _output_units(
        params, outdir, base_name, indel_bindings, bool(aadr_panels), table_format
    )
    from wgsextract_cli.core.microarray.resource_identity import resource_identity
    from wgsextract_cli.core.microarray.templates import template_resource_paths

    for key, item in unit_formats.items():
        if not aadr_panel(item):
            units[key].extra["templates"] = [
                resource_identity(path)
                for path in template_resource_paths(
                    _template_search_roots(ref_fasta, lib), key
                )
            ]
            if key == COMBINED_V3_FORMAT:
                chain = (
                    lifted_chain(lib.root, "NCBI36", lib.resource_roots)
                    if params.download is True and lib.root
                    else installed_lifted_chain(lib.root, "NCBI36", lib.resource_roots)
                )
                units[key].extra[output_chain_key("NCBI36")] = resource_identity(chain)
            elif (fmt := get_template_format(key)) and (lifted := fmt.get("build")):
                chain = lifted_chain(lib.root, lifted, lib.resource_roots)
                units[key].extra[output_chain_key(lifted)] = resource_identity(chain)
    for unit in units.values():
        reuse.check(unit, inputs)
    stale = [key for key, unit in units.items() if not unit.fresh]
    combined_unit = units.get(reuse.COMBINED)
    kept_kit = (
        combined_unit.output_with_role("combined_kit")
        if combined_unit and combined_unit.fresh
        else None
    )
    if not stale:
        logging.info(
            "Every requested microarray output is up to date (its inputs are "
            "unchanged); reusing them. Delete an output's .inputs.json to "
            "regenerate it."
        )
        _finish_run(params, units, inputs, outdir, base_name, kept_kit, vcf_sample)
        return
    if kept_kit and all(
        key in unit_formats
        and aadr_panel(unit_formats[key]) is None
        and key not in indel_bindings
        for key in stale
    ):
        # Only vendor kits are missing or stale: convert them from the kept
        # combined kit instead of calling the genotypes again.
        logging.info(
            f"Reusing {Path(kept_kit).name} (its inputs are unchanged); "
            f"generating {', '.join(stale)}"
        )
        tallies = _convert_microarray_outputs(
            params=params,
            outdir=outdir,
            base_name=base_name,
            lib=lib,
            combined_kit_txt=kept_kit,
            ref_fasta=ref_fasta,
            start_total=time.time(),
            formats=[unit_formats[key] for key in stale],
            resolve_template_roots=_template_search_roots,
        )
        _finish_run(
            params, units, inputs, outdir, base_name, kept_kit, vcf_sample, tallies
        )
        return
    check_depth()

    if aadr_panels:
        calling_outdir, ref_vcf_tab, legacy_target, legacy_workdir = _aadr_targets(
            aadr_panels,
            outdir,
            ref_vcf_tab,
            lifter,
            is_vcf=is_variant_input,
            legacy_requested=legacy_requested,
            explicit_target=bool(params.ref_vcf_tab),
            lib=lib,
        )
    else:
        legacy_target = legacy_workdir = None

    if not ref_vcf_tab:
        message = "--ref-vcf-tab is required and could not be auto-resolved."
        raise WGSExtractError(message)

    if not Path(ref_vcf_tab).is_file():
        message = f"--ref-vcf-tab not found: {ref_vcf_tab}"
        raise WGSExtractError(message)

    Path(outdir).mkdir(parents=True, exist_ok=True)

    start_total = time.time()

    print_warning("ButtonMicroarray", threads=threads)

    # 1. Variant Calling or VCF/dFASTA Extraction
    out_vcf = str(Path(calling_outdir, f"{base_name}_combined.vcf.gz"))
    combined_vcf = out_vcf
    if not is_variant_input:
        warn_about_alignment(input_path, ref_fasta)
    calling_input, sample = input_path, vcf_sample
    if is_vcf:
        # The indel caller reads one sample, so an indel run selects it here.
        calling_input, sample = prepare_input_vcf(
            input_path, vcf_sample, outdir, cleanup, select_sample=bool(indel_bindings)
        )
    elif is_dfasta and indel_bindings:
        dfna_indel_tmp = cleanup.enter_context(
            tempfile.TemporaryDirectory(prefix="wgse_dfasta_indels_")
        )
        calling_input = str(
            dfasta_to_temp_gvcf(
                input_path,
                ref_fasta,
                dfna_indel_tmp,
                region=params.region,
                threads=threads,
            )
        )
    calling_params = replace(params, input=Path(calling_input))

    start_vcf = time.time()
    indel_calls = None

    if is_dfasta:
        tabs = [ref_vcf_tab] + ([legacy_target] if legacy_target else [])
        extract_dfasta_target_vcf(
            input_path, ref_fasta, tabs, out_vcf, region=params.region, threads=threads
        )
        ref_vcf_tab = _prepare_vcf_target_tab_for_input(
            ref_vcf_tab, out_vcf, calling_outdir
        )
    else:
        out_vcf, ref_vcf_tab = _prepare_microarray_vcf(
            params=calling_params,
            outdir=calling_outdir,
            base_name=base_name,
            is_vcf=is_vcf,
            ref_vcf_tab=ref_vcf_tab,
            region_args=region_args,
            ploidy_args=ploidy + sex_args,
            ref_fasta=ref_fasta,
            threads=threads,
            start_vcf=start_vcf,
            out_vcf=out_vcf,
            input_chroms=input_chroms,
            # A working copy already contains only the selected sample.
            sample=sample,
            gvcf=gvcf,
        )
    record_kept(combined_vcf, outdir, "combined_vcf")
    if out_vcf != combined_vcf:
        record_kept(out_vcf, outdir, "annotated_vcf")
    if indel_bindings:
        indel_calls = call_manifest_indels(
            indel_bindings,
            _template_search_roots(ref_fasta, lib),
            params=calling_params,
            lib=lib,
            outdir=outdir,
            ploidy_args=ploidy + sex_args,
            threads=threads,
            lifter=lifter,
        )
    combined_kit_txt = _write_microarray_combined_kit(
        params=params,
        outdir=calling_outdir,
        base_name=base_name,
        is_vcf=is_variant_input,
        out_vcf=out_vcf,
        ref_fasta=ref_fasta,
        ref_vcf_tab=ref_vcf_tab,
        trim_identity_alts=gvcf or vcf_sample is not None,
    )
    legacy_combined_kit_txt = None
    if legacy_target and legacy_workdir:
        legacy_target = _prepare_vcf_target_tab_for_input(
            legacy_target, out_vcf, legacy_workdir
        )
        legacy_combined_kit_txt = _write_microarray_combined_kit(
            params=params,
            outdir=legacy_workdir,
            base_name=base_name,
            is_vcf=True,
            out_vcf=out_vcf,
            ref_fasta=ref_fasta,
            ref_vcf_tab=legacy_target,
            restrict_reference_fill=True,
            trim_identity_alts=gvcf or vcf_sample is not None,
        )
    tallies = _convert_microarray_outputs(
        params=params,
        outdir=outdir,
        base_name=base_name,
        lib=lib,
        combined_kit_txt=combined_kit_txt,
        ref_fasta=ref_fasta,
        start_total=start_total,
        aadr_vcf=out_vcf if is_variant_input and aadr_panels else None,
        aadr_workdir=calling_outdir if aadr_panels else None,
        aadr_liftover=lifter,
        indel_calls=indel_calls,
        legacy_combined_kit_txt=legacy_combined_kit_txt,
        # The combined kit was just written; skip the up-to-date kits.
        formats=[unit_formats[key] for key in stale if key in unit_formats],
        resolve_template_roots=_template_search_roots,
    )
    if table_format:
        _export_genotypes(
            combined_kit_txt,
            table_path(Path(outdir, f"{base_name}_genotypes"), table_format),
            table_format,
            provenance(
                [input_path],
                reference_build=lib.build,
                sorted_by="the combined target list's order",
            ),
        )
    if combined_unit:
        combined_unit.recorded = None  # rewritten by this run, not reused
    _finish_run(
        params,
        units,
        inputs,
        outdir,
        base_name,
        combined_kit_txt,
        vcf_sample,
        tallies,
    )


def _aadr_targets(
    aadr_panels: list[str],
    outdir: str,
    ref_vcf_tab: str | None,
    lifter: LiftOver | None,
    *,
    is_vcf: bool,
    legacy_requested: bool,
    explicit_target: bool,
    lib: ReferenceLibrary,
) -> tuple[str, str, str | None, str | None]:
    legacy_target = None
    legacy_workdir = None
    Path(outdir).mkdir(parents=True, exist_ok=True)
    calling_outdir = tempfile.mkdtemp(prefix="AADR_", dir=outdir)
    try:
        legacy_panels = [panel for panel in aadr_panels if panel != "2m"]
        if "2m" in aadr_panels and is_vcf and (legacy_panels or legacy_requested):
            legacy_workdir = str(Path(calling_outdir, "legacy"))
            Path(legacy_workdir).mkdir()
            legacy_target = (
                build_aadr_target(
                    legacy_panels,
                    legacy_workdir,
                    lifter,
                    ref_vcf_tab if explicit_target or legacy_requested else None,
                )
                if legacy_panels
                else ref_vcf_tab
            )
        ref_vcf_tab = build_aadr_target(
            aadr_panels,
            calling_outdir,
            lifter,
            ref_vcf_tab if explicit_target or legacy_requested else None,
            reflib_dir=lib.resource_root("aadr/" + AADR_2M_FILENAME),
        )
    except (OSError, ValueError) as e:
        raise WGSExtractError(f"Could not prepare AADR targets: {e}") from e

    return calling_outdir, ref_vcf_tab, legacy_target, legacy_workdir


def _output_units(
    params: MicroarrayParams,
    outdir: str,
    base_name: str,
    indel_bindings: dict[str, str],
    aadr: bool,
    table_format: str | None,
) -> tuple[dict[str, reuse.Unit], dict[str, str]]:
    """The run's reusable outputs, by unit key, and the --formats item that
    generates each vendor or AADR unit. The combined unit exists when the run
    keeps something of its own: the combined kit (not kept beside AADR files,
    which are called in a scratch directory) or the genotype table."""
    from wgsextract_cli.core.microarray.templates import get_template_format

    units: dict[str, reuse.Unit] = {}
    formats: dict[str, str] = {}
    if not aadr or table_format:
        units[reuse.COMBINED] = reuse.Unit(
            reuse.COMBINED,
            Path(outdir, f"{base_name}_CombinedKit.txt{reuse.SIDECAR_SUFFIX}"),
            {"table_format": table_format},
        )
    for item in params.formats.split(","):
        if panel := aadr_panel(item):
            key = f"aadr_{panel}"
            sidecar = Path(outdir, f"{base_name}_AADR_{panel}{reuse.SIDECAR_SUFFIX}")
            extra: dict[str, object] = {
                "aadr_sample_id": params.aadr_sample_id,
                "aadr_sex": params.aadr_sex,
            }
        elif real := resolve_format_key(item):
            info = get_template_format(real)
            suffix = info["suffix"] if info else ".txt"
            key = real
            sidecar = Path(outdir, f"{base_name}_{real}{suffix}{reuse.SIDECAR_SUFFIX}")
            extra = {"indel_manifest": reuse.file_identity(indel_bindings.get(real))}
        else:
            continue
        if key not in units:
            units[key] = reuse.Unit(key, sidecar, dict(extra))
            formats[key] = item
    return units, formats


def _unit_of(record: FileRecord) -> str:
    if record.role == "vendor_kit":
        return str(record.metrics.get("format"))
    if record.role == "aadr":
        return f"aadr_{record.metrics.get('panel')}"
    return reuse.COMBINED


def _finish_run(
    params: MicroarrayParams,
    units: dict[str, reuse.Unit],
    inputs: dict[str, object],
    outdir: str,
    base_name: str,
    combined_kit: str | None,
    sample: str | None,
    tallies: dict[str, GenotypeTally] | None = None,
) -> None:
    """Register the reused units' files, check the genotypes, record the run
    and save each unit's inputs sidecar."""
    tallies = dict(tallies or {})
    autosomal = None
    for unit in units.values():
        if unit.fresh:
            reuse.replay(unit)
            if (tally := unit.tally()) is not None:
                tallies.setdefault(unit.key, tally)
            autosomal = autosomal or unit.autosomal()
    replay_liftover()
    if combined_kit and Path(combined_kit).is_file():
        autosomal = warn_about_genotypes(
            combined_kit, tallies, check_no_calls=not params.region
        )
    record_microarray_run(
        outdir,
        base_name,
        combined_kit or "",
        autosomal or GenotypeTally(),
        sample=sample,
    )
    outputs = current_result().outputs
    for key, unit in units.items():
        reuse.save(
            unit,
            inputs,
            [record for record in outputs if _unit_of(record) == key],
            tally=tallies.get(key),
            autosomal=autosomal,
        )


GENOTYPE_TABLE = (
    Column("rsid", "TEXT", "Target ID: an rsID or a vendor probe ID."),
    Column("chrom", "TEXT", "Chromosome, as in the input."),
    Column(
        "pos",
        "INTEGER",
        "1-based position in the input's build (GRCh37 for CHM13 inputs).",
    ),
    Column("genotype", "TEXT", "Called alleles, e.g. AG; -- is a no-call."),
)


def _export_genotypes(
    combined_kit_txt: str, path: str, table_format: str, metadata: dict[str, str]
) -> None:
    """Save the combined kit's genotypes (every target, before liftover and
    vendor formatting) as a typed table."""

    def rows() -> Iterator[tuple[str, str, int, str]]:
        with open(combined_kit_txt, encoding="utf-8") as kit:
            for line in kit:
                if line.startswith("#") or not line.strip():
                    continue
                rsid, chrom, pos, genotype = line.rstrip("\n").split("\t")[:4]
                yield rsid, chrom, int(pos), genotype

    count = write_table(path, GENOTYPE_TABLE, rows(), table_format, metadata=metadata)
    current_result().add_output(path, "genotype_table", metrics={"rows": count})
    logging.info(f"Genotype table saved to {path}")


def _vcf_input_layout(
    params: MicroarrayParams,
) -> tuple[str | None, bool, MicroarrayParams]:
    """The sample to select from the input VCF (None when it has just one),
    whether it is a gVCF, and the params to call it with. A gVCF's reference
    blocks say which sites were called, so unless --assume-hom-ref (or
    microarray_assume_hom_ref in config.toml) is given, targets outside them
    become no-calls."""
    from wgsextract_cli.core.vcf_input import is_gvcf
    from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

    input_path = str(params.input)
    samples = list_samples(input_path)
    index = vcf_sample_index(samples, params.sample, path=input_path)
    current_result().add_metrics(
        vcf_sample=samples[index], vcf_multisample=len(samples) > 1
    )
    gvcf = is_gvcf(input_path)
    if (
        gvcf
        and params.assume_hom_ref is None
        and "microarray_assume_hom_ref" not in settings
    ):
        logging.info(
            "gVCF input: targets in reference blocks are read from the blocks, "
            "and targets no record covers are no-calls."
        )
        params = replace(params, assume_hom_ref=False)
    return (samples[index] if len(samples) > 1 else None), gvcf, params


run = cli_handler(MicroarrayParams, run_microarray)
