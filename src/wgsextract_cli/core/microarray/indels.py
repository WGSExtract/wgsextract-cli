"""Opt-in, manifest-defined indel calling, isolated from the legacy SNP stream."""

from __future__ import annotations

import bisect
import hashlib
import json
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.file_probes import optional_probe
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
from wgsextract_cli.core.reference_evidence_records import reference_depth
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS
from wgsextract_cli.core.variant_files import (
    is_vcf_path,
    match_chromosome_name,
    vcf_index_chromosomes,
)
from wgsextract_cli.core.variant_sample import indexed_vcf_copy

if TYPE_CHECKING:
    from pyliftover import LiftOver


IndelCalls = dict[str, dict[tuple[str, str, str], str]]
_HOM_REF_ALTS = frozenset({".", *SYMBOLIC_REFERENCE_ALTS})


def prepare_indel_vcf(source: str, outdir: str) -> str:
    """Keep preparation local, including when a source is on read-only storage."""
    if optional_probe(vcf_index_chromosomes, source):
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


@dataclass(frozen=True)
class _VcfRow:
    chrom: str
    pos: int
    end: int
    has_info_end: bool
    info_min_dp: str
    source_id: str
    ref_u: str
    alt_list: tuple[str, ...]
    filtered: str
    tokens: tuple[str, ...]
    dp: str
    fmt_min_dp: str
    gq: str


_Haplotype = tuple[str, _VcfRow | None, str]


def _unique_info_tag(base: str, used_tags: set[str]) -> str:
    tag = base
    suffix = 1
    while tag in used_tags:
        tag = f"{base}_{suffix}"
        suffix += 1
    used_tags.add(tag)
    return tag


def _tag_source_records(source_vcf: Path, dest_vcf: Path) -> tuple[str, str]:
    """Attach per-record origin metadata before bcftools norm splits/trims rows."""
    header_lines: list[str] = []
    used_tags: set[str] = set()
    with source_vcf.open(encoding="utf-8") as src:
        columns_line = ""
        for line in src:
            if line.startswith("##"):
                header_lines.append(line)
                if line.startswith("##INFO=<ID="):
                    used_tags.add(line[len("##INFO=<ID=") :].split(",", 1)[0])
            elif line.startswith("#"):
                columns_line = line
                break
        rec_tag = _unique_info_tag("WGSE_INDEL_REC", used_tags)
        ref_tag = _unique_info_tag("WGSE_INDEL_REF", used_tags)
        with dest_vcf.open("w", encoding="utf-8", newline="\n") as dst:
            for line in header_lines:
                dst.write(line)
            if columns_line:
                dst.write(
                    f"##INFO=<ID={rec_tag},Number=1,Type=Integer,"
                    'Description="Source VCF record index">\n'
                )
                dst.write(
                    f"##INFO=<ID={ref_tag},Number=1,Type=String,"
                    'Description="Pre-normalization hom-ref REF span">\n'
                )
                dst.write(columns_line)
            for index, line in enumerate(src, start=1):
                if not line.strip():
                    continue
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) >= 8:
                    ref_u = fields[3].upper()
                    alts = {a.upper() for a in fields[4].split(",")}
                    info = fields[7]
                    additions = [f"{rec_tag}={index}"]
                    # bcftools norm trims multi-base REF down to 1 base when ALT is '.'.
                    # Preserve the original REF so full-span hom-ref calls stay distinguishable
                    # from 1-base anchor-only records without turning them into END blocks.
                    has_end = any(item.startswith("END=") for item in info.split(";"))
                    if alts <= _HOM_REF_ALTS and len(ref_u) > 1 and not has_end:
                        additions.append(f"{ref_tag}={ref_u}")
                    extra = ";".join(additions)
                    fields[7] = (
                        extra if info in {"", "."} else f"{info.rstrip(';')};{extra}"
                    )
                dst.write("\t".join(fields) + "\n")
    return rec_tag, ref_tag


def _hom_ref_covers_site(
    site: IndelSite, pos: int, end: int, has_info_end: bool, ref_upper: str
) -> bool:
    site_end = site.position + len(site.ref) - 1
    if pos > site.position or end < site_end:
        return False
    if pos < site.position:
        if has_info_end:
            return True
        offset = site.position - pos
        return ref_upper[offset : offset + len(site.ref)] == site.ref
    if ref_upper.startswith(site.ref):
        return True
    return has_info_end and len(ref_upper) == 1 and site.ref.startswith(ref_upper)


