import contextlib
import logging
import re
import subprocess
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from pyliftover import LiftOver

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
from wgsextract_cli.commands.microarray import reuse
from wgsextract_cli.commands.microarray.combined import (
    _write_microarray_combined_kit,
    record_kept,
    record_microarray_run,
    replay_liftover,
)
from wgsextract_cli.commands.microarray.outputs import (
    PACKAGED_ASSETS as PACKAGED_ASSETS,
)
from wgsextract_cli.commands.microarray.outputs import (
    _convert_microarray_outputs,
    _liftover_chain_for,
)
from wgsextract_cli.commands.microarray.outputs import (
    _export_genotypes as _export_genotypes,
)
from wgsextract_cli.commands.microarray.outputs import (
    _template_search_roots as _template_search_roots,
)
from wgsextract_cli.commands.microarray.outputs import (
    target_root as _microarray_target_root,
)
from wgsextract_cli.commands.microarray.vcf import (
    _alignment_chromosomes,
    _prepare_microarray_vcf,
    _prepare_vcf_target_tab_for_input,
)
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.aadr_resources import (
    require_aadr_2m,
    require_aadr_ho_1240k,
    resolve_aadr_resource_root,
)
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
from wgsextract_cli.core.liftover_chains import GRCH37_TO_GRCH38_CHAIN
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.microarray.aadr import (
    aadr_chain,
    aadr_panel,
    build_aadr_target,
    validate_aadr_sample_id,
)
from wgsextract_cli.core.microarray.all_sites import all_sites_target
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
    lifted_chain,
    output_chain_key,
)
from wgsextract_cli.core.microarray.templates import (
    GenotypeTally,
    format_provenance_line,
    get_template_format,
)
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.raw.cfasta_targets import (
    cfasta_contig_lengths,
    cfasta_temp_gvcf_in_scratch,
    extract_cfasta_target_vcf,
    prepare_cfasta_microarray_params,
    resolve_cfasta_library_args,
)
from wgsextract_cli.core.raw.reader import is_cfasta_file
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.processing import require_bootstrap_major
from wgsextract_cli.core.ref_library.resolver import LibraryRoots
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.region_selection import bcftools_region_args
from wgsextract_cli.core.results import FileRecord, current_result
from wgsextract_cli.core.sample_ploidy import ploidy_args, sex_samples_args
from wgsextract_cli.core.table_writer import check_format, provenance, table_path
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

_HG19_TO_HG38 = GRCH37_TO_GRCH38_CHAIN.name


def _target_root(lib: ReferenceLibrary) -> str | None:
    """Where the genome-wide target is built: beside a FASTA kept outside the
    library when chip templates are found from there (the target is built from
    those), else in the library."""
    return _microarray_target_root(LibraryRoots(lib.root, lib.fasta, lib.beside_fasta))


def _input_target(input_path: str) -> str | None:
    """``<input>.targets.tab.gz`` (or ``.target``/``.snps``) beside the input."""
    directory = Path(input_path).parent
    stem = input_stem(input_path)
    for suffix in (".targets.tab.gz", ".target.tab.gz", ".snps.tab.gz"):
        path = directory / f"{stem}{suffix}"
        if read_scope.may_follow(path) and path.is_file():
            return str(path)
    return None


def _aadr_panels(formats: str) -> list[str]:
    return [panel for key in formats.split(",") if (panel := aadr_panel(key))]


def _legacy_calls_in_scratch(aadr_panels: list[str]) -> bool:
    return bool(aadr_panels)


def _supports_aadr_2m(build: str) -> bool:
    return is_hg37_build(build) or is_hg38_build(build)


def retains_combined_kit(build: str | None, formats: str) -> bool | None:
    """Whether a successful run registers its CombinedKit as a saved output."""
    if not build:
        return None
    panels = _aadr_panels(formats)
    if "2m" in panels and not _supports_aadr_2m(build):
        return None
    # run_chm13 registers its kit explicitly; legacy calling with AADR works
    # in scratch, whose kit record_kept excludes even with a genotype table.
    return is_t2t_build(build) or not _legacy_calls_in_scratch(panels)


def run_microarray(params: MicroarrayMakeParams) -> None:
    """``microarray make``."""
    with contextlib.ExitStack() as cleanup:
        _run(params, cleanup)


