"""Reference-backed SNP export, without imputation or sample-only strand flips."""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.core.bgzf import bgzip_command
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import DownloadRequired
from wgsextract_cli.core.microarray.raw_info import quick_raw_sex
from wgsextract_cli.core.microarray.raw_liftover import ChainLifter
from wgsextract_cli.core.microarray.raw_liftover_chains import (
    BUILD_NAMES,
    chain_directories,
    missing_chains_message,
    target_status,
)
from wgsextract_cli.core.microarray.raw_parse import (
    COMPLEMENT,
    SNV_BASES,
    ParsedRawFile,
    build_key,
    is_forward_strand_raw,
    is_x_par,
    normalize_chrom,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.microarray.raw_to_vcf import _sanitize_sample_name
from wgsextract_cli.core.microarray.ref_bases import (
    PRIMARY_CHROMS,
    _fasta_detected_build,
    _parse_fai_contigs,
    fetch_fasta_bases,
    find_local_fasta_for_build,
    load_ref_bases,
    ref_bases_asset_path,
)
from wgsextract_cli.core.microarray.templates import (
    _resolve_templates_for_format,
    get_template_format,
    template_rows,
)
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.ncount_table import packaged_table
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command


@dataclass
class ExportSite:
    marker: str
    chrom: str
    source_pos: int
    pos: int
    gt: str
    strand: str
    pair: str = "unknown"
    status: str = "ok"
    inverted: bool = False


def checked_source_build(
    raw: ParsedRawFile, given: str | None, roots: Sequence[str]
) -> tuple[str, str]:
    """Use coordinate evidence ahead of declarations, never a guessed build."""
    explicit = build_key(given)
    declared = build_key(raw.export.declared_build)
    best = raw.detection.best
    exact = best is not None and best.match == "exact" and not raw.detection.ambiguous
    detected = build_key(best.revision.build) if exact and best else None
    if explicit and (detected or declared) and explicit != (detected or declared):
        raise UsageError("--source-build conflicts with the microarray build evidence.")
    selected = detected or explicit or declared
    if selected not in BUILD_NAMES:
        raise UsageError(
            "Cannot verify the microarray build; pass --source-build from the original export documentation."
        )
    if detected and declared and detected != declared:
        warn(
            "microarray_build_header",
            "Exact chip coordinates disagree with the header; using the coordinate build.",
        )
    evidence = (
        "exact coordinate fingerprint"
        if detected
        else "explicit build"
        if explicit
        else "file header"
    )
    # A local, same-build template can disprove a declaration even for a partial
    # export. ID-only matches are not coordinate evidence on their own.
    if (
        best
        and not raw.detection.ambiguous
        and (best.match in {"exact", "markers"} or best.score >= 0.5)
        and best.revision.template
        and build_key(best.revision.build) == selected
    ):
        name = best.revision.template
        info = get_template_format(name)
        if info and roots:
            try:
                _head, bodies = _resolve_templates_for_format(list(roots), name, info)
            except WGSExtractError:
                # Missing templates are normal for an offline installation.
                pass
            else:
                wanted = {row[0] for row in raw.rows}
                coordinates: dict[str, set[tuple[str, int]]] = defaultdict(set)
                for body in bodies:
                    for marker, chrom, template_pos in template_rows(
                        name, body, stream=True
                    ):
                        if marker in wanted:
                            coordinates[marker].add(
                                (normalize_chrom(chrom), int(template_pos))
                            )
                for marker, _raw_chrom, chrom, pos, _gt in raw.rows:
                    if (
                        marker in coordinates
                        and (chrom, pos) not in coordinates[marker]
                    ):
                        raise UsageError(
                            f"Marker {marker} conflicts with {BUILD_NAMES[selected]} template coordinates; the file may use a wrong or mixed build."
                        )
                if coordinates:
                    evidence += "; local template coordinates checked"
    return selected, evidence


def _sites(raw: ParsedRawFile, source: str) -> list[ExportSite]:
    forward = is_forward_strand_raw(raw)
    quirks = (
        raw.strand_quirks
        if forward and source == "hg19" and not raw.detection.ambiguous
        else {}
    )
    grouped: dict[tuple[str, int], list[ExportSite]] = defaultdict(list)
    for marker, _raw_chrom, chrom, pos, allele in raw.rows:
        gt, missing = normalize_genotype(allele)
        rule = quirks.get((marker, chrom, pos))
        corrected = normalize_strand_for_ref(gt, rule)
        strand = (
            "flipped" if corrected != gt else "forward" if forward else "unresolved"
        )
        site = ExportSite(marker, chrom, pos, pos, corrected, strand)
        rule_matches = rule is not None and (set(gt) <= rule[0] or set(gt) <= rule[1])
        if rule_matches and rule:
            site.pair = "".join(sorted(rule[1]))
        if missing:
            site.status = "no_call"
        elif not set(gt) <= SNV_BASES:
            site.status = "indel_code"
        elif strand == "unresolved" or (rule is not None and not rule_matches):
            site.status = "strand_unresolved"
        elif set(corrected) in ({"A", "T"}, {"C", "G"}) and site.pair == "unknown":
            site.status = "palindrome_unresolved"
        if chrom not in PRIMARY_CHROMS or pos < 1:
            site.status = "invalid_coordinate"
        # A single observed allele does not establish a diploid PAR genotype.
        if len(site.gt) == 1 and is_x_par(_raw_chrom, pos, source):
            site.status = "par_haploid"
        grouped[(chrom, pos)].append(site)
    sites = []
    for entries in grouped.values():
        first = entries[0]
        if len({(entry.gt, entry.status) for entry in entries}) > 1:
            first.status = "duplicate_conflict"
        first.marker = ";".join(dict.fromkeys(entry.marker for entry in entries))
        sites.append(first)
    return sites


def _lift(
    sites: list[ExportSite], source: str, target: str, ref: str | None
) -> list[str]:
    if source == target:
        return []
    directories = chain_directories(
        resolve_reference_library(ref if ref and Path(ref).is_dir() else None),
        [str(Path(ref).parent)] if ref else [],
    )
    status = target_status(source, target, directories)
    if status.state == "missing":
        raise DownloadRequired(missing_chains_message(status, source))
    if status.state != "ready":
        raise UsageError(f"No local chain route from {source} to {target}.")
    lifter = ChainLifter(status.steps)
    blocked: set[tuple[str, int]] = set()
    claims: Counter[tuple[str, int]] = Counter()
    for site in sites:
        if site.status == "invalid_coordinate":
            continue
        placement = lifter.lift(chromosome_name(site.chrom, prefixed=True), site.pos)
        if placement.reason:
            site.pos = 0
            site.status = "liftover_" + placement.reason
            blocked.update((site.chrom, pos) for pos in placement.claims)
        else:
            site.pos = placement.position
            site.inverted = placement.inverted
            if placement.inverted:
                site.gt = site.gt.translate(COMPLEMENT)
                if site.pair != "unknown":
                    site.pair = "".join(sorted(site.pair.translate(COMPLEMENT)))
            claims[(site.chrom, site.pos)] += 1
    for site in sites:
        key = (site.chrom, site.pos)
        if claims[key] > 1 or key in blocked:
            site.pos = 0
            site.status = "liftover_collision"
    return [step.chain.name for step in status.steps]


def _table_contigs(build: str) -> dict[str, tuple[str, int]]:
    """Primary assembly lengths for the packaged build 37/38 base tables."""
    model = {
        "hg19": "hs37d5.fa.gz",
        "hg38": "GRCh38.primary_assembly.genome.fa.gz",
    }.get(build)
    return {
        normalize_chrom(name): (normalize_chrom(name), values[0])
        for entry in packaged_table()
        if entry.reference == model
        for name, values in entry.sequences.items()
        if normalize_chrom(name) in PRIMARY_CHROMS
    }


def export_raw_vcf(
    input_path: Path,
    output: Path,
    audit: Path,
    *,
    source_build: str | None = None,
    target: str | None = None,
    ref: str | None = None,
    template_roots: Sequence[str] = (),
) -> dict[str, object]:
    """Write sorted BGZF + CSI and a site audit; callers publish them together."""
    raw = parse_raw_file(input_path, template_roots=template_roots)
    source, evidence = checked_source_build(raw, source_build, template_roots)
    target = build_key(target) or source
    if target not in BUILD_NAMES:
        raise UsageError("Unsupported --target.")
    sites = _sites(raw, source)
    chains = _lift(sites, source, target, ref)
    fasta = find_local_fasta_for_build(target, ref)
    if (
        ref
        and Path(ref).is_file()
        and (fasta is None or _fasta_detected_build(fasta) != target)
    ):
        raise UsageError(
            "--ref must be an indexed FASTA with a verified matching build."
        )
    positions: dict[str, list[int]] = defaultdict(list)
    for site in sites:
        if site.pos > 0 and site.chrom in PRIMARY_CHROMS:
            positions[site.chrom].append(site.pos)
    if fasta is not None and not get_tool_path("samtools"):
        fasta = None
    table = load_ref_bases(target) if fasta is None else None
    bases = fetch_fasta_bases(fasta, positions) if fasta else {}
    reference = (
        str(fasta) if fasta else str(ref_bases_asset_path(target) or "unavailable")
    )
    contigs = (
        _parse_fai_contigs(Path(f"{fasta}.fai")) if fasta else _table_contigs(target)
    )
    marker_counts = Counter(
        marker for site in sites for marker in site.marker.split(";")
    )
    counts: Counter[str] = Counter()
    records = []
    with audit.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(
            (
                "marker",
                "chrom",
                "source_pos",
                "target_pos",
                "strand",
                "chain_inverted",
                "probe_pair",
                "status",
            )
        )
        for site in sorted(
            sites,
            key=lambda s: (
                PRIMARY_CHROMS.index(s.chrom) if s.chrom in PRIMARY_CHROMS else 99,
                s.pos,
            ),
        ):
            base = (
                bases.get((site.chrom, site.pos))
                if fasta
                else table.get(site.chrom, site.pos)
                if table
                else None
            )
            if site.pos and not base:
                site.status = "unknown_ref"
            if (
                base
                and site.status == "ok"
                and len(set(site.gt)) == 1
                and site.gt[0] == base.translate(COMPLEMENT)
                and site.pair == "unknown"
            ):
                site.status = "palindrome_unresolved"
            counts[site.status] += 1
            writer.writerow(
                (
                    site.marker,
                    site.chrom,
                    site.source_pos,
                    site.pos or ".",
                    site.strand,
                    int(site.inverted),
                    site.pair,
                    site.status,
                )
            )
            if not base or not site.pos or site.chrom not in PRIMARY_CHROMS:
                continue
            called = site.status == "ok"
            alt = sorted(set(site.gt) - {base}) if called else []
            alleles = [base, *alt]
            gt = (
                "/".join(str(alleles.index(a)) for a in site.gt)
                if called
                else "."
                if len(site.gt) == 1
                else "./."
            )
            palindrome = site.pair in {"AT", "CG"}
            info = f"WGSE_STRAND={site.strand};WGSE_PAL={'yes' if palindrome else 'unknown' if site.pair == 'unknown' else 'no'};WGSE_STATUS={site.status};WGSE_INVERTED={int(site.inverted)}"
            marker = (
                site.marker
                if all(c.isalnum() or c in "_.-;" for c in site.marker)
                and all(marker_counts[token] == 1 for token in site.marker.split(";"))
                else "."
            )
            records.append(
                f"{contigs[site.chrom][0]}\t{site.pos}\t{marker}\t{base}\t{','.join(alt) or '.'}\t.\t.\t{info}\tGT\t{gt}\n"
            )
    if not records:
        raise UsageError(
            "No input sites have verified reference bases; supply a matching indexed --ref FASTA."
        )
    sex = quick_raw_sex(input_path) or "unknown"
    details: dict[str, object] = {
        "source_build": source,
        "target_build": target,
        "build_evidence": evidence,
        "reference": reference,
        "vendor": raw.vendor_version,
        "revision_confidence": raw.detection.best.match
        if raw.detection.best
        else "unknown",
        "inferred_sex": sex,
        "chains": chains,
        "counts": dict(counts),
        "input_markers": len(raw.rows),
        "vcf_sites": len(records),
        "skipped_lines": raw.skipped_lines,
    }
    plain = output.with_suffix("")
    with plain.open("w", encoding="utf-8") as handle:
        handle.write("##fileformat=VCFv4.3\n")
        handle.write(
            f"##source=wgsextract-cli {__version__} microarray to-vcf\n##wgseSource=microarray\n##wgseAbsentSites=unknown_not_reference\n"
        )
        for key, value in details.items():
            if key != "counts":
                handle.write(
                    f"##wgse_{key}={str(value).replace(chr(10), ' ').replace(chr(13), ' ')}\n"
                )
        handle.write(f"##wgse_counts={dict(counts)}\n##wgse_input_md5={raw.md5}\n")
        for name, length in contigs.values():
            handle.write(f"##contig=<ID={name},length={length}>\n")
        for key, description in (
            ("WGSE_STRAND", "Source orientation: forward, flipped or unresolved"),
            ("WGSE_PAL", "Known probe pair palindrome: yes, no or unknown"),
            ("WGSE_STATUS", "Call or masking reason"),
        ):
            handle.write(
                f'##INFO=<ID={key},Number=1,Type=String,Description="{description}">\n'
            )
        handle.write(
            '##INFO=<ID=WGSE_INVERTED,Number=1,Type=Integer,Description="Chain inversion applied after source strand correction">\n'
        )
        handle.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
        handle.write(
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{_sanitize_sample_name(input_path)}\n"
        )
        handle.writelines(records)
    run_command(bgzip_command("-f", str(plain)))
    run_command(["bcftools", "index", "--csi", "--force", str(output)])
    return details
