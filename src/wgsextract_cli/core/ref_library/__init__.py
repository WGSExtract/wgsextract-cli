"""Reference library helpers.

``catalog`` and ``downloads`` manage available genomes and transfers.
``ncount`` writes FASTA N-run sidecars; ``needs`` finds missing command resources.
``lookup`` scopes htslib reference discovery to local-only locations.
``models`` identifies assemblies from headers; ``assets`` discovers local
FASTA/annotation resources; ``processing`` installs and indexes reference data;
``resolver`` combines library roots, signatures and build-specific resources.
Retained ``core.reference_processing`` and ``core.reference_resolver``
interfaces re-export the same objects.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

__all__ = ["download_file", "get_available_genomes"]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "catalog": (".catalog", None),
    "downloads": (".downloads", None),
    "download_file": (".downloads", "download_file"),
    "get_available_genomes": (".catalog", "get_available_genomes"),
}

if TYPE_CHECKING:
    from . import catalog as catalog
    from . import downloads as downloads
    from .catalog import get_available_genomes
    from .downloads import download_file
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
