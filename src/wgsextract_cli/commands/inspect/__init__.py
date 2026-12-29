"""Inspection runners, loaded only when requested.

Importing a task leaf such as ``inspect.metrics`` must not load the polymorphic
CLI dispatcher and every other inspection format.
"""

from __future__ import annotations

import argparse as argparse
from importlib import import_module
from pathlib import Path as Path
from typing import TYPE_CHECKING, Any

__all__ = [
    "InspectParams",
    "Path",
    "UsageError",
    "argparse",
    "cli_handler",
    "cmd_inspect",
    "current_result",
    "detect_input_kind",
    "input_kind",
    "run_fastq_info",
    "run_info",
    "run_inspect",
    "run_vcf_info",
    "validate_inspect_kind",
    "verify_paths_exist",
]

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "InspectParams": ("...api._specs.inspect", "InspectParams"),
    "_KIND_LABELS": ("...api._specs.inspect", "_KIND_LABELS"),
    "validate_inspect_kind": ("...api._specs.inspect", "validate_inspect_kind"),
    "run_inspect": (".dispatch", "run_inspect"),
    "cmd_inspect": (".dispatch", "cmd_inspect"),
    "_inspect_handler": (".dispatch", "_inspect_handler"),
    "run_info": (".runner", "run_info"),
    "run_fastq_info": (".fastq", "run_fastq_info"),
    "run_vcf_info": (".vcf", "run_vcf_info"),
    "detect_input_kind": ("...core.input_kinds", "detect_input_kind"),
    "input_kind": ("...core.input_kinds", "input_kind"),
    "current_result": ("...core.results", "current_result"),
    "UsageError": ("...core.utils", "UsageError"),
    "verify_paths_exist": ("...core.variant_files", "verify_paths_exist"),
    "cli_handler": ("...api._cli", "cli_handler"),
}

if TYPE_CHECKING:
    from wgsextract_cli.api._cli import cli_handler as cli_handler
    from wgsextract_cli.api._specs.inspect import _KIND_LABELS as _KIND_LABELS
    from wgsextract_cli.api._specs.inspect import InspectParams as InspectParams
    from wgsextract_cli.api._specs.inspect import (
        validate_inspect_kind as validate_inspect_kind,
    )
    from wgsextract_cli.commands.inspect.dispatch import (
        _inspect_handler as _inspect_handler,
    )
    from wgsextract_cli.commands.inspect.dispatch import cmd_inspect as cmd_inspect
    from wgsextract_cli.commands.inspect.dispatch import run_inspect as run_inspect
    from wgsextract_cli.commands.inspect.fastq import run_fastq_info as run_fastq_info
    from wgsextract_cli.commands.inspect.runner import run_info as run_info
    from wgsextract_cli.commands.inspect.vcf import run_vcf_info as run_vcf_info
    from wgsextract_cli.core.input_kinds import detect_input_kind as detect_input_kind
    from wgsextract_cli.core.input_kinds import input_kind as input_kind
    from wgsextract_cli.core.results import current_result as current_result
    from wgsextract_cli.core.utils import UsageError as UsageError
    from wgsextract_cli.core.variant_files import (
        verify_paths_exist as verify_paths_exist,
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
        return sorted(globals().keys() | set(_LAZY_EXPORTS))
