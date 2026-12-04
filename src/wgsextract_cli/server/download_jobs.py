"""Classify dedicated public-data downloads, not analysis with a fetch option."""

from collections.abc import Mapping

_INSTALLERS = frozenset(
    {
        "example-genome/download",
        "ref/aadr",
        "ref/alphamissense",
        "ref/ancestry",
        "ref/cadd",
        "ref/clinvar",
        "ref/dbsnp",
        "ref/gene-map",
        "ref/gerp",
        "ref/gnomad-sv",
        "ref/imputation",
        "ref/library",
        "ref/pharmgkb",
        "ref/phylop",
        "ref/revel",
        "ref/somalier",
        "ref/spliceai",
        "vep/download",
    }
)
_OPT_IN_INSTALLERS = frozenset(
    {"ref/acmg-data", "ref/cytobands", "ref/gnomad", "ref/gtex", "ref/regulatory"}
)


def is_download(op: str, params: Mapping[str, object]) -> bool:
    if params.get("delete") or params.get("dry_run"):
        return False
    if op in _INSTALLERS:
        return True
    if op == "ref/test-genome":
        return params.get("install") is True
    if op == "ref/ybrowse":
        return not params.get("snapshot") and not params.get("grch37")
    if op == "ref/regulatory" and params.get("bed"):
        return False
    return op in _OPT_IN_INSTALLERS and params.get("download") is True
