"""Consensus FASTA (``.cfa``) chrY extraction for ``lineage y-private``."""

from __future__ import annotations

import hashlib
from pathlib import Path

from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.raw._io import resolve_ref_for_cfa, sanitize_vcf_sample
from wgsextract_cli.core.raw.consensus_codes import INSERTION_FLAG_LOWER
from wgsextract_cli.core.raw.reader import ConsensusFastaReader
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.y_contigs import primary_y

_BASES = frozenset("ACGT")


def resolve_cfasta_y_reference(
    lib_fasta: str | None, ref_arg: Path | None, cfa_path: str
) -> str | None:
    """Resolve explicit or library reference FASTA, falling back to ``[reference=...]``."""
    return lib_fasta or resolve_ref_for_cfa(ref_arg, cfa_path)


def _resolve_y_contig(
    names: list[str], target: str, reader: ConsensusFastaReader | None = None
) -> str | None:
    if reader is not None and reader.indexed:
        if hit := reader.resolve_contig(target):
            return hit
    return target if target in names else primary_y(names)


def ensure_cfasta_reference_indexes(ref_path: str) -> None:
    """Build missing indexes before checking or reading the reference."""
    ref_p = Path(ref_path)
    if not Path(f"{ref_p}.fai").is_file() or (
        ref_p.name.lower().endswith((".gz", ".bgz"))
        and not Path(f"{ref_p}.gzi").is_file()
    ):
        with reference_read(ref_p):
            build_fasta_indexes(ref_p)


def select_cfasta_y_calls(
    cfa_path: str,
    ref_path: str,
    chr_y: str,
    intervals: list[tuple[int, int]],
    out: Path,
) -> None:
    """Emit haploid chrY SNVs inside ``intervals`` from a ``.cfa`` against ``ref_path``."""
    ensure_cfasta_reference_indexes(ref_path)
    ref_p = Path(ref_path)

    with (
        ConsensusFastaReader(cfa_path) as cfa_reader,
        ConsensusFastaReader(ref_p, reference=True) as ref_reader,
    ):
        sample_name = sanitize_vcf_sample(cfa_reader.sample)
        ref_y = _resolve_y_contig(list(ref_reader.main_contigs), chr_y, ref_reader)
        if ref_y is None:
            raise WGSExtractError(
                f"The reference FASTA has no contig matching {chr_y}."
            )
        ref_entry = ref_reader.main_contigs[ref_y]
        cfa_seq_full: str | None = None
        if cfa_reader.indexed:
            cfa_y = _resolve_y_contig(list(cfa_reader.main_contigs), chr_y, cfa_reader)
            if cfa_y is None:
                raise WGSExtractError(f"{cfa_path} has no contig matching {chr_y}.")
            cfa_entry = cfa_reader.main_contigs[cfa_y]
            header = cfa_reader.fetch_header_for_entry(cfa_entry)
            contig_len = cfa_entry.length
        else:
            for header, seq, _ins in cfa_reader.iter_contigs():
                if _resolve_y_contig([header.name], chr_y) is not None:
                    cfa_seq_full = seq
                    break
            if cfa_seq_full is None:
                raise WGSExtractError(f"{cfa_path} has no contig matching {chr_y}.")
            cfa_entry = None
            contig_len = len(cfa_seq_full)

        if declared := header.modifiers.get("M5"):
            digest = hashlib.md5()
            chunk = 1 << 20
            for start in range(0, ref_entry.length, chunk):
                end = min(start + chunk, ref_entry.length)
                bases = ref_reader.fetch_raw_slice(ref_entry, start, end)
                digest.update(bases.upper().encode("ascii"))
            if digest.hexdigest() != declared.lower():
                raise WGSExtractError(
                    f"The reference sequence for {ref_y} does not match the cFASTA "
                    f"M5={declared}. Pass the matching reference with --ref."
                )

        with out.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write("##fileformat=VCFv4.2\n")
            stream.write(f"##contig=<ID={chr_y},length={contig_len}>\n")
            stream.write(
                '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            )
            stream.write(
                f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample_name}\n"
            )
            limit = min(contig_len, ref_entry.length)
            for start0, end0 in intervals:
                lo = max(0, start0)
                hi = min(limit, end0)
                if lo >= hi:
                    continue
                if cfa_entry is not None:
                    d_slice = cfa_reader.fetch_raw_slice(cfa_entry, lo, hi)
                else:
                    assert cfa_seq_full is not None
                    d_slice = cfa_seq_full[lo:hi]
                r_slice = ref_reader.fetch_raw_slice(ref_entry, lo, hi).upper()
                for offset, (ch, ref_b) in enumerate(
                    zip(d_slice, r_slice, strict=True)
                ):
                    if (
                        ch in INSERTION_FLAG_LOWER
                        or ch not in _BASES
                        or ref_b not in _BASES
                        or ch == ref_b
                    ):
                        continue
                    stream.write(
                        f"{chr_y}\t{lo + offset + 1}\t.\t{ref_b}\t{ch}\t.\tPASS\t.\tGT\t1\n"
                    )