def _reconstruct_haplotypes(rows: list[_VcfRow]) -> tuple[bool, list[_Haplotype]]:
    ploidy = len(rows[0].tokens)
    if not (1 <= ploidy <= 2) or any(len(row.tokens) != ploidy for row in rows):
        return False, []
    haplotypes: list[_Haplotype] = []
    for index in range(ploidy):
        carried: list[tuple[_VcfRow, str]] = []
        all_ref = True
        invalid = False
        for row in rows:
            token = row.tokens[index]
            if token == "0":
                continue
            all_ref = False
            if token.isdigit():
                allele_index = int(token)
                if 1 <= allele_index <= len(row.alt_list):
                    carried.append((row, row.alt_list[allele_index - 1]))
                else:
                    invalid = True
            elif token != ".":
                invalid = True
        if invalid or len(carried) > 1:
            haplotypes.append(("invalid", None, ""))
        elif len(carried) == 1:
            haplotypes.append(("alt", carried[0][0], carried[0][1]))
        elif all_ref:
            haplotypes.append(("ref", None, "0"))
        else:
            haplotypes.append(("missing", None, "."))
    return True, haplotypes


def _spanning_star_counts(
    site: IndelSite, valid_gt: bool, haplotypes: list[_Haplotype]
) -> tuple[int, int] | None:
    """Return (ref_count, star_count) when a downstream record only carries
    literal `*` alleles strictly inside `site`'s deleted bases."""
    if (
        not valid_gt
        or len(site.ref) <= len(site.alt)
        or not site.ref.startswith(site.alt)
    ):
        return None
    del_start = site.position + len(site.alt)
    del_end = site.position + len(site.ref) - 1
    ref_count = 0
    star_count = 0
    for kind, row, allele in haplotypes:
        if kind == "ref":
            ref_count += 1
        elif (
            kind == "alt"
            and allele == "*"
            and row is not None
            and del_start <= row.pos <= del_end
        ):
            star_count += 1
        else:
            return None
    return (ref_count, star_count) if star_count > 0 else None


