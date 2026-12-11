from __future__ import annotations

import argparse
from collections.abc import Callable

from wgsextract_cli.api._arguments import add_typed_subcommand
from wgsextract_cli.api._params import Params
from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams
from wgsextract_cli.core.config import settings


def add_vcf_command(
    vcf_subs: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
    help_text: str,
    cls: type[Params],
    func: Callable[[argparse.Namespace], None],
) -> None:
    """A command on a VCF; --vcf-input defaults to config default_input_vcf.
    Those that read one VCF, --vcf-input or --input, are marked for dispatch
    (``_one_vcf_input``) to record only that one."""
    parser = add_typed_subcommand(
        vcf_subs, base_parser, cls, func, help_text=help_text, config_defaults=True
    )
    if issubclass(cls, _VcfFileParams):
        parser.set_defaults(_one_vcf_input=True)
    for action in parser._actions:
        if action.dest == "vcf_input":
            action.default = settings.get("default_input_vcf")
