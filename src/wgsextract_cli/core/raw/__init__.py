"""Diploid consensus FASTA format (RAW category) and gVCF transformers."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__all__ = [
    "DFASTA_SUFFIXES",
    "DIPLOID_FASTA_FORMAT_VERSION",
    "DiploidFastaReader",
    "FaiEntry",
    "FastaToGvcfStats",
    "GvcfToFastaStats",
    "GvcfToHfastaStats",
    "HAPLOID_FASTA_FORMAT_VERSION",
    "HFASTA_SUFFIXES",
    "RegionSlice",
    "SiteCall",
    "decode_diploid_base",
    "dfasta_to_haploid_fasta",
    "diploid_fasta_to_gvcf",
    "encode_diploid_pair",
    "encode_insertion_pair",
    "format_insertion_header",
    "format_ref_header",
    "gvcf_to_diploid_fasta",
    "gvcf_to_haploid_fasta",
    "infer_dfasta_build",
    "is_consensus_fasta_path",
    "is_dfasta_file",
    "is_dfasta_header",
    "is_dfasta_path",
    "is_hfasta_file",
    "is_hfasta_header",
    "is_hfasta_path",
    "parse_fasta_header",
]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "DIPLOID_FASTA_FORMAT_VERSION": (
        ".diploid_codes",
        "DIPLOID_FASTA_FORMAT_VERSION",
    ),
    "HAPLOID_FASTA_FORMAT_VERSION": (
        ".diploid_codes",
        "HAPLOID_FASTA_FORMAT_VERSION",
    ),
    "decode_diploid_base": (".diploid_codes", "decode_diploid_base"),
    "encode_diploid_pair": (".diploid_codes", "encode_diploid_pair"),
    "encode_insertion_pair": (".diploid_codes", "encode_insertion_pair"),
    "format_insertion_header": (".diploid_codes", "format_insertion_header"),
    "format_ref_header": (".diploid_codes", "format_ref_header"),
    "parse_fasta_header": (".diploid_codes", "parse_fasta_header"),
    "FastaToGvcfStats": (".fasta_to_gvcf", "FastaToGvcfStats"),
    "diploid_fasta_to_gvcf": (".fasta_to_gvcf", "diploid_fasta_to_gvcf"),
    "GvcfToFastaStats": (".gvcf_to_fasta", "GvcfToFastaStats"),
    "gvcf_to_diploid_fasta": (".gvcf_to_fasta", "gvcf_to_diploid_fasta"),
    "GvcfToHfastaStats": (".gvcf_to_hfasta", "GvcfToHfastaStats"),
    "dfasta_to_haploid_fasta": (".gvcf_to_hfasta", "dfasta_to_haploid_fasta"),
    "gvcf_to_haploid_fasta": (".gvcf_to_hfasta", "gvcf_to_haploid_fasta"),
    "DFASTA_SUFFIXES": (".reader", "DFASTA_SUFFIXES"),
    "HFASTA_SUFFIXES": (".reader", "HFASTA_SUFFIXES"),
    "DiploidFastaReader": (".reader", "DiploidFastaReader"),
    "FaiEntry": (".reader", "FaiEntry"),
    "RegionSlice": (".reader", "RegionSlice"),
    "SiteCall": (".reader", "SiteCall"),
    "infer_dfasta_build": (".reader", "infer_dfasta_build"),
    "is_consensus_fasta_path": (".reader", "is_consensus_fasta_path"),
    "is_dfasta_file": (".reader", "is_dfasta_file"),
    "is_dfasta_header": (".reader", "is_dfasta_header"),
    "is_dfasta_path": (".reader", "is_dfasta_path"),
    "is_hfasta_file": (".reader", "is_hfasta_file"),
    "is_hfasta_header": (".reader", "is_hfasta_header"),
    "is_hfasta_path": (".reader", "is_hfasta_path"),
}

if TYPE_CHECKING:
    from .diploid_codes import (
        DIPLOID_FASTA_FORMAT_VERSION as DIPLOID_FASTA_FORMAT_VERSION,
    )
    from .diploid_codes import (
        HAPLOID_FASTA_FORMAT_VERSION as HAPLOID_FASTA_FORMAT_VERSION,
    )
    from .diploid_codes import (
        decode_diploid_base as decode_diploid_base,
    )
    from .diploid_codes import (
        encode_diploid_pair as encode_diploid_pair,
    )
    from .diploid_codes import (
        encode_insertion_pair as encode_insertion_pair,
    )
    from .diploid_codes import (
        format_insertion_header as format_insertion_header,
    )
    from .diploid_codes import (
        format_ref_header as format_ref_header,
    )
    from .diploid_codes import (
        parse_fasta_header as parse_fasta_header,
    )
    from .fasta_to_gvcf import (
        FastaToGvcfStats as FastaToGvcfStats,
    )
    from .fasta_to_gvcf import (
        diploid_fasta_to_gvcf as diploid_fasta_to_gvcf,
    )
    from .gvcf_to_fasta import (
        GvcfToFastaStats as GvcfToFastaStats,
    )
    from .gvcf_to_fasta import (
        gvcf_to_diploid_fasta as gvcf_to_diploid_fasta,
    )
    from .gvcf_to_hfasta import (
        GvcfToHfastaStats as GvcfToHfastaStats,
    )
    from .gvcf_to_hfasta import (
        dfasta_to_haploid_fasta as dfasta_to_haploid_fasta,
    )
    from .gvcf_to_hfasta import (
        gvcf_to_haploid_fasta as gvcf_to_haploid_fasta,
    )
    from .reader import (
        DFASTA_SUFFIXES as DFASTA_SUFFIXES,
    )
    from .reader import (
        HFASTA_SUFFIXES as HFASTA_SUFFIXES,
    )
    from .reader import (
        DiploidFastaReader as DiploidFastaReader,
    )
    from .reader import (
        FaiEntry as FaiEntry,
    )
    from .reader import (
        RegionSlice as RegionSlice,
    )
    from .reader import (
        SiteCall as SiteCall,
    )
    from .reader import (
        infer_dfasta_build as infer_dfasta_build,
    )
    from .reader import (
        is_consensus_fasta_path as is_consensus_fasta_path,
    )
    from .reader import (
        is_dfasta_file as is_dfasta_file,
    )
    from .reader import (
        is_dfasta_header as is_dfasta_header,
    )
    from .reader import (
        is_dfasta_path as is_dfasta_path,
    )
    from .reader import (
        is_hfasta_file as is_hfasta_file,
    )
    from .reader import (
        is_hfasta_header as is_hfasta_header,
    )
    from .reader import (
        is_hfasta_path as is_hfasta_path,
    )
else:

    def __getattr__(name: str) -> Any:
        target = _LAZY_EXPORTS.get(name)
        if target is not None:
            module_name, attr_name = target
            module = import_module(module_name, __package__)
            return module if attr_name is None else getattr(module, attr_name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(globals().keys() | set(__all__) | set(_LAZY_EXPORTS))
