"""Opt-in, manifest-defined indel calling, isolated from the legacy SNP stream."""

from __future__ import annotations

import bisect
import hashlib
import json
import tempfile
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.microarray.aadr import aadr_lifter, aadr_panel
from wgsextract_cli.core.microarray.formats import resolve_format_key
from wgsextract_cli.core.microarray.identity import identity_policy
from wgsextract_cli.core.microarray.indel_probes import (
    IndelProbe,
    IndelSite,
    match_indel_reference,
    read_indel_manifest,
)
from wgsextract_cli.core.microarray.options import (
    CallOptions,
    IndelOptions,
    ManifestOptions,
)
from wgsextract_cli.core.microarray.quality import MicroarrayQuality, quality_policy
from wgsextract_cli.core.microarray.templates import (
    _haploid_letter,
    _resolve_templates_for_format,
    get_template_format,
    template_rows,
    vendor_chrom,
    vendor_output_profile,
)
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline
from wgsextract_cli.core.variant_files import (
    is_vcf_path,
    match_chromosome_name,
    vcf_index_chromosomes,
)
from wgsextract_cli.core.variant_sample import indexed_vcf_copy

if TYPE_CHECKING:
    from pyliftover import LiftOver


IndelCalls = dict[str, dict[tuple[str, str, str], str]]
_HOM_REF_ALTS = frozenset({".", "<NON_REF>", "<*>"})


def prepare_indel_vcf(source: str, outdir: str) -> str:
    """Keep preparation local, including when a source is on read-only storage."""
    if vcf_index_chromosomes(source):
        return source
    return indexed_vcf_copy(source, tempfile.mkdtemp(prefix="IndelInput_", dir=outdir))


def indel_manifest_bindings(params: ManifestOptions) -> dict[str, str]:
    bindings = {}
    selected = {
        resolve_format_key(value)
        for value in params.formats.split(",")
        if aadr_panel(value) is None
    }
    for entry in params.indel_manifest:
        label, separator, path = entry.partition("=")
        name = resolve_format_key(label) if separator and path else None
        if name is None:
            raise WGSExtractError("--indel-manifest requires FORMAT=PATH.")
        if name not in selected:
            raise WGSExtractError(f"Indel format {name} must be selected in --formats.")
        if (
            not get_template_format(name)
            or vendor_output_profile(name).indel_encoding != "ID"
        ):
            raise WGSExtractError(f"No verified I/D output encoding for {name}.")
        if name in bindings:
            raise WGSExtractError(f"Duplicate indel manifest for {name}.")
        if not Path(path).is_file():
            raise WGSExtractError(f"Indel manifest not found: {path}")
        bindings[name] = path
    return bindings


