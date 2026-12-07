"""Direct diploid consensus FASTA (``.dfna``) helpers for ancestry analyses.

Provides zero-round-trip genotype extraction from indexed or streaming ``.dfna`` /
``.dfna.gz`` files for:
- ``ancestry admixture`` (HGDP+1KG LD-pruned reference panel dosages)
- ``ancestry relate`` (Somalier site VCF generation with explicit ``GT:AD``)
- ``ancestry roh`` (``bcftools roh`` marker BCF extraction at AF-table sites)
"""

from __future__ import annotations

import gzip
import io
import subprocess
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import chromosome_name, match_chromosome_name
from wgsextract_cli.core.roh_regions import bare
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command

from ._io import sanitize_vcf_sample
from .diploid_codes import INSERTION_FLAG_LOWER, decode_diploid_base
from .reader import DiploidFastaReader

if TYPE_CHECKING:
    from wgsextract_cli.commands.ancestry._relate_vcf import Coverage, Site
    from wgsextract_cli.core import ancestry_reference

_SNV_CODES = frozenset({"A", "C", "G", "T", "R", "Y", "S", "W", "K", "M"})
_DEFAULT_SOMALIER_DEPTH = 20


def _decode_biallelic_dosage(ch: str, ref: str, alt: str) -> int | None:
    """Return ALT dosage (0, 1, 2) for a biallelic SNV, or None if uncalled/indel."""
    if not ch or ch in INSERTION_FLAG_LOWER:
        return None
    u = ch.upper()
    if u not in _SNV_CODES:
        return None
    a1, a2 = decode_diploid_base(u)
    if a1 not in (ref, alt) or a2 not in (ref, alt):
        return None
    return (1 if a1 == alt else 0) + (1 if a2 == alt else 0)


def extract_dfasta_admixture_dosages(
    path: str | Path,
    reference: ancestry_reference.AncestryReference,
    *,
    build_override: str | None = None,
) -> tuple[list[int], list[int], str, int]:
    """Read ALT allele dosages at HGDP+1KG ancestry sites directly from a ``.dfna``.

    Returns ``(site_indices, dosages, build, sites_available)`` in genome order.
    """
    with DiploidFastaReader(path) as reader:
        inferred = canonical_build(reader.build) if reader.build else None
        declared = canonical_build(build_override) if build_override else None
        if declared and inferred and declared != inferred:
            raise WGSExtractError(
                f"--build says {build_override}, but {Path(path).name} is on {inferred}."
            )
        build = declared or inferred or ""
        if not build:
            raise WGSExtractError(
                f"Can't tell which build {Path(path).name} is on (no chr1 length or "
                "recognized reference tag); pass --build."
            )
        sites = reference.sites(build)
        contig_names = list(reader.contig_lengths) if reader.indexed else None

        # Group reference site rows by canonical chromosome ("1".."22").
        by_chrom: dict[str, list[tuple[int, int, str, str]]] = {}
        for idx, (chrom_num, pos, ref_b, alt_b) in enumerate(
            zip(sites.chrom, sites.pos, sites.ref, sites.alt, strict=True)
        ):
            by_chrom.setdefault(str(int(chrom_num)), []).append(
                (int(pos), idx, str(ref_b).upper(), str(alt_b).upper())
            )

        called: dict[int, int] = {}
        available = 0

        if reader.indexed and contig_names is not None:
            for chrom_key, entries in by_chrom.items():
                contig = match_chromosome_name(chrom_key, contig_names)
                if contig is None:
                    continue
                contig_len = reader.contig_lengths[contig]
                valid = [e for e in entries if 1 <= e[0] <= contig_len]
                available += len(valid)
                if not valid:
                    continue
                site_keys = [(contig, pos) for pos in sorted({e[0] for e in valid})]
                raw_calls = reader.fetch_sites(site_keys, include_insertions=False)
                for pos, idx, ref_b, alt_b in valid:
                    call = raw_calls.get((contig, pos))
                    if call is None:
                        continue
                    dosage = _decode_biallelic_dosage(call.code, ref_b, alt_b)
                    if dosage is not None:
                        called[idx] = dosage
        else:
            for header, seq, _ins in reader.iter_contigs():
                chrom_key = bare(header.name)
                contig_entries = by_chrom.get(chrom_key)
                if not contig_entries:
                    continue
                seq_len = len(seq)
                valid = [e for e in contig_entries if 1 <= e[0] <= seq_len]
                available += len(valid)
                for pos, idx, ref_b, alt_b in valid:
                    dosage = _decode_biallelic_dosage(seq[pos - 1], ref_b, alt_b)
                    if dosage is not None:
                        called[idx] = dosage

        if available == 0:
            raise WGSExtractError(
                f"{Path(path).name} has none of the autosomes; ancestry needs them."
            )

    order = sorted(called)
    dosages = [called[i] for i in order]
    return order, dosages, build, available