def _run(params: MicroarrayMakeParams, cleanup: contextlib.ExitStack) -> None:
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
    is_cfasta = not is_vcf and is_cfasta_file(input_path)
    is_variant_input = is_vcf or is_cfasta
    original_input_name = Path(input_path).name
    if is_cfasta:
        params = prepare_cfasta_microarray_params(params)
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

    ref_hint, md5_sig = (
        resolve_cfasta_library_args(params.ref, input_path)
        if is_cfasta
        else (
            str(params.ref) if params.ref else None,
            calculate_bam_md5(input_path, None),
        )
    )
    lib = ReferenceLibrary(
        ref_hint, md5_sig, input_path=None if is_cfasta else input_path
    )

    ref_fasta = lib.fasta
    original_input_path = input_path
    if (
        not is_cfasta
        and not getattr(params, "force", False)
        and not params.region
        and not params.ref_vcf_tab
        and not params.ploidy_file
        and params.min_dp is None
        and params.min_gq is None
        and ref_fasta
    ):
        from dataclasses import replace as _replace

        from wgsextract_cli.commands.ancestry._cfasta import find_existing_cfasta
        from wgsextract_cli.core.results import manifest_path_for

        probe_sample: str | None = None
        can_probe_cfasta = True
        if is_vcf:
            from wgsextract_cli.core.vcf_samples import list_samples

            samples = list_samples(input_path)
            if len(samples) > 1 and not params.sample:
                can_probe_cfasta = False
            else:
                probe_sample = params.sample or (samples[0] if samples else None)

        reused_cfasta = (
            find_existing_cfasta(
                input_path,
                Path(outdir),
                ref=ref_fasta,
                sample=probe_sample,
                require_provenance=True,
            )
            if can_probe_cfasta
            else None
        )
        if reused_cfasta is not None:
            # Only reuse a cFASTA whose manifest confirms at least the default
            # microarray DP>=10 / GQ>=20 quality thresholds so reuse never
            # weakens VCF/BAM quality filtering.
            req_dp = int(settings.get("microarray_min_dp", 10) or 10)
            req_gq = int(settings.get("microarray_min_gq", 20) or 20)
            manifest_file = manifest_path_for(reused_cfasta)
            thresholds_ok = False
            if manifest_file.is_file():
                try:
                    import json as _json

                    meta = _json.loads(manifest_file.read_text(encoding="utf-8"))
                    m_params = (meta.get("provenance") or {}).get("params") or {}
                    c_dp = int(m_params.get("min_dp") or 0)
                    c_gq = int(m_params.get("min_gq") or 0)
                    thresholds_ok = c_dp == req_dp and c_gq == req_gq
                except (OSError, ValueError, TypeError):
                    thresholds_ok = False
            if not thresholds_ok:
                reused_cfasta = None
        if reused_cfasta is not None:
            logging.info(
                f"Reusing validated consensus FASTA {reused_cfasta.name} instead of "
                f"re-calling from {Path(input_path).name}."
            )
            current_result().add_input(Path(input_path), "source_input")
            input_path = str(reused_cfasta)
            is_cfasta = True
            is_vcf = False
            is_variant_input = True
            params = prepare_cfasta_microarray_params(
                _replace(params, input=reused_cfasta, sample=None)
            )
        elif not is_vcf:
            from wgsextract_cli.api._specs.consensus import ConsensusCfastaParams
            from wgsextract_cli.commands.consensus.cfasta import _cached_gvcf_valid
            from wgsextract_cli.commands.vcf._naming import vcf_output_name

            probe_params = ConsensusCfastaParams(
                input=Path(input_path),
                ref=Path(ref_fasta),
                outdir=Path(outdir),
            )
            reused_gvcf: Path | None = None
            for types in (("snp", "indel", "cnv"), ("snp", "indel")):
                expected = vcf_output_name(Path(input_path), types, gvcf=True)
                for folder in dict.fromkeys((Path(outdir), Path(input_path).parent)):
                    candidate = folder / expected
                    if _cached_gvcf_valid(candidate, probe_params, ref_fasta, outdir):
                        reused_gvcf = candidate
                        break
                if reused_gvcf is not None:
                    break
            if reused_gvcf is not None:
                logging.info(
                    f"Reusing validated gVCF {reused_gvcf.name} instead of "
                    f"re-calling from {Path(input_path).name}."
                )
                current_result().add_input(Path(input_path), "source_input")
                input_path = str(reused_gvcf)
                is_vcf = True
                is_variant_input = True
                params = _replace(params, input=reused_gvcf)

    ref_vcf_tab = str(params.ref_vcf_tab) if params.ref_vcf_tab else lib.ref_vcf_tab
    if params.ref_vcf_tab and not Path(params.ref_vcf_tab).is_file():
        raise WGSExtractError(f"--ref-vcf-tab not found: {params.ref_vcf_tab}")
    ploidy_file = str(params.ploidy_file) if params.ploidy_file else lib.ploidy_file
    requested = params.formats.split(",")
    aadr_panels = _aadr_panels(params.formats)
    legacy_requested = any(aadr_panel(key) is None for key in requested)
    lifter = None
    aadr_chain_file = None
    if aadr_panels:
        validate_aadr_sample_id(params.aadr_sample_id)
        if "2m" in aadr_panels:
            if not _supports_aadr_2m(lib.build or ""):
                raise WGSExtractError(
                    "AADR 2M requires GRCh37 or GRCh38; its CHM13/T2T "
                    "projection is not supported."
                )
            require_aadr_2m(resolve_aadr_resource_root(lib, "2m"))
        if any(panel != "2m" for panel in aadr_panels):
            require_aadr_ho_1240k(resolve_aadr_resource_root(lib, "1240k"))
        # AADR targets, reuse inputs, exports and manifest probes share this chain.
        aadr_chain_file = aadr_chain(
            lib.build, outdir, lib.resource_root(_HG19_TO_HG38)
        )
        lifter = LiftOver(aadr_chain_file) if aadr_chain_file else None

    logging.debug(f"Resolved Reference FASTA: {ref_fasta}")
    logging.debug(f"Resolved Target SNP Tab: {ref_vcf_tab}")
    logging.debug(f"Resolved Ploidy File: {ploidy_file}")
    if lib.liftover_chain:
        logging.debug(f"Resolved Liftover Chain: {lib.liftover_chain}")

    if not ref_fasta or not Path(ref_fasta).is_file():
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(
            "microarray generation",
            input_path=input_path,
            ref=params.ref,
        )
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

    vcf_sample, gvcf = None, is_cfasta
    if is_vcf:
        vcf_sample, gvcf, params = _vcf_input_layout(params)
    base_name = input_stem(original_input_path)
    if vcf_sample:
        base_name += "_" + re.sub(r"[^A-Za-z0-9._-]", "_", vcf_sample)

    mean_depth: float | None = None

    def check_depth() -> None:
        nonlocal mean_depth
        if not is_variant_input:
            depths = warn_low_depth(
                input_path,
                region_targets(params.region),
                outdir=outdir,
                ref=ref_fasta,
                min_depth=params.qc_min_depth,
                region=params.region,
            )
            if depths:
                mean_depth = depths.get("autosomal") or next(
                    iter(depths.values()), None
                )
        elif is_cfasta and mean_depth is None:
            from wgsextract_cli.core.raw.reader import ConsensusFastaReader

            try:
                with ConsensusFastaReader(input_path) as reader:
                    mods = reader.metadata
                    for key in ("mean_dp", "depth", "dp"):
                        raw_val = mods.get(key)
                        if raw_val:
                            mean_depth = float(raw_val.rstrip("xX"))
                            break
            except (OSError, ValueError):
                pass

    def build_provenance_line() -> str:
        return format_provenance_line(original_input_name, read_depth=mean_depth)

    if legacy_requested and not params.ref_vcf_tab:
        # Templates, chains and all-sites targets all come from bootstrap v1.
        require_bootstrap_major(lib.root, "Microarray generation")

    if lib.build and is_t2t_build(lib.build):
        from wgsextract_cli.commands.microarray.chm13 import run_chm13

        check_depth()
        try:
            chm13_params = params
            if is_cfasta:
                temp_gvcf = cfasta_temp_gvcf_in_scratch(
                    cleanup,
                    input_path,
                    ref_fasta,
                    outdir,
                    region=params.region,
                    threads=threads,
                    prefix="wgse_cfasta_chm13_",
                )
                chm13_params = replace(params, input=temp_gvcf)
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
                provenance_line=build_provenance_line(),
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
    # refused rather than called all-diploid (#1334). A VCF or cFASTA isn't called.
    ploidy = (
        []
        if is_variant_input
        else ploidy_args(None, ploidy_file, lib, options="--ploidy-file")
    )
    if legacy_requested:
        lib.liftover_chain = _liftover_chain_for(lib)
    if not params.ref_vcf_tab and (not aadr_panels or legacy_requested):
        # A target named for this input beside it is the user's own; otherwise
        # reference bootstrap v1's all-sites target for the input's build,
        # built before release from the chip templates on their native builds.
        # Nothing is built here, and older library targets are not read (#2609).
        ref_vcf_tab = _input_target(input_path) or all_sites_target(
            lib.root, lib.build, ref_fasta
        )

    # Reuse what an earlier run made from these same inputs (see
    # commands/microarray/reuse.py); regenerate only what changed or is missing.
    if not ref_vcf_tab and not aadr_panels:
        raise WGSExtractError(
            "--ref-vcf-tab is required and could not be auto-resolved."
        )
    if ref_vcf_tab and not Path(ref_vcf_tab).is_file():
        raise WGSExtractError(f"--ref-vcf-tab not found: {ref_vcf_tab}")
    Path(outdir).mkdir(parents=True, exist_ok=True)
    input_chroms = None
    if params.region and is_cfasta:
        region_args = bcftools_region_args(
            params.region, lengths=cfasta_contig_lengths(input_path) or None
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
    if is_cfasta:
        inputs["cfasta_target_extraction_policy"] = "indexed-site-vcf-v1"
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
                chain = lifted_chain(lib.root, "NCBI36", lib.resource_roots)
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
            provenance_line=build_provenance_line(),
            resolve_template_roots=_template_search_roots,
        )
        _finish_run(
            params, units, inputs, outdir, base_name, kept_kit, vcf_sample, tallies
        )
        return
    check_depth()

    if _legacy_calls_in_scratch(aadr_panels):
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

    # 1. Variant Calling or VCF/cFASTA Extraction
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
    elif is_cfasta and indel_bindings:
        calling_input = str(
            cfasta_temp_gvcf_in_scratch(
                cleanup,
                input_path,
                ref_fasta,
                outdir,
                region=params.region,
                threads=threads,
                prefix="wgse_cfasta_indels_",
            )
        )
    calling_params = replace(params, input=Path(calling_input))

    start_vcf = time.time()
    indel_calls = None

    if is_cfasta:
        tabs = [ref_vcf_tab] + ([legacy_target] if legacy_target else [])
        extract_cfasta_target_vcf(
            input_path, ref_fasta, tabs, out_vcf, region=params.region, threads=threads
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
        provenance_line=build_provenance_line(),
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
            provenance_line=build_provenance_line(),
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
        provenance_line=build_provenance_line(),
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
                    reflib_dir=resolve_aadr_resource_root(lib, "1240k"),
                )
                if legacy_panels
                else ref_vcf_tab
            )
        ref_vcf_tab = build_aadr_target(
            aadr_panels,
            calling_outdir,
            lifter,
            ref_vcf_tab if explicit_target or legacy_requested else None,
            reflib_dir=resolve_aadr_resource_root(
                lib, "2m" if "2m" in aadr_panels else "1240k"
            ),
        )
    except (OSError, ValueError) as e:
        raise WGSExtractError(f"Could not prepare AADR targets: {e}") from e

    return calling_outdir, ref_vcf_tab, legacy_target, legacy_workdir


