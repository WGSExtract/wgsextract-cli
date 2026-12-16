"""Classify explicit public-data downloads, not analysis with a fetch option."""

from collections.abc import Mapping

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_genomes import mygenomes_library_for
from wgsextract_cli.api._ref_library import _InLibrary
from wgsextract_cli.api._specs.library import LibraryExamplesParams
from wgsextract_cli.api._specs.vep import VepDeleteParams, VepDownloadParams

_INSTALLERS = frozenset(
    {
        "ref/aadr",
        "ref/alphamissense",
        "ref/ancestry",
        "ref/bootstrap",
        "ref/cadd",
        "ref/clinvar",
        "ref/dbsnp",
        "ref/gene-map",
        "ref/gerp",
        "ref/gnomad-sv",
        "ref/haplogrep",
        "ref/imputation",
        "ref/library",
        "ref/pharmgkb",
        "ref/phylop",
        "ref/revel",
        "ref/somalier",
        "ref/spliceai",
        "ref/yleaf",
        "vep/download",
    }
)
_OPT_IN_INSTALLERS = frozenset(
    {
        "ref/acmg-data",
        "ref/cytobands",
        "ref/gnomad",
        "ref/gtex",
        "ref/regulatory",
    }
)


def is_download(op: str, params: Mapping[str, object]) -> bool:
    if params.get("delete") or params.get("dry_run"):
        return False
    if op in _INSTALLERS:
        return True
    if op == "library/examples":
        if params.get("test_genome") is True:
            return params.get("install") is True
        return params.get("download") is True
    if op == "ref/ybrowse":
        return not params.get("snapshot") and not params.get("grch37")
    if op == "ref/regulatory" and params.get("bed"):
        return False
    return op in _OPT_IN_INSTALLERS and params.get("download") is True


def bind_destination(params: Params) -> dict[str, str]:
    """Keep resource writers and their folder locks on the same destination."""
    if isinstance(params, VepDownloadParams):
        return {
            "vep_cache": str(params.cache_root()),
            "engine": params.resolved_engine().name,
        }
    if isinstance(params, VepDeleteParams):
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