def _dfasta_sites_by_contig(
    reader: DiploidFastaReader,
    sites: list[Site],
) -> dict[tuple[str, int], str]:
    """Fetch raw ``.dfna`` base characters at every ``(site.contig, site.pos)``."""
    results: dict[tuple[str, int], str] = {}
    if reader.indexed:
        contig_names = list(reader.contig_lengths)
        grouped: dict[str, list[tuple[str, int]]] = {}
        alias_cache: dict[str, str | None] = {}
        for site in sites:
            if site.contig not in alias_cache:
                alias_cache[site.contig] = match_chromosome_name(
                    site.contig, contig_names
                )
            resolved = alias_cache[site.contig]
            if resolved is None:
                continue
            if 1 <= site.pos <= reader.contig_lengths[resolved]:
                grouped.setdefault(resolved, []).append((site.contig, site.pos))
        for resolved, items in grouped.items():
            site_keys = [(resolved, pos) for pos in sorted({pos for _, pos in items})]
            fetched = reader.fetch_sites(site_keys, include_insertions=False)
            for orig_contig, pos in items:
                call = fetched.get((resolved, pos))
                if call is not None:
                    results[(orig_contig, pos)] = call.code
    else:
        by_bare: dict[str, list[tuple[str, int]]] = {}
        for site in sites:
            by_bare.setdefault(bare(site.contig), []).append((site.contig, site.pos))
        for header, seq, _ins in reader.iter_contigs():
            contig_items = by_bare.get(bare(header.name))
            if not contig_items:
                continue
            seq_len = len(seq)
            for orig_contig, pos in contig_items:
                if 1 <= pos <= seq_len:
                    results[(orig_contig, pos)] = seq[pos - 1]
    return results


def prepare_dfasta_somalier_vcf(
    dfna_path: str | Path,
    sites_path: str,
    folder: Path,
    sample_name: str,
) -> tuple[str, list[Coverage]]:
    """Build a bgzipped + tabix-indexed Somalier site VCF directly from a ``.dfna``.

    Writes ``GT:AD`` calls at every called biallelic site in ``sites_path`` using
    nominal depth ``20`` (``20,0`` / ``10,10`` / ``0,20``) so Somalier relatedness,
    sex inference, and 1000 Genomes superpopulation projection match BAM/VCF inputs.
    """
    from wgsextract_cli.commands.ancestry._relate_vcf import (
        Coverage,
        is_sex_contig,
        read_sites,
    )

    sites = read_sites(sites_path)
    safe_sample = sanitize_vcf_sample(sample_name)
    with DiploidFastaReader(dfna_path) as reader:
        bases = _dfasta_sites_by_contig(reader, sites)

    out = folder / "calls.vcf"
    autosomal_nonref = 0
    autosomal_contigs: set[str] = set()
    all_autosomal_contigs: set[str] = set()
    expected = 0.0
    has_af = True

    with out.open("w", encoding="utf-8", newline="\n") as f:
        f.write("##fileformat=VCFv4.2\n")
        f.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
        f.write('##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Depths">\n')
        for contig in dict.fromkeys(s.contig for s in sites):
            f.write(f"##contig=<ID={contig}>\n")
        f.write(
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{safe_sample}\n"
        )
        half = _DEFAULT_SOMALIER_DEPTH // 2
        for site in sites:
            if not is_sex_contig(site.contig):
                all_autosomal_contigs.add(site.contig)
                if site.af is None:
                    has_af = False
                else:
                    expected += 1.0 - (1.0 - site.af) ** 2
            ch = bases.get((site.contig, site.pos))
            if ch is None:
                continue
            dosage = _decode_biallelic_dosage(ch, site.ref, site.alt)
            if dosage is None:
                continue
            if dosage == 0:
                cell = f"0/0:{_DEFAULT_SOMALIER_DEPTH},0"
            elif dosage == 1:
                cell = f"0/1:{half},{half}"
            else:
                cell = f"1/1:0,{_DEFAULT_SOMALIER_DEPTH}"
            if dosage > 0 and not is_sex_contig(site.contig):
                autosomal_nonref += 1
                autosomal_contigs.add(site.contig)
            f.write(
                f"{site.contig}\t{site.pos}\t.\t{site.ref}\t{site.alt}\t.\tPASS\t.\tGT:AD\t{cell}\n"
            )

    gz = f"{out}.gz"
    with open(gz, "wb") as dest:
        run_command(["bgzip", "-c", str(out)], stdout=dest)
    run_command(["tabix", "-f", "-p", "vcf", gz])

    ratio = (autosomal_nonref / expected) if (has_af and expected > 0) else None
    on = (
        len(autosomal_contigs) / len(all_autosomal_contigs)
        if all_autosomal_contigs
        else 0.0
    )
    # dFASTA is an all-sites format: hom-ref calls are explicit, never variants-only.
    coverage = [Coverage(sample_name, ratio, on, None, False, False)]
    return gz, coverage


