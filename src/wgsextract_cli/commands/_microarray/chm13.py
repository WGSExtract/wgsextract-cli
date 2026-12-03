"""CHM13-only calling; the existing GRCh37/38 route remains independent."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.chromosomes import aadr_chrom, chromosome_name
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genotype_qc import warn_about_genotypes
from wgsextract_cli.core.library_cache import microarray_cache_root
from wgsextract_cli.core.microarray import chm13_cache as microarray_chm13_cache
from wgsextract_cli.core.microarray.aadr import (
    aadr_markers,
    aadr_panel,
    write_aadr_outputs,
)
from wgsextract_cli.core.microarray.chm13 import (
    CHM13Catalogue,
    load_chm13_catalogue,
    validate_chm13_alignment_header,
    validate_chm13_reference,
    write_chm13_ploidy,
)
from wgsextract_cli.core.microarray.chm13_calls import (
    canonical_chromosome,
    parse_native_calls,
    project_native_calls,
)
from wgsextract_cli.core.microarray.chm13_markers import (
    manifest_exclusions,
    vendor_no_calls,
)
from wgsextract_cli.core.microarray.formats import (
    COMBINED_V3_FORMAT,
    resolve_format_key,
)
from wgsextract_cli.core.microarray.identity import identity_policy
from wgsextract_cli.core.microarray.quality import quality_policy
from wgsextract_cli.core.microarray.quirks import quirks_mode
from wgsextract_cli.core.microarray.site_map import SiteProjection
from wgsextract_cli.core.microarray.targets import (
    _CHAINS_TO_GRCH37,
    CHM13_V2_FORMATS,
    chain_to_grch37,
    collect_template_markers,
    lifted_chain,
)
from wgsextract_cli.core.microarray.templates import (
    GenotypeTally,
    convert_to_vendor_format,
    get_template_format,
)
from wgsextract_cli.core.ref_library.assets import input_stem, resolve_reference_library
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_ploidy import sex_samples_args
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import chromosome_aliases, is_vcf_path

from .combined import (
    _command_lines,
    _read_evidence,
    _reference_alleles,
    record_aadr,
    record_kit,
    record_microarray_run,
)
from .vcf import _expand_gvcf_targets, _prepare_microarray_vcf

if TYPE_CHECKING:
    from wgsextract_cli.api._specs.microarray import MicroarrayParams


def _regions(region: str | None) -> list[tuple[str, int, int]]:
    from wgsextract_cli.core.region_selection import (
        comma_region_items,
        region_coordinates,
    )

    if region is None:
        return []
    items = comma_region_items(region)
    if not items:
        raise UsageError("--region must contain at least one interval.")
    result = []
    try:
        for item in items:
            chrom, start, end = region_coordinates(item)
            end = end if end is not None else 0xFFFFFFFF
            if not start <= end <= 0xFFFFFFFF:
                raise ValueError("invalid interval")
            result.append((canonical_chromosome(chrom), start, end))
    except ValueError as error:
        raise WGSExtractError(f"Invalid CHM13 region: {region}") from error
    return result


def _selected(site: SiteProjection, regions: list[tuple[str, int, int]]) -> bool:
    if site.source_chrom == "chrM" and site.status == "mt_gap":
        return not regions or any(
            chrom == "chrM" and start == 1 and end >= 16569
            for chrom, start, end in regions
        )
    return not regions or any(
        site.target_chrom == chrom
        and site.target_pos is not None
        and start <= site.target_pos <= end
        for chrom, start, end in regions
    )


def _marker_ids(
    catalogue: CHM13Catalogue, roots: list[str]
) -> dict[tuple[str, int], str]:
    chains = microarray_chm13_cache.installed_chains(roots)
    if missing := sorted(set(_CHAINS_TO_GRCH37) - set(chains)):
        raise WGSExtractError(
            "CHM13 microarray needs the installed "
            + " and ".join(_CHAINS_TO_GRCH37[build].name for build in missing)
            + " and the complete template set used by its pinned site map. "
            "Install the missing chain(s) or rerun 'wgsextract microarray' "
            "with --download."
        )
    markers = {
        (chrom, pos): marker
        for (chrom, pos), marker in collect_template_markers(
            roots,
            {build: str(chain) for build, chain in chains.items()},
            CHM13_V2_FORMATS,
        ).items()
        if chrom in catalogue.source_lengths and pos <= catalogue.source_lengths[chrom]
    }
    for marker in aadr_markers("1240k"):
        chrom = canonical_chromosome(aadr_chrom(marker.chrom))
        if chrom in catalogue.source_lengths and (
            1 <= marker.position <= catalogue.source_lengths[chrom]
        ):
            markers.setdefault((chrom, marker.position), marker.snp_id)
    count = 0
    for site in catalogue.mapping.source_sites():
        count += 1
        if (site.source_chrom, site.source_pos) not in markers:
            raise WGSExtractError(
                "Installed templates do not cover the pinned CHM13 map."
            )
    if len(markers) != count:
        raise WGSExtractError(
            "Installed templates differ from the pinned CHM13 map union."
        )
    return markers


def _target(
    catalogue: CHM13Catalogue,
    marker_ids: dict[tuple[str, int], str],
    names: dict[str, str],
    regions: list[tuple[str, int, int]],
    directory: Path,
) -> str:
    plain = directory / "native-targets.tab"
    count = 0
    with plain.open("w", encoding="utf-8", newline="\n") as destination:
        destination.write("##wgsextract_chm13_site_map=1\n#CHROM\tPOS\tID\n")
        for site in catalogue.mapping.native_sites():
            if not _selected(site, regions):
                continue
            assert site.target_chrom is not None
            marker = marker_ids[(site.source_chrom, site.source_pos)]
            destination.write(
                f"{names[site.target_chrom]}\t{site.target_pos}\t{marker}\n"
            )
            count += 1
    if not count:
        raise WGSExtractError(
            "No supported CHM13 microarray sites in the selected region."
        )
    run_command(["bgzip", "-f", str(plain)])
    target = str(plain) + ".gz"
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", target])
    return target


def _extract_vcf(
    source: str,
    target: str,
    output: str,
    catalogue: CHM13Catalogue,
    names: dict[str, str],
    directory: Path,
) -> None:
    seen: set[str] = set()
    for line in _command_lines(["bcftools", "view", "-h", source], str(directory)):
        match = re.match(r"##contig=<ID=([^,>]+)", line)
        if not match:
            continue
        actual = match[1]
        chrom = canonical_chromosome(actual)
        if chrom not in catalogue.contigs:
            continue
        if chrom in seen:
            raise WGSExtractError("Duplicate chromosome aliases in native VCF header.")
        seen.add(chrom)
        length = re.search(r"[,<]length=([0-9]+)", line)
        md5 = re.search(r"[,<](?:md5|MD5)=([0-9a-fA-F]+)", line)
        if (
            length
            and int(length[1]) != catalogue.contigs[chrom].length
            or md5
            and md5[1].lower() != catalogue.contigs[chrom].md5
        ):
            raise WGSExtractError(f"Native VCF reference signature mismatch: {actual}")
    if not seen:
        raise WGSExtractError(
            "Native VCF header must declare its primary chromosomes in ##contig rows."
        )
    rename = directory / "vcf-chromosome-names.tsv"
    rename.write_text(
        "".join(
            f"{alias}\t{actual}\n"
            for chrom, actual in names.items()
            for alias in chromosome_aliases(chrom)
            if alias != actual
        ),
        encoding="utf-8",
        newline="\n",
    )
    run_pipeline(
        [
            ["bcftools", "annotate", "--rename-chrs", str(rename), "-Ou", source],
            [
                "bcftools",
                "view",
                "--targets-file",
                target,
                "--targets-overlap",
                "1",
                "-Oz",
                "-o",
                output,
            ],
        ],
        stdout=subprocess.DEVNULL,
        description="Native CHM13 VCF extraction",
    )


def run_chm13(
    params: MicroarrayParams,
    lib: ReferenceLibrary,
    ref_fasta: str,
    outdir: str,
    threads: str,
    *,
    indel_bindings: dict[str, str] | None = None,
    base_name: str | None = None,
    sample: str | None = None,
    gvcf: bool = False,
) -> Path:
    """Genotype a CHM13 input and project it onto GRCh37 kits; returns the
    combined kit (GRCh37 coordinates)."""
    from ..microarray import _template_search_roots

    if params.ref_vcf_tab or params.ploidy_file:
        raise WGSExtractError(
            "CHM13 uses its pinned site map and validated PAR ploidy; "
            "--ref-vcf-tab and --ploidy-file overrides are not supported."
        )
    regions = _regions(params.region)
    library = resolve_reference_library() if settings.get("reference_library") else None
    cache_root = microarray_cache_root(library)
    catalogue = load_chm13_catalogue(
        cache_dir=cache_root / "chm13" if cache_root else None
    )
    names = validate_chm13_reference(Path(ref_fasta), catalogue)
    if any(chrom not in names for chrom, _start, _end in regions):
        raise WGSExtractError("CHM13 region names an unsupported chromosome.")
    is_vcf = is_vcf_path(params.input)
    input_chroms = None
    if not is_vcf:
        input_chroms = validate_chm13_alignment_header(
            get_bam_header(str(params.input), ref_fasta), catalogue, names
        )
    roots = _template_search_roots(ref_fasta, lib)
    allow_downloads = params.download is True or (
        params.download is None and bool(settings.get("allow_reference_downloads"))
    )
    if lib.root and allow_downloads:
        installed = microarray_chm13_cache.installed_chains(roots)
        for chain_build in sorted(set(_CHAINS_TO_GRCH37) - set(installed)):
            chain_to_grch37(lib.root, chain_build, roots)
    cache = microarray_chm13_cache.cache_directory(cache_root, catalogue, roots)
    markers = microarray_chm13_cache.marker_ids(
        cache, lambda: _marker_ids(catalogue, roots)
    )
    manifest_ids, marker_rejections = manifest_exclusions(indel_bindings or {})
    rejected_ids = manifest_ids | set(catalogue.non_snv_ids)
    marker_rejections.update(
        (site, "unsupported_source_alleles") for site in catalogue.non_snv_sites
    )
    if rejected_ids:
        for key, marker in markers.items():
            if marker in rejected_ids:
                marker_rejections.setdefault(key, "unsupported_indel_marker")
        for aadr_marker in aadr_markers("1240k"):
            if aadr_marker.snp_id in rejected_ids:
                marker_rejections.setdefault(
                    (
                        canonical_chromosome(aadr_chrom(aadr_marker.chrom)),
                        aadr_marker.position,
                    ),
                    "unsupported_indel_marker",
                )
    asset_summary = {
        "sites": len(markers),
        "source_non_snv_sites": len(catalogue.non_snv_sites),
        "source_non_snv_ids": len(catalogue.non_snv_ids),
        "manifest_indel_ids": len(manifest_ids),
        "quarantined_asset_sites": sum(
            catalogue.mapping.source_lookup(*key) is not None
            for key in marker_rejections
        ),
    }
    quality, identity = quality_policy(params), identity_policy(params)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="CHM13_", dir=outdir))
    target = microarray_chm13_cache.target(
        cache,
        names,
        regions,
        partial(_target, catalogue, markers, names, regions),
        directory,
    )
    base = base_name or input_stem(str(params.input))
    out_vcf = str(directory / f"{base}_native.vcf.gz")
    indel_calls = {}
    if is_vcf:
        if gvcf:
            extracted = str(directory / f"{base}_blocks.vcf.gz")
            _extract_vcf(
                str(params.input), target, extracted, catalogue, names, directory
            )
            _expand_gvcf_targets(
                extracted,
                out_vcf,
                ref_vcf_tab=target,
                ref_fasta=ref_fasta,
                selection=[],
                outdir=str(directory),
            )
        else:
            _extract_vcf(
                str(params.input), target, out_vcf, catalogue, names, directory
            )
    else:
        ploidy = write_chm13_ploidy(catalogue, names, directory)
        region_args = (
            [
                "-r",
                ",".join(
                    f"{names[chrom]}:{start}-{min(end, catalogue.contigs[chrom].length)}"
                    for chrom, start, end in regions
                ),
            ]
            if regions
            else []
        )
        ploidy_args = ["--ploidy-file", str(ploidy)]
        with sex_samples_args(
            str(params.input),
            str(directory),
            ploidy_args,
            region=region_args[1] if region_args else None,
            reference=ref_fasta,
        ) as sex_args:
            out_vcf, target = _prepare_microarray_vcf(
                params=params,
                outdir=str(directory),
                base_name=base,
                is_vcf=False,
                ref_vcf_tab=target,
                region_args=region_args,
                ploidy_args=ploidy_args + sex_args,
                ref_fasta=ref_fasta,
                threads=threads,
                start_vcf=time.time(),
                out_vcf=out_vcf,
                input_chroms=input_chroms,
            )
            if indel_bindings:
                from wgsextract_cli.core.microarray.chm13_indels import (
                    call_chm13_indels,
                )

                indel_calls = call_chm13_indels(
                    indel_bindings,
                    roots,
                    params=params,
                    catalogue=catalogue,
                    names=names,
                    fasta=ref_fasta,
                    directory=directory / "indels",
                    regions=regions,
                    ploidy_path=ploidy,
                    sex_args=sex_args,
                    threads=threads,
                )
    samples = list(_command_lines(["bcftools", "query", "-l", out_vcf], str(directory)))
    if len(samples) != 1:
        raise WGSExtractError("CHM13 microarray requires exactly one input sample.")
    # REF validation precedes projection; reference differences between builds
    # are diagnostics, but a record disagreeing with its actual reference is not.
    run_command(
        ["bcftools", "norm", "--check-ref", "e", "-f", ref_fasta, "-Ou", out_vcf],
        stdout=subprocess.DEVNULL,
    )
    calls, represented = parse_native_calls(
        _command_lines(
            [
                "bcftools",
                "query",
                "-u",
                "-f",
                "%CHROM\t%POS\t%END\t%REF\t%ALT\t[%GT\t%DP\t%GQ]\t%FILTER"
                + ("\t%QUAL\n" if not is_vcf else "\n"),
                out_vcf,
            ],
            str(directory),
        ),
        catalogue.mapping,
        markers,
        quality,
        identity,
        reference_qual=not is_vcf,
    )
    evidence = (
        {
            (canonical_chromosome(chrom), int(position)): reason
            for (chrom, position), reason in _read_evidence(
                params, target, str(directory), ref_fasta
            ).items()
        }
        if quality.call_reasons and not is_vcf
        else {}
    )
    reference = {}
    if is_vcf and quality.assume_hom_ref and not (quality.min_dp or quality.min_gq):
        reference = {
            (canonical_chromosome(chrom), int(pos)): base
            for (chrom, pos), base in _reference_alleles(
                ref_fasta, target, str(directory)
            ).items()
        }
    combined = directory / f"{base}_CombinedKit.txt"
    counts: Counter[str] = Counter()
    ref_counts: Counter[str] = Counter()
    with contextlib.ExitStack() as stack:
        destination = stack.enter_context(
            combined.open("w", encoding="utf-8", newline="\n")
        )
        destination.write("# RSID\tCHROM\tPOS\tRESULT\n")
        reasons = (
            stack.enter_context(
                combined.with_name(combined.stem + "_reasons.tsv").open(
                    "w", encoding="utf-8", newline="\n"
                )
            )
            if quality.call_reasons
            else None
        )
        if reasons:
            reasons.write("# RSID\tCHROM\tPOS\tRESULT\tCALL_REASON\tREF_DIAGNOSTIC\n")
        sites: Iterator[SiteProjection] = (
            site
            for site in catalogue.mapping.source_sites()
            if _selected(site, regions)
        )
        for call in project_native_calls(
            sites,
            markers,
            calls,
            quality=quality,
            identity=identity,
            is_vcf=is_vcf,
            represented=represented,
            native_bases=reference,
            marker_rejections=marker_rejections,
            rejected_ids=rejected_ids,
            read_evidence=evidence,
        ):
            chrom = chromosome_name(call.site.source_chrom, prefixed=False)
            row = f"{call.snp_id}\t{chrom}\t{call.site.source_pos}\t{call.genotype}"
            destination.write(row + "\n")
            if reasons:
                reasons.write(f"{row}\t{call.reason}\t{call.site.ref_status}\n")
            counts[call.reason] += 1
            ref_counts[call.site.ref_status] += 1
    del calls, markers, reference, evidence
    tallies: dict[str, GenotypeTally] = {}
    for fmt_key in dict.fromkeys(params.formats.split(",")):
        panel = aadr_panel(fmt_key)
        if panel:
            write_aadr_outputs(
                panel,
                str(combined),
                str(Path(outdir, f"{base}_AADR_{panel}")),
                sample_id=params.aadr_sample_id,
                sex=params.aadr_sex,
            )
            record_aadr(outdir, base, panel)
            continue
        real_format = resolve_format_key(fmt_key)
        if real_format is None:
            continue
        info = get_template_format(real_format)
        suffix = info["suffix"] if info else ".txt"
        kit = str(Path(outdir, f"{base}_{real_format}{suffix}"))
        if real_format == COMBINED_V3_FORMAT:
            from wgsextract_cli.core.microarray.combined_v3 import (
                convert_to_combined_v3,
            )

            hg18_path = microarray_chm13_cache.installed_chains(roots).get("NCBI36")
            tallies[real_format] = convert_to_combined_v3(
                str(combined),
                kit,
                roots,
                str(hg18_path) if hg18_path else None,
                identity=identity,
                rejected_ids=rejected_ids,
            )
            record_kit(kit, real_format, tallies[real_format])
            continue
        build = info.get("build") if info else None
        # Found in the library or fetched (with consent); else matched by ID.
        lift_chain = lifted_chain(lib.root, build, roots) if build else None
        tallies[real_format] = convert_to_vendor_format(
            real_format,
            str(combined),
            kit,
            roots,
            lift_chain,
            identity=identity,
            quirks=quirks_mode(params),
            indel_calls={
                **vendor_no_calls(real_format, roots, rejected_ids),
                **indel_calls.get(real_format, {}),
            },
        )
        record_kit(kit, real_format, tallies[real_format])
    report = Path(outdir, f"{base}_CHM13_report.json")
    report.write_text(
        json.dumps(
            {
                "source_build": "CHM13v2.0-originalMT-maskedY",
                "output_coordinates": "GRCh37-rCRS",
                "call_reasons": dict(counts),
                "reference_diagnostics": dict(ref_counts),
                "probe_types": "Marker-only vendor IDs are not certified SNP probe types",
                "asset_summary": asset_summary,
                "combined_kit": str(combined),
                **(
                    {"indel_report": str(directory / "indels" / "summary.json")}
                    if indel_bindings and not is_vcf
                    else {}
                ),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    logging.info("CHM13 CombinedKit: %s; diagnostics: %s", combined, report)
    current_result().add_output(report, "chm13_report")
    record_microarray_run(
        outdir,
        base,
        str(combined),
        warn_about_genotypes(combined, tallies, check_no_calls=not regions),
        sample=sample,
    )
    # Kept in its CHM13_* working directory, which record_kept doesn't accept.
    current_result().add_output(combined, "combined_kit")
    return combined
