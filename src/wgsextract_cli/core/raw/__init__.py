"""Consensus FASTA format (RAW category) and gVCF transformers."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__all__ = [
    "CFASTA_SUFFIXES",
    "CONSENSUS_FASTA_FORMAT_VERSION",
    "ConsensusFastaReader",
    "FaiEntry",
    "FastaToGvcfStats",
    "GvcfToFastaStats",
    "GvcfToHfastaStats",
    "HAPLOID_FASTA_FORMAT_VERSION",
    "HFASTA_SUFFIXES",
    "RegionSlice",
    "SiteCall",
    "HAPLOID_FASTA_FORMAT_VERSION",
    "decode_consensus_base",
    "cfasta_to_haploid_fasta",
    "consensus_fasta_to_gvcf",
    "encode_consensus_pair",
    "encode_insertion_pair",
    "format_insertion_header",
    "format_ref_header",
    "gvcf_to_consensus_fasta",
    "gvcf_to_haploid_fasta",
    "infer_cfasta_build",
    "is_consensus_fasta_path",
    "is_cfasta_file",
    "is_cfasta_header",
    "is_cfasta_path",
    "is_hfasta_file",
    "is_hfasta_header",
    "is_hfasta_path",
    "parse_fasta_header",
]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "CONSENSUS_FASTA_FORMAT_VERSION": (
        ".consensus_codes",
        "CONSENSUS_FASTA_FORMAT_VERSION",
    ),
    "HAPLOID_FASTA_FORMAT_VERSION": (
        ".consensus_codes",
        "HAPLOID_FASTA_FORMAT_VERSION",
    ),
    "decode_consensus_base": (".consensus_codes", "decode_consensus_base"),
    "encode_consensus_pair": (".consensus_codes", "encode_consensus_pair"),
    "encode_insertion_pair": (".consensus_codes", "encode_insertion_pair"),
    "format_insertion_header": (".consensus_codes", "format_insertion_header"),
    "format_ref_header": (".consensus_codes", "format_ref_header"),
    "parse_fasta_header": (".consensus_codes", "parse_fasta_header"),
    "FastaToGvcfStats": (".fasta_to_gvcf", "FastaToGvcfStats"),
    "consensus_fasta_to_gvcf": (".fasta_to_gvcf", "consensus_fasta_to_gvcf"),
    "GvcfToFastaStats": (".gvcf_to_fasta", "GvcfToFastaStats"),
    "gvcf_to_consensus_fasta": (".gvcf_to_fasta", "gvcf_to_consensus_fasta"),
    "GvcfToHfastaStats": (".gvcf_to_hfasta", "GvcfToHfastaStats"),
    "cfasta_to_haploid_fasta": (".gvcf_to_hfasta", "dfasta_to_haploid_fasta"),
    "gvcf_to_haploid_fasta": (".gvcf_to_hfasta", "gvcf_to_haploid_fasta"),
    "CFASTA_SUFFIXES": (".reader", "CFASTA_SUFFIXES"),
    "HFASTA_SUFFIXES": (".reader", "HFASTA_SUFFIXES"),
    "ConsensusFastaReader": (".reader", "ConsensusFastaReader"),
    "FaiEntry": (".reader", "FaiEntry"),
    "RegionSlice": (".reader", "RegionSlice"),
    "SiteCall": (".reader", "SiteCall"),
    "infer_cfasta_build": (".reader", "infer_cfasta_build"),
    "is_consensus_fasta_path": (".reader", "is_consensus_fasta_path"),
    "is_cfasta_file": (".reader", "is_cfasta_file"),
    "is_cfasta_header": (".reader", "is_cfasta_header"),
    "is_cfasta_path": (".reader", "is_cfasta_path"),
    "is_hfasta_file": (".reader", "is_hfasta_file"),
    "is_hfasta_header": (".reader", "is_hfasta_header"),
    "is_hfasta_path": (".reader", "is_hfasta_path"),
}

if TYPE_CHECKING:
    from .consensus_codes import (
        CONSENSUS_FASTA_FORMAT_VERSION as CONSENSUS_FASTA_FORMAT_VERSION,
    )
    from .consensus_codes import (
        HAPLOID_FASTA_FORMAT_VERSION as HAPLOID_FASTA_FORMAT_VERSION,
    )
    from .consensus_codes import (
        decode_consensus_base as decode_consensus_base,
    )
    from .consensus_codes import (
        encode_consensus_pair as encode_consensus_pair,
    )
    from .consensus_codes import (
        encode_insertion_pair as encode_insertion_pair,
    )
    from .consensus_codes import (
        format_insertion_header as format_insertion_header,
    )
    from .consensus_codes import (
        format_ref_header as format_ref_header,
    )
    from .consensus_codes import (
        parse_fasta_header as parse_fasta_header,
    )
    from .fasta_to_gvcf import (
        FastaToGvcfStats as FastaToGvcfStats,
    )
    from .fasta_to_gvcf import (
        consensus_fasta_to_gvcf as consensus_fasta_to_gvcf,
    )
    from .gvcf_to_fasta import (
        GvcfToFastaStats as GvcfToFastaStats,
    )
    from .gvcf_to_fasta import (
        gvcf_to_consensus_fasta as gvcf_to_consensus_fasta,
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
        CFASTA_SUFFIXES as CFASTA_SUFFIXES,
    )
    from .reader import (
        HFASTA_SUFFIXES as HFASTA_SUFFIXES,
    )
    from .reader import (
        ConsensusFastaReader as ConsensusFastaReader,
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
        infer_cfasta_build as infer_cfasta_build,
    )
    from .reader import (
        is_consensus_fasta_path as is_consensus_fasta_path,
    )
    from .reader import (
        is_cfasta_file as is_cfasta_file,
    )
    from .reader import (
        is_cfasta_header as is_cfasta_header,
    )
    from .reader import (
        is_cfasta_path as is_cfasta_path,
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
