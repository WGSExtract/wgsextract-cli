"""Managed annotation and analysis dataset status."""

from os import fspath
from typing import Any

from wgsextract_cli.api._specs.data import DataStatusParams
from wgsextract_cli.api._specs.ref import RefStatusParams
from wgsextract_cli.commands.ref.library_status import (
    _vep_cache_status,
    build_ref_status,
)


def build_data_status(params: DataStatusParams) -> dict[str, Any]:
    """Build status for managed annotation and analysis datasets."""
    ref_params = RefStatusParams(
        ref=params.ref,
        input=params.input,
        annotation_vcf=params.annotation_vcf,
        inventory_only=params.inventory_only,
    )
    status = build_ref_status(ref_params)
    if params.vep_cache is not None:
        reflib = status["referenceLibrary"]["path"]
        status["vepCache"] = _vep_cache_status(fspath(params.vep_cache), reflib)
    return status
