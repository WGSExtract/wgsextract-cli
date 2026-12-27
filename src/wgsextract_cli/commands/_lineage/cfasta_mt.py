"""Consensus FASTA (``.cfa``) extraction for ``lineage mt``."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.command_messages.lineage import SYSTEM_MESSAGES
from wgsextract_cli.core.file_probes import optional_probe
from wgsextract_cli.core.online_only import indexed_fasta_read
from wgsextract_cli.core.raw._io import InsertionContig, write_wrapped_sequence
from wgsextract_cli.core.raw.consensus_codes import (
    CONSENSUS_FASTA_FORMAT_VERSION,
    format_insertion_header,
    format_ref_header,
)
from wgsextract_cli.core.raw.fasta_to_gvcf import consensus_fasta_to_gvcf
from wgsextract_cli.core.raw.reader import ConsensusFastaReader
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM,
    CHM13_CHRM_MD5,
    RCRS_MD5,
    fasta_mito,
    mito_origin,
    pinned_sequences,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError, run_command

from .chm13 import map_to_rcrs


class CfastaMt(NamedTuple):
    """chrM read from a consensus FASTA: rCRS variants for Haplogrep, whether
    they were mapped from CHM13v2.0's chrM, the consensus's own coordinates
    ("rCRS", CHM13_CHRM or None) and, in those, every call as a gVCF."""

    variants: str
    mapped: bool
    origin: str | None
    all_sites: Path


def cfasta_mt_vcf(
    cfa_path: str, ref_arg: Path | None, tmp: Path, temp_vcf: str
) -> CfastaMt:
    """Extract chrM from a ``.cfa`` into a normalized rCRS VCF for Haplogrep 3."""
    chr_m: str | None = None
    mt_seq = ""
    mt_md5: str | None = None
    mt_ins: dict[int, InsertionContig] = {}
    sample_name = ""
    with ConsensusFastaReader(cfa_path) as reader:
        sample_name = reader.sample
        if reader.indexed:
            chr_m = reader.resolve_contig("MT")
            if chr_m is not None:
                entry = reader.main_contigs[chr_m]
                mt_header = reader.fetch_header_for_entry(entry)
                mt_md5 = (mt_header.modifiers.get("M5") or "").lower() or None
                mt_region = reader.fetch_region(
                    chr_m, 1, entry.length, include_insertions=True
                )
                mt_seq = mt_region.sequence
                mt_ins = mt_region.insertions
        else:
            for header, seq, ins in reader.iter_contigs():
                if match_chromosome_name("MT", [header.name]):
                    chr_m = header.name
                    mt_md5 = (header.modifiers.get("M5") or "").lower() or None
                    mt_seq = seq
                    mt_ins = ins
                    break
    if chr_m is None:
        raise WGSExtractError(f"{cfa_path} has no mitochondrial contig (chrM/MT).")
    if len(mt_seq) != 16569:
        if len(mt_seq) == 16571:
            raise WGSExtractError(SYSTEM_MESSAGES["YorubaWarning"])
        raise WGSExtractError(
            f"{chr_m} is {len(mt_seq)} bp, not the 16569 bp rCRS that Haplogrep's "
            "positions refer to."
        )

    rcrs_seq, chm13_seq = pinned_sequences()
    origin = {CHM13_CHRM_MD5: CHM13_CHRM, RCRS_MD5: "rCRS"}.get(mt_md5 or "")
    ref_mt: str | None = None
    if ref_arg is not None and ref_arg.is_file():
        with indexed_fasta_read(ref_arg):
            # An rCRS header already identifies the coordinate system. Ordinary
            # gzip FASTAs cannot be read by faidx, so retain that evidence.
            from wgsextract_cli.core.bgzf import is_bgzf

            if (
                origin == "rCRS"
                and ref_arg.suffix.lower() == ".gz"
                and not is_bgzf(str(ref_arg))
            ):
                ref_mt = optional_probe(fasta_mito, str(ref_arg), chr_m)
            else:
                ref_mt = fasta_mito(str(ref_arg), chr_m)
        called_on = mito_origin(ref_mt) if ref_mt else None
        if origin and origin != called_on and (called_on or origin == CHM13_CHRM):
            actual = f"is {called_on}" if called_on else "isn't"
            raise WGSExtractError(
                f"{chr_m} is {origin} in the cFASTA header, but the reference's "
                f"({ref_arg}) {actual}. Pass the matching reference with --ref."
            )
        origin = called_on or origin
    if origin is None:
        upper = mt_seq.upper()
        called_pos = [i for i, b in enumerate(upper) if b in ("A", "C", "G", "T")]
        if len(called_pos) >= 100:
            rcrs_frac = sum(upper[i] == rcrs_seq[i] for i in called_pos) / len(
                called_pos
            )
            chm13_frac = sum(upper[i] == chm13_seq[i] for i in called_pos) / len(
                called_pos
            )
            if rcrs_frac >= 0.85 and chm13_frac < 0.6:
                origin = "rCRS"
            elif chm13_frac >= 0.85 and rcrs_frac < 0.6:
                origin = CHM13_CHRM
    if origin not in (None, "rCRS", CHM13_CHRM):
        raise WGSExtractError(
            f"{chr_m} is {origin}, not the rCRS: its positions aren't the ones "
            "Haplogrep classifies, so the haplogroup would be wrong."
        )
    if origin is None:
        warn(
            "mt_reference_unconfirmed",
            f"{chr_m} isn't confirmed as the rCRS whose positions Haplogrep "
            "classifies; check that it was called against an rCRS chrM (such "
            "as hg38's or hs37d5's), or the haplogroup may be wrong.",
        )

    mt_ref_seq = (
        chm13_seq
        if origin == CHM13_CHRM
        else (
            ref_mt.upper()
            if origin is None and ref_mt and len(ref_mt) == 16569
            else rcrs_seq
        )
    )
    mt_ref_fa = tmp / "mt_ref.fa"
    mt_ref_fa.write_text(f">{chr_m}\n{mt_ref_seq}\n", encoding="utf-8", newline="\n")
    run_command(["samtools", "faidx", str(mt_ref_fa)], capture_output=True)

    # Materialize only chrM (+ its anchored insertions) so consensus_fasta_to_gvcf
    # never rescans the nuclear chromosomes or emits contigs_skipped warnings.
    mt_only_cfa = tmp / "mt_only.cfa"
    with mt_only_cfa.open("w", encoding="utf-8", newline="\n") as mt_fh:
        mt_fh.write(
            format_ref_header(
                chr_m,
                len(mt_seq),
                mt_md5 or "",
                metadata={
                    "format": CONSENSUS_FASTA_FORMAT_VERSION,
                    "name": sample_name,
                },
            )
            + "\n"
        )
        write_wrapped_sequence(mt_fh, mt_seq)
        for pos1, ic in sorted(mt_ins.items()):
            mt_fh.write(
                format_insertion_header(
                    chr_m,
                    pos1,
                    len(ic.seq),
                    alleles=ic.alleles,
                    anchor_alleles=ic.anchor_alleles,
                )
                + "\n"
            )
            write_wrapped_sequence(mt_fh, ic.seq)

    raw_gvcf = tmp / "mtdna_raw.g.vcf"
    with raw_gvcf.open("w", encoding="utf-8", newline="\n") as out_stream:
        consensus_fasta_to_gvcf(
            str(mt_only_cfa),
            str(mt_ref_fa),
            out_stream,
            region=chr_m,
            verify_md5=False,
        )

    if origin == CHM13_CHRM:
        logging.info(f"{chr_m} is {CHM13_CHRM}: mapping its calls onto the rCRS.")
        run_command(["bcftools", "view", "-Oz", "-o", temp_vcf, str(raw_gvcf)])
        mapped_vcf = str(tmp / "mtdna.rcrs.vcf.gz")
        map_to_rcrs(temp_vcf, chr_m, mapped_vcf)
        return CfastaMt(mapped_vcf, True, origin, raw_gvcf)

    variants_vcf = tmp / "mtdna_variants.vcf"
    with (
        raw_gvcf.open(encoding="utf-8") as src,
        variants_vcf.open("w", encoding="utf-8", newline="\n") as dst,
    ):
        for line in src:
            if line.startswith("#"):
                dst.write(line)
                continue
            cols = line.rstrip("\n").split("\t")
            alts = [a for a in cols[4].split(",") if a != "<NON_REF>"]
            if not alts:
                continue
            cols[4] = ",".join(alts)
            dst.write("\t".join(cols) + "\n")
    run_command(
        [
            "bcftools",
            "norm",
            "-f",
            str(mt_ref_fa),
            "-Oz",
            "-o",
            temp_vcf,
            str(variants_vcf),
        ],
        capture_output=True,
    )
    return CfastaMt(temp_vcf, False, origin, raw_gvcf)