def _calls_from_vcf(
    vcf: str,
    sites: dict[str, IndelSite],
    params: CallOptions,
    workdir: str,
    marker_ids: dict[str, str] | None = None,
    *,
    quality: MicroarrayQuality | None = None,
    reference_qual: bool = False,
    record_id_tag: str | None = None,
    source_ref_tag: str | None = None,
) -> dict[str, str]:
    samples = _query_lines(["bcftools", "query", "-l", vcf], workdir)
    if len(samples) != 1:
        raise WGSExtractError("Indel calling requires a single-sample VCF.")
    policy = quality if quality is not None else quality_policy(params)
    identity = identity_policy(params)
    by_chrom: dict[str, list[tuple[int, str]]] = defaultdict(list)
    max_ref_len: dict[str, int] = defaultdict(int)
    for key, site in sites.items():
        by_chrom[site.chrom].append((site.position, key))
        max_ref_len[site.chrom] = max(max_ref_len[site.chrom], len(site.ref))
    chrom_positions: dict[str, list[int]] = {}
    chrom_keys: dict[str, list[str]] = {}
    for chrom, entries in by_chrom.items():
        entries.sort(key=lambda item: item[0])
        chrom_positions[chrom] = [item[0] for item in entries]
        chrom_keys[chrom] = [item[1] for item in entries]

    prefix_tags = ""
    if record_id_tag:
        prefix_tags += f"%INFO/{record_id_tag}\t"
    if source_ref_tag:
        prefix_tags += f"%INFO/{source_ref_tag}\t"
    query = (
        f"{prefix_tags}%CHROM\t%POS\t%INFO/END\t%INFO/MIN_DP\t%ID\t%REF\t%ALT\t%FILTER"
        "[\t%GT\t%DP\t%MIN_DP\t%GQ]"
    )
    query += "\t%QUAL\n" if reference_qual else "\n"

    grouped_records: dict[tuple[str, str], list[_VcfRow]] = defaultdict(list)
    for row_index, line in enumerate(
        _query_lines(["bcftools", "query", "-u", "-f", query, vcf], workdir)
    ):
        fields = line.split("\t")
        qual = fields.pop() if reference_qual else "."
        src_rec = fields.pop(0) if record_id_tag else "."
        src_ref = fields.pop(0) if source_ref_tag else "."
        (
            chrom,
            pos,
            info_end,
            info_min_dp,
            source_id,
            ref,
            alt,
            filtered,
            gt,
            dp,
            fmt_min_dp,
            gq,
        ) = fields
        # bcftools omits GQ at confident hom-ref calls, even with forced
        # alleles. Only its internally generated single-sample QUAL is used.
        if reference_qual and gq == "." and gt in {"0", "0/0", "0|0"}:
            gq = qual
        pos_i = int(pos)
        ref_u = ref.upper()
        alt_list = tuple(a.upper() for a in alt.split(","))
        if (
            src_ref != "."
            and set(alt_list) <= _HOM_REF_ALTS
            and len(src_ref) > len(ref_u)
        ):
            ref_u = src_ref.upper()
        has_info_end = info_end.isdigit()
        end_i = int(info_end) if has_info_end else pos_i + len(ref_u) - 1
        group_key = ("rec", src_rec) if src_rec != "." else ("row", str(row_index))
        grouped_records[group_key].append(
            _VcfRow(
                chrom=chrom,
                pos=pos_i,
                end=end_i,
                has_info_end=has_info_end,
                info_min_dp=info_min_dp,
                source_id=source_id,
                ref_u=ref_u,
                alt_list=alt_list,
                filtered=filtered,
                tokens=tuple(gt.replace("|", "/").split("/")),
                dp=dp,
                fmt_min_dp=fmt_min_dp,
                gq=gq,
            )
        )

    seen: set[str] = set()
    exact_calls: dict[str, str] = {}
    exact_allele_counts: dict[str, tuple[int, int]] = {}
    explicit_hom_ref_calls: dict[str, str] = {}
    explicit_overlap: set[str] = set()
    block_calls: dict[str, str] = {}
    block_rejected: set[str] = set()
    spanning_star_records: dict[str, list[tuple[int, int]]] = defaultdict(list)
    rejected: set[str] = set()

    for rows in grouped_records.values():
        chrom = rows[0].chrom
        positions = chrom_positions.get(chrom)
        if not positions:
            continue
        rec_start = min(row.pos for row in rows)
        rec_end = max(row.end for row in rows)
        left = bisect.bisect_left(positions, rec_start - max_ref_len[chrom] + 1)
        right = bisect.bisect_right(positions, rec_end)
        candidate_keys = chrom_keys[chrom][left:right]
        if not candidate_keys:
            continue
        valid_gt, haplotypes = _reconstruct_haplotypes(rows)
        is_block = all(
            row.has_info_end and set(row.alt_list) <= _HOM_REF_ALTS for row in rows
        )
        for key in candidate_keys:
            site = sites[key]
            site_end = site.position + len(site.ref) - 1
            if not any(
                row.pos <= site_end and row.end >= site.position for row in rows
            ):
                continue
            identity_rejected = identity.rejection(
                (marker_ids or {}).get(key, "."), site.ref, site.alt
            ) or any(
                row.pos == site.position
                and any(
                    identity.rejection(rsid, row.ref_u, ",".join(row.alt_list))
                    for rsid in row.source_id.split(";")
                )
                for row in rows
            )
            seen.add(key)
            if is_block:
                r0 = rows[0]
                block_depth = reference_depth(
                    {"MIN_DP": r0.info_min_dp},
                    {"DP": r0.dp, "MIN_DP": r0.fmt_min_dp},
                    block=True,
                )
                depth_str = str(block_depth) if block_depth is not None else "."
                all_ref = valid_gt and all(kind == "ref" for kind, _, _ in haplotypes)
                if (
                    all_ref
                    and depth_str != "0"
                    and not policy.rejection(depth_str, r0.gq, r0.filtered)
                    and not identity_rejected
                ):
                    if _hom_ref_covers_site(site, r0.pos, r0.end, True, r0.ref_u):
                        hom_ref_result = site.ref_code * len(haplotypes)
                        if key in block_calls and block_calls[key] != hom_ref_result:
                            block_rejected.add(key)
                        else:
                            block_calls[key] = hom_ref_result
                else:
                    block_rejected.add(key)
                continue

            explicit_overlap.add(key)
            exact_rows = [
                row
                for row in rows
                if row.pos == site.position
                and row.ref_u == site.ref
                and site.alt in row.alt_list
            ]
            if exact_rows:
                r0 = exact_rows[0]
                codes: list[str] = []
                ref_count = 0
                alt_count = 0
                valid_exact = (
                    valid_gt
                    and r0.dp != "0"
                    and not policy.rejection(r0.dp, r0.gq, r0.filtered)
                    and not identity_rejected
                )
                if valid_exact:
                    for kind, row, allele in haplotypes:
                        if kind == "ref":
                            codes.append(site.ref_code)
                            ref_count += 1
                        elif (
                            kind == "alt"
                            and row is not None
                            and row.pos == site.position
                            and row.ref_u == site.ref
                            and allele == site.alt
                        ):
                            codes.append(site.alt_code)
                            alt_count += 1
                        else:
                            valid_exact = False
                            break
                if not valid_exact:
                    rejected.add(key)
                else:
                    result = "".join(sorted(codes))
                    if key in exact_calls and exact_calls[key] != result:
                        rejected.add(key)
                    else:
                        exact_calls[key] = result
                        exact_allele_counts[key] = (ref_count, alt_count)
            elif all(set(row.alt_list) <= _HOM_REF_ALTS for row in rows):
                r0 = rows[0]
                point_depth = reference_depth(
                    {"MIN_DP": r0.info_min_dp},
                    {"DP": r0.dp, "MIN_DP": r0.fmt_min_dp},
                    block=False,
                )
                depth_str = str(point_depth) if point_depth is not None else "."
                all_ref = valid_gt and all(kind == "ref" for kind, _, _ in haplotypes)
                if not (
                    all_ref
                    and depth_str != "0"
                    and not policy.rejection(depth_str, r0.gq, r0.filtered)
                    and not identity_rejected
                ):
                    rejected.add(key)
                elif _hom_ref_covers_site(site, r0.pos, r0.end, False, r0.ref_u):
                    hom_ref_result = site.ref_code * len(haplotypes)
                    if (
                        key in explicit_hom_ref_calls
                        and explicit_hom_ref_calls[key] != hom_ref_result
                    ):
                        rejected.add(key)
                    else:
                        explicit_hom_ref_calls[key] = hom_ref_result
            else:
                star_counts = _spanning_star_counts(site, valid_gt, haplotypes)
                if star_counts is not None:
                    spanning_star_records[key].append(star_counts)
                elif not valid_gt or any(kind != "ref" for kind, _, _ in haplotypes):
                    rejected.add(key)

    for key, star_counts_list in spanning_star_records.items():
        expected = exact_allele_counts.get(key)
        if expected is None or any(counts != expected for counts in star_counts_list):
            rejected.add(key)

    calls: dict[str, str] = {}
    for key in seen:
        if key in rejected:
            calls[key] = "--"
        elif key in exact_calls:
            if (
                key in explicit_hom_ref_calls
                and explicit_hom_ref_calls[key] != exact_calls[key]
            ):
                calls[key] = "--"
            else:
                calls[key] = exact_calls[key]
        elif key in explicit_hom_ref_calls:
            calls[key] = explicit_hom_ref_calls[key]
        elif (
            key not in explicit_overlap
            and key in block_calls
            and key not in block_rejected
        ):
            calls[key] = block_calls[key]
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
    record_id_tag: str | None = None
    source_ref_tag: str | None = None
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
        extracted = Path(workdir, "extracted.vcf")
        tagged = Path(workdir, "tagged.vcf")
        run_pipeline(
            [
                ["bcftools", "view", "-R", str(regions), "-Ou", source],
                [
                    "bcftools",
                    "annotate",
                    "--rename-chrs",
                    str(rename),
                    "-Ov",
                    "-o",
                    str(extracted),
                ],
            ],
            stdout=None,
            description="Extract manifest-defined input indels",
        )
        record_id_tag, source_ref_tag = _tag_source_records(extracted, tagged)
        run_command(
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
                str(tagged),
            ]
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
        record_id_tag=record_id_tag,
        source_ref_tag=source_ref_tag,
    )
    with open(
        Path(workdir, "indel-calls.tsv"), "w", encoding="utf-8", newline="\n"
    ) as stream:
        stream.write("#FORMAT\tID\tCHROM\tPOS\tCALL\n")
        for key, result in calls.items():
            format_name, marker, chrom, position = metadata[key]
            profile = vendor_output_profile(format_name)
            fmt_info = get_template_format(format_name)
            template_build = (fmt_info.get("build") if fmt_info else None) or "GRCh37"
            if len(result) == 1:
                result *= 2
                if profile.haploid_style == "single":
                    result = _haploid_letter(
                        result,
                        vendor_chrom(chrom),
                        position,
                        True,
                        profile.haploid_x_pars,
                        build=template_build,
                    )
            output[format_name][marker, chrom, position] = result
            counts["called" if result != "--" else "rejected"] += 1
            stream.write(f"{format_name}\t{marker}\t{chrom}\t{position}\t{result}\n")
    _write_summary(workdir, counts, manifest_hashes, lib.build)
    return output
