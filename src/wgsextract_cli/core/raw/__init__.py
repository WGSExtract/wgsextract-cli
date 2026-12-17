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
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "DIPLOID_FASTA_FORMAT_VERSION": (
        ".diploid_codes",
        "DIPLOID_FASTA_FORMAT_VERSION",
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
    "DFASTA_SUFFIXES": (".reader", "DFASTA_SUFFIXES"),
    "DiploidFastaReader": (".reader", "DiploidFastaReader"),
    "FaiEntry": (".reader", "FaiEntry"),
    "RegionSlice": (".reader", "RegionSlice"),
    "SiteCall": (".reader", "SiteCall"),
    "infer_dfasta_build": (".reader", "infer_dfasta_build"),
    "is_dfasta_file": (".reader", "is_dfasta_file"),
    "is_dfasta_header": (".reader", "is_dfasta_header"),
    "is_dfasta_path": (".reader", "is_dfasta_path"),
}

if TYPE_CHECKING:
    from .diploid_codes import (
        DIPLOID_FASTA_FORMAT_VERSION as DIPLOID_FASTA_FORMAT_VERSION,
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
    from .reader import (
        DFASTA_SUFFIXES as DFASTA_SUFFIXES,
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
        is_dfasta_file as is_dfasta_file,
    )
    from .reader import (
        is_dfasta_header as is_dfasta_header,
    )
    from .reader import (
        is_dfasta_path as is_dfasta_path,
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
