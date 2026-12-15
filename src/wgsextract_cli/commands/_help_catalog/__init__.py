"""Examples and outputs for every runnable command (the help contract).

Each command's ``--help`` ends with these, ``wgsextract help <command> --json``
and the published command reference display them. The help tests check that
every runnable command has an entry and that every example parses.

``outputs`` names the files a command writes, which go to the output
directory (--outdir, the configured outdir or the --genome folder) unless the
text says otherwise. A run that registers outputs also writes one
``.manifest.json`` beside its main output; that isn't repeated here.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, Any


@dataclass(frozen=True)
class CommandHelp:
    examples: tuple[str, ...]
    outputs: str


def _h(outputs: str, *examples: str) -> CommandHelp:
    return CommandHelp(examples, outputs)


# From the curated example-genome catalog (_examples_catalog.EXAMPLES); a test
# checks the 'example-genome' examples name real IDs and tags.
_STARTER_EXAMPLE = "na12878-lowcov-bam"
_PACBIO_TAG = "pacbio"

_VCF_IN = "--vcf-input sample.vcf.gz"
_ANNOTATED = "{name}_annotated.vcf.gz (+ .tbi)"
_SCORED = _ANNOTATED + "; with --min-score N, also {name}_gt_N.vcf.gz."
_LIBRARY = "Into the reference library (reflib)"

__all__ = ["COMMAND_HELP", "CommandHelp"]
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "COMMAND_HELP": ("._catalog", "COMMAND_HELP"),
    "_build_catalog": ("._catalog", "_build_catalog"),
}

if TYPE_CHECKING:
    from ._catalog import COMMAND_HELP as COMMAND_HELP
    from ._catalog import _build_catalog as _build_catalog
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
