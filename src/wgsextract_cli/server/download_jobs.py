"""Classify explicit public-data downloads, not analysis with a fetch option."""

from collections.abc import Mapping

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs._ref_library import _InLibrary
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.api._specs.library import LibraryExamplesParams
from wgsextract_cli.api._specs.ref import mygenomes_library_for

_INSTALLERS = frozenset({"ref/get"})


def is_download(op: str, params: Mapping[str, object]) -> bool:
    if params.get("delete") or params.get("dry_run"):
        return False
    if op in _INSTALLERS:
        return True
    if op == "data/get":
        dataset = params.get("dataset")
        if dataset == "ybrowse":
            return not params.get("snapshot") and not params.get("grch37")
        if dataset == "regulatory" and params.get("bed"):
            return False
        if dataset == "microarray-targets":
            return False
        return True
    if op == "library/examples":
        if params.get("test_genome") is True:
            return params.get("install") is True
        return params.get("download") is True
    return False


def bind_destination(params: Params) -> dict[str, str]:
    """Keep resource writers and their folder locks on the same destination."""
    if isinstance(params, DataGetParams) and params.dataset == "vep":
        return {
            "vep_cache": str(params.cache_root()),
            "engine": params.resolved_engine().name,
        }
    if (
        isinstance(params, (DataCheckParams, DataRemoveParams))
        and params.dataset == "vep"
    ):
        return {"vep_cache": str(params.cache_root())}
    if isinstance(params, LibraryExamplesParams) and (
        params.download or params.install or params.delete
    ):
        return {
            "mygenomes_library": str(mygenomes_library_for(params.mygenomes_library))
        }
    if isinstance(params, _InLibrary):
        # An explicit FASTA may also select the build for some installers.
        return {"ref": str(params.ref or params.library())}
    return {}
