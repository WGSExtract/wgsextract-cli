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
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import chromosome_name, match_chromosome_name
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.roh_regions import bare
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_files import calculate_bam_md5

from ._io import resolve_ref_for_dfna, sanitize_vcf_sample
from .diploid_codes import INSERTION_FLAG_LOWER, decode_diploid_base
from .reader import DiploidFastaReader

if TYPE_CHECKING:
    from wgsextract_cli.commands.ancestry._relate_vcf import Coverage, Site
    from wgsextract_cli.core import ancestry_reference

_SNV_CODES = frozenset({"A", "C", "G", "T", "R", "Y", "S", "W", "K", "M"})
_DEFAULT_SOMALIER_DEPTH = 20
_ROH_WINDOW = 4_000_000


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
    confident: Any | None = None,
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
    if confident is not None:
        order = [
            i
            for i in order
            if confident.contains(str(int(sites.chrom[i])), int(sites.pos[i]))
        ]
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


def dfasta_header_and_sample(path: str) -> tuple[str, list[str]]:
    """Build synthetic VCF ``##contig`` header and sample name list for ``relate``."""
    with DiploidFastaReader(path) as reader:
        sample = reader.sample
        lengths = (
            dict(reader.contig_lengths)
            if reader.indexed
            else {h.name: len(seq) for h, seq, _ins in reader.iter_contigs()}
        )
    header = "".join(f"##contig=<ID={c},length={n}>\n" for c, n in lengths.items())
    return header, [sample]


def resolve_relate_reference(
    item_path: str,
    item_kind: str,
    ref: Path | None,
    tmp: str,
    stack: object,
    prepared: dict[str, str],
) -> str:
    """Resolve and index/decompress the reference FASTA for ``ancestry relate``."""
    import contextlib

    from wgsextract_cli.commands.vcf.basic import plain_reference

    assert isinstance(stack, contextlib.ExitStack)
    lib = ReferenceLibrary(
        expand_path(ref) if ref else None,
        None if item_kind == "dfasta" else calculate_bam_md5(item_path, None),
        input_path=item_path,
    )
    fasta = lib.fasta or (
        resolve_ref_for_dfna(ref, item_path) if item_kind == "dfasta" else None
    )
    if not fasta or not Path(fasta).is_file():
        raise WGSExtractError(
            f"--ref is required for {item_path}: the reference FASTA it was aligned or called against."
        )
    if fasta in prepared:
        return prepared[fasta]
    if fasta.lower().endswith(".gz") and not Path(f"{fasta}.gzi").is_file():
        prepared[fasta] = stack.enter_context(plain_reference(fasta, tmp))
        return prepared[fasta]
    if not Path(f"{fasta}.fai").is_file():
        build_fasta_indexes(fasta)
    return fasta


def _iter_af_table_for_regions(
    af_table_path: Path, regions: list[str] | None
) -> Iterator[str]:
    """Stream lines from ``af_table_path``, using ``tabix`` when indexed."""
    indexed = (
        Path(f"{af_table_path}.tbi").is_file() or Path(f"{af_table_path}.csi").is_file()
    )
    if indexed and regions:
        for reg in regions:
            with popen(
                ["tabix", str(af_table_path), reg], stdout=subprocess.PIPE
            ) as proc:
                assert proc.stdout is not None
                yield from io.TextIOWrapper(proc.stdout, encoding="utf-8")
                rc = proc.wait()
            if rc != 0:
                raise WGSExtractError(
                    f"tabix failed querying {af_table_path} for {reg}."
                )
        return
    with gzip.open(af_table_path, "rt", encoding="utf-8") as handle:
        yield from handle


