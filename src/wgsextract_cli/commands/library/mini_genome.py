"""``library examples ... --test-genome``: report, download or remove the test
genome in the dataset library."""

from pathlib import Path

from wgsextract_cli.api._specs.library import (
    LibraryExamplesGetParams,
    LibraryExamplesListParams,
    LibraryExamplesRemoveParams,
)
from wgsextract_cli.api._specs.ref import mygenomes_library_for
from wgsextract_cli.core import mini_genome, read_scope
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError


def _writable_library(library: Path | None) -> Path:
    datasets = mygenomes_library_for(library)
    if not read_scope.may_follow(datasets):
        raise WGSExtractError(
            f"{datasets} leads outside the folders this server may use; "
            "not changing it."
        )
    return datasets


def _report(datasets: Path, state: dict[str, object]) -> None:
    current_result().set_details({"library": str(datasets), **state})
    human_output(
        "WGS Extract hg19 mini benchmark genome\n"
        f"Test genome: {state['status']} ({state['path']})"
    )


def report_test_genome(params: LibraryExamplesListParams) -> None:
    datasets = mygenomes_library_for(params.mygenomes_library)
    state = mini_genome.status(datasets)
    if state["installed"]:
        folder = mini_genome.folder(datasets)
        if not read_scope.may_follow(folder / "manifest.json"):
            raise WGSExtractError(
                "The test genome manifest is outside the allowed folders."
            )
        missing = mini_genome.missing_files(folder)
        if missing:
            state.update(installed=False, status="incomplete", missing=missing)
    _report(datasets, state)


def get_test_genome(params: LibraryExamplesGetParams) -> None:
    datasets = _writable_library(params.mygenomes_library)
    changed = mini_genome.install(datasets)
    _report(datasets, {**mini_genome.status(datasets), "changed": changed})


def remove_test_genome(params: LibraryExamplesRemoveParams) -> None:
    datasets = _writable_library(params.mygenomes_library)
    deleted = library_removal.remove_test_genome(datasets)
    freed = sum(deleted.values())
    human_output(
        f"Deleted the test genome ({format_bytes(freed)}) from {datasets}."
        if deleted
        else f"No test genome in {datasets}; nothing to delete."
    )
    current_result().set_details(
        {
            "library": str(datasets),
            **mini_genome.status(datasets),
            "deleted": [str(path) for path in deleted],
            "bytes_freed": freed,
        }
    )
