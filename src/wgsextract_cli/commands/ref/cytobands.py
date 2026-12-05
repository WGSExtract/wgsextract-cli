import argparse
import shlex

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.ref import RefCytobandsParams
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.config import config_args
from wgsextract_cli.core.cytobands import cytoband_path, install_cytobands
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import UsageError, WGSExtractError


def run_cytobands(params: RefCytobandsParams) -> None:
    if params.delete:
        if params.download:
            raise UsageError("--delete and --download can't be used together.")
        library = params.library()
        target = cytoband_path(library, params.build)
        lock = target.with_suffix(target.suffix + ".lock")
        if not target.resolve().is_relative_to(library.resolve()) or not (
            read_scope.may_follow(target) and read_scope.may_follow(lock)
        ):
            raise WGSExtractError("Cytobands are outside the allowed reference folder.")
        if target.parent.is_dir():
            with build_lock(str(lock)):
                target.unlink(missing_ok=True)
        human_output(f"Removed local cytobands for {params.build}.")
        return
    installed, published = install_cytobands(
        params.library(),
        params.build,
        download=params.download,
        cancel_event=cancel_event(),
        repair_command=shlex.join(
            [
                "wgsextract",
                *config_args(),
                "ref",
                "cytobands",
                "--build",
                params.build,
                "--ref",
                str(params.ref or params.library()),
                "--download",
            ]
        ),
    )
    if published:
        current_result().add_output(installed, "reference_resource")
    else:
        current_result().add_input(installed, "reference_resource")
    human_output(f"Installed cytobands: {installed}")


_cli_cytobands = cli_handler(RefCytobandsParams, run_cytobands)


def cmd_cytobands(args: argparse.Namespace) -> None:
    # The global parser's reference_fasta default is not this resource's library.
    if "ref" not in getattr(args, "_explicit_dests", set()):
        args.ref = None
    _cli_cytobands(args)
