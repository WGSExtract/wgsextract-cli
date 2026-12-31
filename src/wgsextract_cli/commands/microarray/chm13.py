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
from dataclasses import replace
from pathlib import Path

from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
from wgsextract_cli.commands.microarray.combined import (
    _command_lines,
    _read_evidence,
    _reference_alleles,
    record_aadr,
    record_kit,
    record_microarray_run,
    zip_aadr,
    zip_kit,
)
from wgsextract_cli.commands.microarray.vcf import (
    _expand_gvcf_targets,
    _no_call_low_confidence_imputed,
    _prepare_microarray_vcf,
)
from wgsextract_cli.core.aadr_resources import (
    AADR_HO_1240K_FILENAME,
    aadr_ho_1240k_path,
    require_aadr_ho_1240k,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.chromosomes import (
    T2T_ACCESSIONS,
    aadr_chrom,
    accession_chromosome,
    chromosome_name,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genotype_qc import warn_about_genotypes
from wgsextract_cli.core.library_cache import microarray_cache_root
from wgsextract_cli.core.microarray.aadr import (
    aadr_markers,
    aadr_panel,
    write_aadr_outputs,
)
from wgsextract_cli.core.microarray.all_sites import all_sites_target
from wgsextract_cli.core.microarray.chm13 import (
    CHM13Catalogue,
    CHM13Names,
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
from wgsextract_cli.core.microarray.targets import lifted_chain
from wgsextract_cli.core.microarray.templates import (
    GenotypeTally,
    convert_to_vendor_format,
    get_template_format,
)
from wgsextract_cli.core.online_only import reference_read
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


def _aadr_root(lib: ReferenceLibrary) -> str | None:
    resolver = getattr(lib, "resource_root", None)
    if callable(resolver):
        resolved = resolver("aadr/" + AADR_HO_1240K_FILENAME)
        return str(resolved) if resolved is not None else None
    root = getattr(lib, "root", None)
    return str(root) if root is not None else None


def _marker_ids(
    catalogue: CHM13Catalogue, lib: ReferenceLibrary, *, include_aadr: bool = True
) -> dict[tuple[str, int], str]:
    """Marker IDs for the site map's GRCh37 source sites, from the reference
    bootstrap's GRCh37 all-sites target and, when an AADR panel is requested,
    the AADR 1240K panel (#2609). A map site neither names is left out of the
    run."""
    import gzip

    all_sites = all_sites_target(lib.root, "GRCh37", None)
    markers: dict[tuple[str, int], str] = {}
    with (
        reference_read(all_sites),
        gzip.open(all_sites, "rt", encoding="utf-8") as source,
    ):
        for line in source:
            if line.startswith("#"):
                continue
            chrom, pos, rsid = line.rstrip("\n").split("\t", 2)
            markers[(canonical_chromosome(chrom), int(pos))] = rsid
    aadr_root = _aadr_root(lib)
    if include_aadr and aadr_ho_1240k_path(aadr_root).is_file():
        for aadr_marker in aadr_markers("1240k", aadr_root):
            markers.setdefault(
                (
                    canonical_chromosome(aadr_chrom(aadr_marker.chrom)),
                    aadr_marker.position,
                ),
                aadr_marker.snp_id,
            )
    sites = {
        (site.source_chrom, site.source_pos)
        for site in catalogue.mapping.source_sites()
    }
    kept = {key: marker for key, marker in markers.items() if key in sites}
    if unnamed := len(sites) - len(kept):
        logging.debug(f"CHM13 site map: {unnamed} site(s) without a marker ID skipped")
    return kept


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
            marker = marker_ids.get((site.source_chrom, site.source_pos))
            if marker is None:
                continue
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
    renames = {
        alias: actual
        for chrom, actual in names.items()
        for alias in chromosome_aliases(chrom)
    }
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
        # The input's own spelling, which may be an accession.
        renames[actual] = names[chrom]
        length = re.search(r"[,<]length=([0-9]+)", line)
        md5 = re.search(r"[,<](?:md5|MD5)=([0-9a-fA-F]+)", line)
        expected = catalogue.contigs[chrom].md5
        if chrom == "chrY":
            # The chrY the FASTA has, masked or unmasked PARs (#2609).
            expected = getattr(names, "chrY_md5", "") or expected
        if (
            length
            and int(length[1]) != catalogue.contigs[chrom].length
            or md5
            and md5[1].lower() != expected
            or accession_chromosome(actual)
            and actual.upper() not in T2T_ACCESSIONS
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
            for alias, actual in renames.items()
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


def _unmasked_chrx_par_sites(
    catalogue: CHM13Catalogue, names: CHM13Names | dict[str, str]
) -> list[tuple[str, int]]:
    """Map sites in chrX's PARs, when chrY is the official release's (#2609).

    Its chrY PARs are HG002's own Y sequence, not a copy of chrX's, so each
    PAR read aligns to whichever copy its haplotype matches. In a male the two
    alleles of a heterozygous PAR site split between chrX and chrY, and chrX
    alone calls it homozygous, so these sites are no-calls. chrY PAR sites are
    never called (ploidy 0)."""
    if catalogue.chrY_masking(getattr(names, "chrY_md5", "")) != "unmasked":
        return []
    return [
        (site.source_chrom, site.source_pos)
        for interval in catalogue.par
        if interval.chrom == "chrX"
        for site in catalogue.mapping.native_range(
            "chrX", interval.start0 + 1, interval.end0
        )
    ]


def run_chm13(
    params: MicroarrayMakeParams,
    lib: ReferenceLibrary,
    ref_fasta: str,
    outdir: str,
    threads: str,
    *,
    indel_bindings: dict[str, str] | None = None,
    base_name: str | None = None,
    sample: str | None = None,
    gvcf: bool = False,
    provenance_line: str | None = None,
) -> Path:
    """Genotype a CHM13 input and project it onto GRCh37 kits; returns the
    combined kit (GRCh37 coordinates)."""
    from wgsextract_cli.commands.microarray.make import _template_search_roots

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
    aadr_root = _aadr_root(lib)
    needs_aadr = any(aadr_panel(fmt_key) for fmt_key in params.formats.split(","))
    if needs_aadr:
        require_aadr_ho_1240k(aadr_root)
    roots = _template_search_roots(ref_fasta, lib)
    markers = _marker_ids(catalogue, lib, include_aadr=needs_aadr)
    manifest_ids, marker_rejections = manifest_exclusions(indel_bindings or {})
    rejected_ids = manifest_ids | set(catalogue.non_snv_ids)
    marker_rejections.update(
        (site, "unsupported_source_alleles") for site in catalogue.non_snv_sites
    )
    for key in _unmasked_chrx_par_sites(catalogue, names):
        marker_rejections.setdefault(key, "unmasked_chrY_PAR")
    if rejected_ids:
        for key, marker in markers.items():
            if marker in rejected_ids:
                marker_rejections.setdefault(key, "unsupported_indel_marker")
        if needs_aadr and aadr_ho_1240k_path(aadr_root).is_file():
            for aadr_marker in aadr_markers("1240k", aadr_root):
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
    target = _target(catalogue, markers, names, regions, directory)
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
        masked = _no_call_low_confidence_imputed(
            out_vcf, str(directory), base, threads=threads
        )
        if masked != out_vcf:
            quality = replace(quality, assume_hom_ref=False)
            out_vcf = masked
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
        if provenance_line:
            destination.write(provenance_line.rstrip("\r\n") + "\n")
        destination.write("# RSID\tCHROM\tPOS\tRESULT\n")
        from wgsextract_cli.core.output_location import reports_dir_for

        reasons_dir = reports_dir_for(combined.parent)
        if quality.call_reasons:
            reasons_dir.mkdir(parents=True, exist_ok=True)
        reasons = (
            stack.enter_context(
                (reasons_dir / (combined.stem + "_reasons.tsv")).open(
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
            aadr_prefix = str(Path(outdir, f"{base}_AADR_{panel}"))
            write_aadr_outputs(
                panel,
                str(combined),
                aadr_prefix,
                sample_id=params.aadr_sample_id,
                sex=params.aadr_sex,
                reflib_dir=aadr_root,
                provenance_line=provenance_line,
            )
            zip_aadr(aadr_prefix)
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

            hg18_path = lifted_chain(lib.root, "NCBI36", roots)
            tallies[real_format] = convert_to_combined_v3(
                str(combined),
                kit,
                roots,
                str(hg18_path) if hg18_path else None,
                identity=identity,
                rejected_ids=rejected_ids,
            )
            record_kit(zip_kit(kit), real_format, tallies[real_format])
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
            provenance_line=provenance_line,
            indel_calls={
                **vendor_no_calls(real_format, roots, rejected_ids),
                **indel_calls.get(real_format, {}),
            },
        )
        record_kit(zip_kit(kit), real_format, tallies[real_format])
    from wgsextract_cli.core.result_files import manifest_dir_for

    report_parent = (
        manifest_dir_for(outdir)
        if Path(outdir).name.lower() in {"wgsev6", "wgse"}
        else Path(outdir)
    )
    report_parent.mkdir(parents=True, exist_ok=True)
    report = report_parent / f"{base}_CHM13_report.json"
    report.write_text(
        json.dumps(
            {
                "source_build": "CHM13v2.0-originalMT-"
                + (
                    "unmaskedY"
                    if catalogue.chrY_masking(getattr(names, "chrY_md5", ""))
                    == "unmasked"
                    else "maskedY"
                ),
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