def _write_summary(
    workdir: str, counts: Counter[str], hashes: dict[str, str], build: str | None
) -> None:
    Path(workdir, "summary.json").write_text(
        json.dumps(
            {
                "counts": dict(counts),
                "manifest_sha256_by_format": hashes,
                "reference_build": build,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _query_lines(command: list[str], workdir: str) -> list[str]:
    with tempfile.TemporaryFile(
        "w+", encoding="utf-8", dir=workdir, newline="\n"
    ) as stream:
        run_command(command, stdout=stream)
        stream.seek(0)
        return stream.read().splitlines()


def _calling_regions(
    sites: dict[str, IndelSite], path: Path, *, padding: int = 0
) -> None:
    merged: list[tuple[str, int, int]] = []
    for site in sorted(set(sites.values()), key=lambda s: (s.chrom, s.position)):
        start = max(1, site.position - padding)
        end = site.position + len(site.ref) - 1 + padding
        if merged and merged[-1][0] == site.chrom and start <= merged[-1][2] + 1:
            chrom, start, previous_end = merged[-1]
            merged[-1] = chrom, start, max(previous_end, end)
        else:
            merged.append((site.chrom, start, end))
    path.write_text(
        "".join(f"{c}\t{s}\t{e}\n" for c, s, e in merged),
        encoding="utf-8",
        newline="\n",
    )


def _reference_windows(
    probes: dict[str, IndelProbe],
    ref_fasta: str,
    workdir: str,
    lifter: LiftOver | None,
) -> dict[str, IndelSite]:
    if not Path(ref_fasta + ".fai").exists():
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        build_fasta_indexes(ref_fasta)
    contigs = {}
    with open(ref_fasta + ".fai", encoding="utf-8") as stream:
        for line in stream:
            parts = line.split("\t")
            contigs[parts[0]] = int(parts[1])
    regions: dict[str, list[str]] = defaultdict(list)
    for key, probe in probes.items():
        chrom, position = probe.chrom, probe.position
        if lifter and chrom != "MT":
            hits = lifter.convert_coordinate("chr" + chrom, position - 1)
            if not hits or len(hits) != 1 or "_" in hits[0][0]:
                continue
            chrom, position = hits[0][0], int(hits[0][1]) + 1
        matched = match_chromosome_name(chrom, set(contigs))
        if not matched:
            continue
        radius = len(probe.context) + 100
        start, end = max(1, position - radius), min(contigs[matched], position + radius)
        regions[f"{matched}:{start}-{end}"].append(key)
    regions_path = str(Path(workdir, "probe-windows.txt"))
    Path(regions_path).write_text(
        "".join(region + "\n" for region in regions), encoding="utf-8", newline="\n"
    )
    lines = _query_lines(["samtools", "faidx", "-r", regions_path, ref_fasta], workdir)
    sequences: dict[str, str] = {}
    current = ""
    for line in lines:
        if line.startswith(">"):
            current = line[1:]
            sequences[current] = ""
        elif current:
            sequences[current] += line
    sites = {}
    for region, keys in regions.items():
        chrom, interval = region.rsplit(":", 1)
        start = int(interval.split("-")[0])
        for key in keys:
            site = match_indel_reference(
                probes[key], chrom, start, sequences.get(region, "")
            )
            if site:
                sites[key] = site
    return sites


def _normalize_sites(
    sites: dict[str, IndelSite], ref_fasta: str, workdir: str
) -> dict[str, IndelSite]:
    raw = Path(workdir, "probe-sites.vcf")
    with raw.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write("##fileformat=VCFv4.2\n")
        for chrom in sorted({s.chrom for s in sites.values()}):
            stream.write(f"##contig=<ID={chrom}>\n")
        stream.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
        for key, site in sites.items():
            stream.write(
                f"{site.chrom}\t{site.position}\t{key}\t{site.ref}\t{site.alt}\t.\t.\t.\n"
            )
    normalized = str(Path(workdir, "normalized-probe-sites.vcf"))
    run_command(
        ["bcftools", "norm", "-f", ref_fasta, "-Ov", "-o", normalized, str(raw)]
    )
    result = {}
    with open(normalized, encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#"):
                continue
            chrom, position, key, ref, alt = line.split("\t")[:5]
            result[key] = replace(
                sites[key],
                chrom=chrom,
                position=int(position),
                ref=ref.upper(),
                alt=alt.upper(),
            )
    alleles: dict[tuple[str, int], set[tuple[str, str]]] = defaultdict(set)
    for site in result.values():
        alleles[site.chrom, site.position].add((site.ref, site.alt))
    return {
        key: site
        for key, site in result.items()
        if len(alleles[site.chrom, site.position]) == 1
    }


def _hom_ref_covers_site(
    site: IndelSite, pos: int, end: int, has_info_end: bool, ref_upper: str
) -> bool:
    site_end = site.position + len(site.ref) - 1
    if pos < site.position:
        return has_info_end and end >= site_end
    if pos != site.position:
        return False
    if ref_upper == site.ref or ref_upper.startswith(site.ref):
        return True
    return (
        len(ref_upper) == 1
        and site.ref.startswith(ref_upper)
        and (not has_info_end or end >= site_end)
    )


def _calls_from_vcf(
    vcf: str,
    sites: dict[str, IndelSite],
    params: CallOptions,
    workdir: str,
    marker_ids: dict[str, str] | None = None,
    *,
    quality: MicroarrayQuality | None = None,
    reference_qual: bool = False,
) -> dict[str, str]:
    samples = _query_lines(["bcftools", "query", "-l", vcf], workdir)
    if len(samples) != 1:
        raise WGSExtractError("Indel calling requires a single-sample VCF.")
    policy = quality if quality is not None else quality_policy(params)
    identity = identity_policy(params)
    by_position: dict[tuple[str, int], list[str]] = defaultdict(list)
    by_chrom: dict[str, list[tuple[int, str]]] = defaultdict(list)
    max_ref_len: dict[str, int] = defaultdict(int)
    for key, site in sites.items():
        by_position[site.chrom, site.position].append(key)
        by_chrom[site.chrom].append((site.position, key))
        max_ref_len[site.chrom] = max(max_ref_len[site.chrom], len(site.ref))
    chrom_positions: dict[str, list[int]] = {}
    chrom_keys: dict[str, list[str]] = {}
    for chrom, entries in by_chrom.items():
        entries.sort(key=lambda item: item[0])
        chrom_positions[chrom] = [item[0] for item in entries]
        chrom_keys[chrom] = [item[1] for item in entries]
    seen: set[str] = set()
    exact_calls: dict[str, str] = {}
    hom_ref_calls: dict[str, str] = {}
    hom_ref_rejected: set[str] = set()
    rejected: set[str] = set()
    query = "%CHROM\t%POS\t%INFO/END\t%ID\t%REF\t%ALT\t%FILTER[\t%GT\t%DP\t%GQ]"
    query += "\t%QUAL\n" if reference_qual else "\n"
    for line in _query_lines(["bcftools", "query", "-u", "-f", query, vcf], workdir):
        fields = line.split("\t")
        qual = fields.pop() if reference_qual else "."
        chrom, pos, info_end, source_id, ref, alt, filtered, gt, dp, gq = fields
        # bcftools omits GQ at confident hom-ref calls, even with forced
        # alleles. Only its internally generated single-sample QUAL is used.
        if reference_qual and gq == "." and gt in {"0", "0/0", "0|0"}:
            gq = qual
        pos_i = int(pos)
        ref_u = ref.upper()
        alt_list = [a.upper() for a in alt.split(",")]
        alt_set = set(alt_list)
        has_info_end = info_end.isdigit()
        end_i = int(info_end) if has_info_end else pos_i + len(ref_u) - 1
        tokens = gt.replace("|", "/").split("/")
        carries_alt = any(t.isdigit() and int(t) > 0 for t in tokens)
        is_hom_ref_alt = alt_set <= _HOM_REF_ALTS
        is_hom_ref_gt = 1 <= len(tokens) <= 2 and all(t == "0" for t in tokens)

        if (is_hom_ref_alt and has_info_end) or carries_alt:
            positions = chrom_positions.get(chrom)
            if not positions:
                continue
            left = bisect.bisect_left(positions, pos_i - max_ref_len[chrom] + 1)
            right = bisect.bisect_right(positions, end_i)
            candidate_keys = chrom_keys[chrom][left:right]
        else:
            candidate_keys = by_position.get((chrom, pos_i), [])

        alleles = [ref_u, *alt_list]
        for key in candidate_keys:
            site = sites[key]
            site_end = site.position + len(site.ref) - 1
            if pos_i > site_end or end_i < site.position:
                continue
            identity_rejected = identity.rejection(
                (marker_ids or {}).get(key, "."), site.ref, site.alt
            ) or (
                pos_i == site.position
                and any(
                    identity.rejection(rsid, ref, alt) for rsid in source_id.split(";")
                )
            )
            if pos_i == site.position and ref_u == site.ref and site.alt in alt_set:
                seen.add(key)
                codes = {site.ref: site.ref_code, site.alt: site.alt_code}
                result = "--"
                if (
                    dp != "0"
                    and not policy.rejection(dp, gq, filtered)
                    and not identity_rejected
                    and 1 <= len(tokens) <= 2
                    and all(t.isdigit() and int(t) < len(alleles) for t in tokens)
                ):
                    genotype = [alleles[int(t)] for t in tokens]
                    if all(a in codes for a in genotype):
                        result = "".join(sorted(codes[a] for a in genotype))
                if result == "--" or (
                    key in exact_calls and exact_calls[key] != result
                ):
                    rejected.add(key)
                else:
                    exact_calls[key] = result
            elif is_hom_ref_alt and _hom_ref_covers_site(
                site, pos_i, end_i, has_info_end, ref_u
            ):
                seen.add(key)
                if carries_alt:
                    rejected.add(key)
                elif (
                    is_hom_ref_gt
                    and dp != "0"
                    and not policy.rejection(dp, gq, filtered)
                    and not identity_rejected
                ):
                    hom_ref_result = site.ref_code * len(tokens)
                    if key in hom_ref_calls and hom_ref_calls[key] != hom_ref_result:
                        hom_ref_rejected.add(key)
                    else:
                        hom_ref_calls[key] = hom_ref_result
                else:
                    hom_ref_rejected.add(key)
            else:
                if pos_i == site.position:
                    seen.add(key)
                if carries_alt:
                    seen.add(key)
                    rejected.add(key)

    calls: dict[str, str] = {}
    for key in seen:
        if key in rejected:
            calls[key] = "--"
        elif key in exact_calls:
            if key in hom_ref_calls and hom_ref_calls[key] != exact_calls[key]:
                calls[key] = "--"
            else:
                calls[key] = exact_calls[key]
        elif key in hom_ref_calls and key not in hom_ref_rejected:
            calls[key] = hom_ref_calls[key]
        else:
            calls[key] = "--"
    return calls


def call_manifest_indels(
    bindings: dict[str, str],
    template_roots: list[str],
    *,
    params: IndelOptions,
    lib: ReferenceLibrary,
    outdir: str,
    ploidy_args: list[str],
    threads: str,
    lifter: LiftOver | None = None,
) -> IndelCalls:
    if not lib.fasta:
        raise WGSExtractError("Indel probes require a reference FASTA.")
    if canonical_build(lib.build or "") not in {"hg19", "hg38"}:
        raise WGSExtractError(
            "Indel manifests require a known GRCh37 or GRCh38 reference."
        )
    workdir = tempfile.mkdtemp(prefix="Indels_", dir=outdir)
    probes: dict[str, IndelProbe] = {}
    metadata: dict[str, tuple[str, str, str, str]] = {}
    output: IndelCalls = {}
    manifest_hashes = {}
    counts: Counter[str] = Counter()
    for format_name, manifest in bindings.items():
        if vendor_output_profile(format_name).indel_encoding != "ID":
            raise WGSExtractError(f"No verified I/D output encoding for {format_name}.")
        fmt = get_template_format(format_name)
        if not fmt:
            raise WGSExtractError(f"Unknown indel output format: {format_name}")
        defined_ids: set[str] = set()
        definitions = read_indel_manifest(manifest, indel_ids=defined_ids)
        with open(manifest, "rb") as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            manifest_hashes[format_name] = digest.hexdigest()
        _, paths = _resolve_templates_for_format(template_roots, format_name, fmt)
        output[format_name] = {}
        for path in paths:
            for marker, chrom, position in template_rows(format_name, path):
                if not position.isdigit():
                    continue
                if marker in defined_ids:
                    output[format_name][marker, chrom, position] = "--"
                probe = definitions.get((marker, vendor_chrom(chrom), int(position)))
                if probe:
                    key = "P" + str(len(probes))
                    probes[key] = probe
                    metadata[key] = format_name, marker, chrom, position
                    output[format_name][marker, chrom, position] = "--"
    counts["matched_probe_definitions"] = len(probes)
    if lifter is None and any(probe.chrom != "MT" for probe in probes.values()):
        lifter = aadr_lifter(lib.build, workdir, lib.root)
    sites = _reference_windows(probes, lib.fasta, workdir, lifter)
    if sites:
        sites = _normalize_sites(sites, lib.fasta, workdir)
    if not sites:
        raise WGSExtractError(
            "No manifest probes match the selected reference unambiguously."
        )
    if params.region:
        from wgsextract_cli.core.region_selection import (
            comma_region_items,
            region_coordinates,
        )

        names = {site.chrom for site in sites.values()}
        intervals = []
        for region in comma_region_items(params.region):
            try:
                name, first, last = (
                    (region, 1, None) if region in names else region_coordinates(region)
                )
            except ValueError as exc:
                raise WGSExtractError(f"Invalid indel region: {exc}") from exc
            chrom_name = match_chromosome_name(name, names)
            intervals.append((chrom_name, first, last if last is not None else 2**63))
        sites = {
            key: site
            for key, site in sites.items()
            if any(
                site.chrom == chrom and start <= site.position <= end
                for chrom, start, end in intervals
            )
        }
    counts["reference_verified_normalized_probes"] = len(sites)
    with open(
        Path(workdir, "probe-map.tsv"), "w", encoding="utf-8", newline="\n"
    ) as stream:
        stream.write(
            "#PROBE\tFORMAT\tID\tCHROM\tPOS\tCALL_CHROM\tCALL_POS\tREF\tALT\tREF_CODE\tALT_CODE\n"
        )
        for key, site in sites.items():
            stream.write(
                "\t".join(
                    (
                        key,
                        *metadata[key],
                        site.chrom,
                        str(site.position),
                        site.ref,
                        site.alt,
                        site.ref_code,
                        site.alt_code,
                    )
                )
                + "\n"
            )
    if not sites:
        Path(workdir, "indel-calls.tsv").write_text(
            "#FORMAT\tID\tCHROM\tPOS\tCALL\n", encoding="utf-8", newline="\n"
        )
        _write_summary(workdir, counts, manifest_hashes, lib.build)
        return output
    targets = Path(workdir, "alleles.tsv")
    with targets.open("w", encoding="utf-8", newline="\n") as stream:
        for site in sorted(set(sites.values()), key=lambda s: (s.chrom, s.position)):
            stream.write(f"{site.chrom}\t{site.position}\t{site.ref},{site.alt}\n")
    run_command(["bgzip", "-f", str(targets)])
    target_gz = str(targets) + ".gz"
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", target_gz])
    vcf = str(Path(workdir, "indels.vcf.gz"))
    is_vcf = is_vcf_path(params.input)
    if is_vcf:
        source = prepare_indel_vcf(str(params.input), workdir)
        chroms = vcf_index_chromosomes(source)
        if not any(match_chromosome_name(s.chrom, set(chroms)) for s in sites.values()):
            Path(workdir, "indel-calls.tsv").write_text(
                "#FORMAT\tID\tCHROM\tPOS\tCALL\n", encoding="utf-8", newline="\n"
            )
            _write_summary(workdir, counts, manifest_hashes, lib.build)
            return output
        rename = Path(workdir, "rename-chromosomes.tsv")
        rename.write_text(
            "".join(
                f"{chrom}\t{matched}\n"
                for chrom in chroms
                if (
                    matched := match_chromosome_name(
                        chrom, {s.chrom for s in sites.values()}
                    )
                )
            ),
            encoding="utf-8",
            newline="\n",
        )
        regions = Path(workdir, "input-regions.tsv")
        source_sites = {
            key: replace(site, chrom=source_chrom)
            for key, site in sites.items()
            if (source_chrom := match_chromosome_name(site.chrom, set(chroms)))
        }
        _calling_regions(source_sites, regions, padding=200)
        run_pipeline(
            [
                ["bcftools", "view", "-R", str(regions), "-Ou", source],
                ["bcftools", "annotate", "--rename-chrs", str(rename), "-Ou"],
                [
                    "bcftools",
                    "norm",
                    "-m",
                    "-any",
                    "--multi-overlaps",
                    ".",
                    "-f",
                    lib.fasta,
                    "-Oz",
                    "-o",
                    vcf,
                ],
            ],
            stdout=None,
            description="Normalize manifest-defined input indels",
        )
    else:
        from wgsextract_cli.core import ultima

        calling_regions = Path(workdir, "calling-regions.tsv")
        _calling_regions(sites, calling_regions)
        run_pipeline(
            [
                [
                    "bcftools",
                    "mpileup",
                    "-Ou",
                    "-B",
                    "-C",
                    "50",
                    "-q",
                    "10",
                    *ultima.bcftools_options(str(params.input))[0],
                    "-a",
                    "FORMAT/DP,FORMAT/AD",
                    "--threads",
                    threads,
                    "-f",
                    lib.fasta,
                    "-T",
                    target_gz,
                    "-R",
                    str(calling_regions),
                    str(params.input),
                ],
                [
                    "bcftools",
                    "call",
                    "-m",
                    "-C",
                    "alleles",
                    "-T",
                    target_gz,
                    "--keep-alts",
                    "-f",
                    "GQ",
                    *ploidy_args,
                    "-Oz",
                    "-o",
                    vcf,
                ],
            ],
            stdout=None,
            description="Call sequence-defined indel probes",
        )
    calls = _calls_from_vcf(
        vcf,
        sites,
        params,
        workdir,
        {key: data[1] for key, data in metadata.items()},
        reference_qual=not is_vcf,
    )
    with open(
        Path(workdir, "indel-calls.tsv"), "w", encoding="utf-8", newline="\n"
    ) as stream:
        stream.write("#FORMAT\tID\tCHROM\tPOS\tCALL\n")
        for key, result in calls.items():
            format_name, marker, chrom, position = metadata[key]
            profile = vendor_output_profile(format_name)
            if len(result) == 1:
                result *= 2
                if profile.haploid_style == "single":
                    result = _haploid_letter(
                        result,
                        vendor_chrom(chrom),
                        position,
                        True,
                        profile.haploid_x_pars,
                    )
            output[format_name][marker, chrom, position] = result
            counts["called" if result != "--" else "rejected"] += 1
            stream.write(f"{format_name}\t{marker}\t{chrom}\t{position}\t{result}\n")
    _write_summary(workdir, counts, manifest_hashes, lib.build)
    return output
