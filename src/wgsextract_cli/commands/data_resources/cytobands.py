"""Cytoband dataset get, check and remove helpers."""

import shlex

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.config import config_args
from wgsextract_cli.core.cytobands import cytoband_path, install_cytobands
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError


def run_cytobands(
    params: DataGetParams | DataCheckParams | DataRemoveParams,
    *,
    download: bool = False,
    delete: bool = False,
) -> None:
    build = params.effective_build("hg38")
    if delete:
        library = params.library()
        target = cytoband_path(library, build)
        lock = target.with_suffix(target.suffix + ".lock")
        if not target.resolve().is_relative_to(library.resolve()) or not (
            read_scope.may_follow(target) and read_scope.may_follow(lock)
        ):
            raise WGSExtractError("Cytobands are outside the allowed reference folder.")
        if target.parent.is_dir():
            with build_lock(str(lock)):
                target.unlink(missing_ok=True)
        human_output(f"Removed local cytobands for {build}.")
        return
    installed, published = install_cytobands(
        params.library(),
        build,
        download=download,
        cancel_event=cancel_event(),
        repair_command=shlex.join(
            [
                "wgsextract",
                *config_args(),
                "data",
                "get",
                "cytobands",
                "--build",
                build,
                "--ref",
                str(params.ref or params.library()),
            ]
        ),
    )
    if published:
        current_result().add_output(installed, "reference_resource")
    else:
        current_result().add_input(installed, "reference_resource")
    human_output(f"Installed cytobands: {installed}")