def extract_dfasta_roh_markers(
    dfna_path: str | Path,
    af_table_path: Path,
    scope_regions: list[tuple[str, int, int]],
    chr_prefix: bool,
    sample_name: str,
    work: Path,
) -> tuple[Path, Counter[str]]:
    """Build ``markers.bcf`` directly from a ``.dfna`` at the prepared ROH AF-table sites.

    Streams the AF table into ``bcftools view -Ob`` using a bounded sliding window
    so whole-genome 1KG/gnomAD panels run in O(4 MB) RAM without loading all sites.
    """
    scope_by_bare: dict[str, list[tuple[int, int]]] = {}
    for contig_bare, start1, end1 in scope_regions:
        scope_by_bare.setdefault(contig_bare, []).append((start1, end1))

    safe_sample = sanitize_vcf_sample(sample_name)
    counts: Counter[str] = Counter()
    markers_bcf = work / "markers.bcf"
    contig_order = list(dict.fromkeys(c for c, _, _ in scope_regions))
    af_indexed = (
        Path(f"{af_table_path}.tbi").is_file() or Path(f"{af_table_path}.csi").is_file()
    )

    with DiploidFastaReader(dfna_path) as reader:
        dfna_lengths = reader.contig_lengths
        dfna_names = list(dfna_lengths)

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

                def _emit_line(
                    chrom: str, pos: int, ref_u: str, alt_u: str, ch: str
                ) -> None:
                    counts["records"] += 1
                    dosage = _decode_biallelic_dosage(ch, ref_u, alt_u)
                    if dosage is None:
                        counts["missing_genotype"] += 1
                        return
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

                def _parse_af_line(line: str) -> tuple[str, str, int, str, str] | None:
                    if not line or line.startswith("#"):
                        return None
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) < 3:
                        return None
                    chrom = parts[0]
                    c_bare = bare(chrom)
                    intervals = scope_by_bare.get(c_bare)
                    if not intervals:
                        return None
                    pos = int(parts[1])
                    if not any(lo <= pos <= hi for lo, hi in intervals):
                        return None
                    ref, _, alt = parts[2].partition(",")
                    ref_u, alt_u = ref.upper(), alt.upper()
                    if len(ref_u) != 1 or len(alt_u) != 1 or ref_u == alt_u:
                        return None
                    return chrom, c_bare, pos, ref_u, alt_u

                if reader.indexed:
                    cur_entry = None
                    cur_bare = ""
                    win_start = 0
                    win_end = 0
                    win_seq = ""

                    def _site_base(c_bare: str, pos: int) -> str | None:
                        nonlocal cur_entry, cur_bare, win_start, win_end, win_seq
                        if c_bare != cur_bare:
                            cur_bare = c_bare
                            resolved = match_chromosome_name(c_bare, dfna_names)
                            cur_entry = (
                                reader.main_contigs[resolved] if resolved else None
                            )
                            win_start = 0
                            win_end = 0
                            win_seq = ""
                        if cur_entry is None or pos < 1 or pos > cur_entry.length:
                            return None
                        if pos < win_start or pos > win_end:
                            win_start = pos
                            win_end = min(cur_entry.length, pos + _ROH_WINDOW - 1)
                            win_seq = reader.fetch_raw_slice(
                                cur_entry, win_start - 1, win_end
                            )
                        return win_seq[pos - win_start]

                    regs = (
                        [
                            f"{chromosome_name(c, prefixed=chr_prefix)}:{lo}-{hi}"
                            for c, lo, hi in scope_regions
                        ]
                        if af_indexed
                        else None
                    )
                    for raw_line in _iter_af_table_for_regions(af_table_path, regs):
                        parsed = _parse_af_line(raw_line)
                        if parsed is None:
                            continue
                        chrom, c_bare, pos, ref_u, alt_u = parsed
                        ch = _site_base(c_bare, pos)
                        if ch is not None:
                            _emit_line(chrom, pos, ref_u, alt_u, ch)
                else:
                    seq_map: dict[str, str] = {}
                    for header, seq, _ins in reader.iter_contigs():
                        c_bare = bare(header.name)
                        if c_bare in scope_by_bare:
                            seq_map[c_bare] = seq
                        if af_indexed and c_bare in scope_by_bare:
                            regs = [
                                f"{chromosome_name(c_bare, prefixed=chr_prefix)}:{lo}-{hi}"
                                for lo, hi in scope_by_bare[c_bare]
                            ]
                            for raw_line in _iter_af_table_for_regions(
                                af_table_path, regs
                            ):
                                parsed = _parse_af_line(raw_line)
                                if parsed is not None:
                                    chrom, _, pos, ref_u, alt_u = parsed
                                    if 1 <= pos <= len(seq):
                                        _emit_line(
                                            chrom, pos, ref_u, alt_u, seq[pos - 1]
                                        )
                            seq_map.pop(c_bare, None)
                    if not af_indexed and seq_map:
                        for raw_line in _iter_af_table_for_regions(af_table_path, None):
                            parsed = _parse_af_line(raw_line)
                            if parsed is None:
                                continue
                            chrom, c_bare, pos, ref_u, alt_u = parsed
                            contig_seq = seq_map.get(c_bare)
                            if contig_seq is not None and 1 <= pos <= len(contig_seq):
                                _emit_line(
                                    chrom, pos, ref_u, alt_u, contig_seq[pos - 1]
                                )
            finally:
                writer.close()
                rc = proc.wait()
        if rc != 0:
            tail = err_log.read_text(encoding="utf-8", errors="replace").strip()[-600:]
            raise WGSExtractError(f"bcftools failed writing ROH markers: {tail}")

    return markers_bcf, counts
