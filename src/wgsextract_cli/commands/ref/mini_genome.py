"""``ref test-genome``: report, install or delete the test genome in the
dataset library."""

import argparse

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._ref_genomes import RefTestGenomeParams, mygenomes_library_for
from wgsextract_cli.core import mini_genome, read_scope
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError


def run_test_genome(params: RefTestGenomeParams) -> None:
    datasets = mygenomes_library_for(params.mygenomes_library)
    extra: dict[str, object] = {}
    if params.install or params.delete:
        if not read_scope.may_follow(datasets):
            raise WGSExtractError(
                f"{datasets} leads outside the folders this server may use; "
                "not changing it."
            )
    if params.install:
        extra["changed"] = mini_genome.install(datasets)
    elif params.delete:
        deleted = library_removal.remove_test_genome(datasets)
        freed = sum(deleted.values())
        extra = {"deleted": [str(path) for path in deleted], "bytes_freed": freed}
        human_output(
            f"Deleted the test genome ({format_bytes(freed)}) from {datasets}."
            if deleted
            else f"No test genome in {datasets}; nothing to delete."
        )
    state = mini_genome.status(datasets)
    if state["installed"] and not (params.install or params.delete):
        folder = mini_genome.folder(datasets)
        if not read_scope.may_follow(folder / "manifest.json"):
            raise WGSExtractError(
                "The test genome manifest is outside the allowed folders."
            )
        missing = mini_genome.missing_files(folder)
        if missing:
            state.update(installed=False, status="incomplete", missing=missing)
    current_result().set_details({"library": str(datasets), **state, **extra})
    if not params.delete:
        human_output(
            "WGS Extract hg19 mini benchmark genome\n"
            f"Test genome: {state['status']} ({state['path']})"
        )


def cmd_test_genome(args: argparse.Namespace) -> None:
    # As `ref status`: only an explicit --ref outranks config reference_library.
    if "ref" not in getattr(args, "_explicit_dests", set()):
        args.ref = None
    _cli_test_genome(args)


_cli_test_genome = cli_handler(RefTestGenomeParams, run_test_genome)