def _output_units(
    params: MicroarrayMakeParams,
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

    from wgsextract_cli.core.result_files import manifest_dir_for

    sidecar_dir = (
        manifest_dir_for(outdir)
        if Path(outdir).name.lower() in {"wgsev6", "wgse"}
        else Path(outdir)
    )
    units: dict[str, reuse.Unit] = {}
    formats: dict[str, str] = {}
    if not aadr or table_format:
        units[reuse.COMBINED] = reuse.Unit(
            reuse.COMBINED,
            sidecar_dir / f"{base_name}_CombinedKit.txt{reuse.SIDECAR_SUFFIX}",
            {"table_format": table_format},
        )
    for item in params.formats.split(","):
        if panel := aadr_panel(item):
            key = f"aadr_{panel}"
            sidecar = sidecar_dir / f"{base_name}_AADR_{panel}{reuse.SIDECAR_SUFFIX}"
            extra: dict[str, object] = {
                "aadr_sample_id": params.aadr_sample_id,
                "aadr_sex": params.aadr_sex,
            }
        elif real := resolve_format_key(item):
            key = real
            sidecar = sidecar_dir / f"{base_name}_{real}.zip{reuse.SIDECAR_SUFFIX}"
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
    params: MicroarrayMakeParams,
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


def _vcf_input_layout(
    params: MicroarrayMakeParams,
) -> tuple[str | None, bool, MicroarrayMakeParams]:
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


run = cli_handler(MicroarrayMakeParams, run_microarray)
