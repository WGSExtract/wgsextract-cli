"""Diploid consensus FASTA format (RAW category) and gVCF transformers."""

from __future__ import annotations

from .diploid_codes import (
    DIPLOID_FASTA_FORMAT_VERSION,
    decode_diploid_base,
    encode_diploid_pair,
    encode_insertion_pair,
    format_insertion_header,
    format_ref_header,
    parse_fasta_header,
)
from .fasta_to_gvcf import FastaToGvcfStats, diploid_fasta_to_gvcf
from .gvcf_to_fasta import GvcfToFastaStats, gvcf_to_diploid_fasta
from .reader import (
    DFASTA_SUFFIXES,
    DiploidFastaReader,
    FaiEntry,
    RegionSlice,
    SiteCall,
    infer_dfasta_build,
    is_dfasta_file,
    is_dfasta_header,
    is_dfasta_path,
)

__all__ = [
    "DFASTA_SUFFIXES",
    "DIPLOID_FASTA_FORMAT_VERSION",
    "DiploidFastaReader",
    "FaiEntry",
    "FastaToGvcfStats",
    "GvcfToFastaStats",
    "RegionSlice",
    "SiteCall",
    "decode_diploid_base",
    "diploid_fasta_to_gvcf",
    "encode_diploid_pair",
    "encode_insertion_pair",
    "format_insertion_header",
    "format_ref_header",
    "gvcf_to_diploid_fasta",
    "infer_dfasta_build",
    "is_dfasta_file",
    "is_dfasta_header",
    "is_dfasta_path",
    "parse_fasta_header",
]