def extract_dfasta_roh_markers(
    dfna_path: str | Path,
    af_table_path: Path,
    scope_regions: list[tuple[str, int, int]],
    chr_prefix: bool,
    sample_name: str,
    work: Path,
) -> tuple[Path, Counter[str]]:
    """Build ``markers.bcf`` directly from a ``.dfna`` at the prepared ROH AF-table sites.

    ``scope_regions`` holds ``(bare_contig, start1, end1)`` intervals matching the
    command's assessed scope. Returns ``(markers_bcf_path, marker_counts)``.
    """
    # Group scope intervals by bare autosome name.
    scope_by_bare: dict[str, list[tuple[int, int]]] = {}
    for contig_bare, start1, end1 in scope_regions:
        scope_by_bare.setdefault(contig_bare, []).append((start1, end1))

    # Load AF-table markers inside the requested scope.
    by_bare: dict[str, list[tuple[str, int, str, str]]] = {}
    with gzip.open(af_table_path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            chrom = parts[0]
            contig_bare = bare(chrom)
            intervals = scope_by_bare.get(contig_bare)
            if not intervals:
                continue
            pos = int(parts[1])
            if not any(lo <= pos <= hi for lo, hi in intervals):
                continue
            ref, _, alt = parts[2].partition(",")
            ref_u, alt_u = ref.upper(), alt.upper()
            if len(ref_u) != 1 or len(alt_u) != 1 or ref_u == alt_u:
                continue
            by_bare.setdefault(contig_bare, []).append((chrom, pos, ref_u, alt_u))

    safe_sample = sanitize_vcf_sample(sample_name)
    counts: Counter[str] = Counter()
    markers_bcf = work / "markers.bcf"
    contig_order = list(dict.fromkeys(c for c, _, _ in scope_regions))

    with DiploidFastaReader(dfna_path) as reader:
        dfna_lengths = reader.contig_lengths
        dfna_names = list(dfna_lengths)

        # Fetch bases per bare contig.
        fetched_by_bare: dict[str, dict[int, str]] = {}
        if reader.indexed:
            for contig_bare, entries in by_bare.items():
                resolved = match_chromosome_name(contig_bare, dfna_names)
                if resolved is None:
                    continue
                clen = dfna_lengths[resolved]
                site_keys = [
                    (resolved, pos)
                    for pos in sorted(
                        {pos for _, pos, _, _ in entries if 1 <= pos <= clen}
                    )
                ]
                if site_keys:
                    fetched = reader.fetch_sites(site_keys, include_insertions=False)
                    fetched_by_bare[contig_bare] = {
                        pos: call.code for (_, pos), call in fetched.items()
                    }
        else:
            for header, seq, _ins in reader.iter_contigs():
                contig_bare = bare(header.name)
                contig_entries = by_bare.get(contig_bare)
                if not contig_entries:
                    continue
                seq_len = len(seq)
                fetched_by_bare[contig_bare] = {
                    pos: seq[pos - 1]
                    for _, pos, _, _ in contig_entries
                    if 1 <= pos <= seq_len
                }

        # Stream VCF into `bcftools view -Ob -o markers.bcf`.
        err_log = work / "dfasta_roh_markers.stderr"
        with (
            err_log.open("wb") as err_stream,
            popen(
                ["bcftools", "view", "-Ob", "-o", str(markers_bcf), "-"],
                stdin=subprocess.PIPE,
                stderr=err_stream,
            ) as proc,
        ):
            assert proc.stdin is not None
            writer = io.TextIOWrapper(proc.stdin, encoding="utf-8", newline="\n")
            try:
                writer.write("##fileformat=VCFv4.2\n")
                writer.write(
                    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
                )
                for contig_bare in contig_order:
                    out_contig = chromosome_name(contig_bare, prefixed=chr_prefix)
                    resolved = (
                        match_chromosome_name(contig_bare, dfna_names)
                        if dfna_names
                        else None
                    )
                    length = dfna_lengths.get(resolved) if resolved else None
                    if length is not None:
                        writer.write(f"##contig=<ID={out_contig},length={length}>\n")
                    else:
                        writer.write(f"##contig=<ID={out_contig}>\n")
                writer.write(
                    f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{safe_sample}\n"
                )
                for contig_bare in contig_order:
                    out_entries = by_bare.get(contig_bare)
                    if not out_entries:
                        continue
                    site_bases = fetched_by_bare.get(contig_bare, {})
                    for chrom, pos, ref_u, alt_u in out_entries:
                        ch = site_bases.get(pos)
                        if ch is None:
                            continue
                        counts["records"] += 1
                        dosage = _decode_biallelic_dosage(ch, ref_u, alt_u)
                        if dosage is None:
                            counts["missing_genotype"] += 1
                            continue
                        if dosage == 0:
                            counts["hom_ref"] += 1
                            gt = "0/0"
                        elif dosage == 1:
                            counts["het"] += 1
                            gt = "0/1"
                        else:
                            counts["hom_alt"] += 1
                            gt = "1/1"
                        writer.write(
                            f"{chrom}\t{pos}\t.\t{ref_u}\t{alt_u}\t.\tPASS\t.\tGT\t{gt}\n"
                        )
            finally:
                writer.close()
                rc = proc.wait()
        if rc != 0:
            tail = err_log.read_text(encoding="utf-8", errors="replace").strip()[-600:]
            raise WGSExtractError(f"bcftools failed writing ROH markers: {tail}")

    return markers_bcf, counts
