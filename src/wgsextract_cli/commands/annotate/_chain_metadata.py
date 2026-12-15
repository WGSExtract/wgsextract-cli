"""Pure annotation-chain readiness and dataset metadata, decoupled from CLI dispatch."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TypeVar, cast

from wgsextract_cli.core import regulatory_data
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.vep_engines import VepEngine, configured_engine
from wgsextract_cli.policy import (
    configured_use_type,
    format_use_type_refusal,
    use_restriction,
)

# annotation -> ReferenceLibrary attribute holding its data
_STEP_DATA_ATTRS: dict[str, str] = {
    "clinvar": "clinvar_vcf",
    "revel": "revel_file",
    "phylop": "phylop_file",
    "cadd": "cadd_file",
    "gerp": "gerp_file",
    "gnomad": "gnomad_vcf",
    "spliceai": "spliceai_vcf",
    "alphamissense": "alphamissense_vcf",
    "pharmgkb": "pharmgkb_vcf",
    "regulatory": "regulatory_file",
}


_T = TypeVar("_T")


def _chain_attr(name: str, default: _T) -> _T:
    """Honor monkeypatches applied to ``commands.annotate.chain`` when loaded."""
    chain = sys.modules.get("wgsextract_cli.commands.annotate.chain")
    if chain is not None and hasattr(chain, name):
        return cast(_T, getattr(chain, name))
    return default


def vep_step_engine(lib: ReferenceLibrary) -> VepEngine:
    """The engine the VEP step's `annotate vep` will use with this library's cache."""
    engine_fn = _chain_attr("configured_engine", configured_engine)
    return engine_fn([Path(lib.vep_cache)] if lib.vep_cache else [])


def dataset(ann: str, lib: ReferenceLibrary) -> str | None:
    """The reference data an annotation step reads: a file, or VEP's cache
    directory; None when it isn't installed."""
    # chain-annotate is meant to run offline, so VEP also needs its cache: the
    # configured engine's (vep-rs keeps its own in the cache's vep-rs folder).
    if ann == "vep":
        if not lib.vep_cache:
            return None
        vep_engine_fn = _chain_attr("vep_step_engine", vep_step_engine)
        cache = vep_engine_fn(lib).cache_root(Path(lib.vep_cache))
        return str(cache) if cache.is_dir() else None
    attribute = "gtex_file" if ann == "gtex" else _STEP_DATA_ATTRS[ann]
    return getattr(lib, attribute, None) or None


def skip_reason(ann: str, lib: ReferenceLibrary) -> str | None:
    """Why an annotation step can't run here, or None if it can."""
    use_restriction_fn = _chain_attr("use_restriction", use_restriction)
    restriction = use_restriction_fn(ann)
    if restriction is not None:
        configured_use_fn = _chain_attr("configured_use_type", configured_use_type)
        active = configured_use_fn()
        if restriction.decision_for(active) == "disallowed":
            format_refusal = _chain_attr(
                "format_use_type_refusal", format_use_type_refusal
            )
            return format_refusal(restriction, active, label=ann)
    tool = "bcftools"
    if ann == "vep":
        vep_engine_fn = _chain_attr("vep_step_engine", vep_step_engine)
        tool = "vep-rs" if vep_engine_fn(lib).name == "vep-rs" else "vep"
    tool_path_fn = _chain_attr("get_tool_path", get_tool_path)
    if not tool_path_fn(tool):
        return f"{tool} is not installed."
    dataset_fn = _chain_attr("dataset", dataset)
    if not dataset_fn(ann, lib):
        if ann == "regulatory":
            reg_mod = _chain_attr("regulatory_data", regulatory_data)
            return str(reg_mod.missing(reg_mod.path(lib.root)))
        return (
            "required reference data not found. "
            f"Run 'wgsextract ref {ann}' to download."
        )
    if ann == "clinvar" and not getattr(lib, "fasta", None):
        return "matching reference FASTA not found; pass --ref with an indexed FASTA."
    return None
