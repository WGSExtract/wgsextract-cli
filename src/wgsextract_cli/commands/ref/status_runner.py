"""Reference status command entrypoints."""

import argparse
import json

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.ref import RefStatusParams
from wgsextract_cli.commands.ref.library_status import (
    build_ref_status,
    print_ref_status,
    ref_status_values,
)
from wgsextract_cli.core.results import current_result, human_output


def run_status(params: RefStatusParams, values: bool = False) -> None:
    """``values``: print the CLI's compact JSON for GUI data sources."""
    status = build_ref_status(params)
    current_result().set_details(status)
    if params.inventory_only:
        return
    if values:
        human_output(json.dumps({"values": ref_status_values(status)}, sort_keys=True))
        return
    print_ref_status(status)


def cmd_ref_status(args: argparse.Namespace) -> None:
    # Only an explicit --ref outranks config reference_library.
    if "ref" not in getattr(args, "_explicit_dests", set()):
        args.ref = None
    _cli_status(args)


_cli_status = cli_handler(RefStatusParams, run_status, values="values")
