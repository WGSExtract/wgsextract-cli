"""Catalog reference-genome installation and removal, separate from datasets."""

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.ref import RefGetParams, RefRemoveParams
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.ref_library.assets import (
    reference_genomes_dir,
    reference_library_of,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.catalog import (
    available_genomes_for,
    get_available_genomes,
)
from wgsextract_cli.core.ref_library.catalog import library_mirrors as library_mirrors
from wgsextract_cli.core.reference_processing import download_and_process_genome
from wgsextract_cli.core.results import (
    MANIFEST_SUFFIX,
    current_result,
    file_snapshot,
    human_output,
    manifest_path_for,
    record_changed_files,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .core_commands import download_url_fasta


def _library(ref: Path | None) -> str:
    return resolve_reference_library(reference_library_of(ref) if ref else None)


def _record_genome(final_path: str, before: dict[str, tuple[int, int]]) -> None:
    """The installed FASTA and the indexes and sidecars written beside it."""
    record_changed_files(Path(final_path).parent, before, "reference_sidecar")
    result = current_result()
    result.add_output(final_path, "reference")
    result.set_reference(final_path)
    name = manifest_path_for(final_path).name.removesuffix(MANIFEST_SUFFIX)
    result.set_manifest_stem(Path(final_path).parent / name)


_LIBRARY_DEPS = ["samtools", "bcftools", "tabix", "bgzip", "htsfile"]


def run_get(params: RefGetParams) -> None:
    """Download a catalog genome from its mirrors, or a FASTA from ``--url``."""
    if params.url:
        if not params.out:
            raise UsageError("--out is required with --url.")
        download_url_fasta(params.url, params.out)
        return
    verify_dependencies(_LIBRARY_DEPS)
    log_dependency_info(_LIBRARY_DEPS)
    if not params.genome:
        raise UsageError(
            "Give a catalog genome code or --url and --out; "
            "`wgsextract ref list` lists them."
        )
    reflib_dir = _library(params.ref)
    _install_from_mirrors(
        library_mirrors(params.genome, reflib_dir=reflib_dir), reflib_dir
    )


def run_remove(params: RefRemoveParams) -> None:
    """Delete a catalog genome and what it left beside it in the genomes folder."""
    if params.dense_sa:
        from .dense_sa import remove_dense_sa

        remove_dense_sa(params)
        return
    reflib = str(params.library())
    genome = _catalog_genome(str(params.genome), reflib_dir=reflib)
    _delete_genome(genome, reflib, expected=params.expected)


def _catalog_genome(
    name: str, reflib_dir: str | Path | None = None
) -> Mapping[str, str]:
    """The catalog genome a code (any case) or file name names."""
    for genome in available_genomes_for(get_available_genomes, reflib_dir):
        if name.upper() == genome["code"].upper() or name == genome["final"]:
            return genome
    raise UsageError(
        f"{name!r} is not a catalog genome's code or file name; "
        "`wgsextract ref list` lists them."
    )


def _delete_genome(
    genome: Mapping[str, str], reflib: str, *, expected: str | None = None
) -> None:
    folder = Path(reference_genomes_dir(reflib))
    if not read_scope.may_follow(folder):
        raise WGSExtractError(
            f"{folder} leads outside the folders this server may use; not deleting there."
        )
    deleted = library_removal.remove_genome(
        folder, genome["final"], library=Path(reflib), expected=expected
    )
    freed = sum(deleted.values())
    current_result().set_details(
        {
            "library": reflib,
            "genomes_dir": str(folder),
            "code": genome["code"],
            "file": genome["final"],
            "deleted": [str(path) for path in deleted],
            "bytes_freed": freed,
        }
    )
    human_output(
        f"Deleted {genome['final']} ({len(deleted)} files, {format_bytes(freed)}) "
        f"from {folder}."
        if deleted
        else f"{genome['final']} isn't in {folder}; nothing to delete."
    )


def _install_from_mirrors(
    mirrors: Sequence[Mapping[str, str]], reflib_dir: str
) -> None:
    """Install from the first mirror that works, keeping each mirror's partial
    separate: its bytes may differ (NIH's hs38DH is uncompressed)."""
    for i, genome in enumerate(mirrors):
        if i:
            logging.warning(
                f"Trying the next mirror: {genome.get('description', genome['url'])}"
            )
        Path(reflib_dir).mkdir(parents=True, exist_ok=True)
        genomes_dir = reference_genomes_dir(reflib_dir)
        before = file_snapshot(Path(genomes_dir))
        if download_and_process_genome(genome, reflib_dir, restart=i > 0):
            _record_genome(str(Path(genomes_dir, genome["final"])), before)
            return
    tried = f" from any of its {len(mirrors)} mirrors" if len(mirrors) > 1 else ""
    raise WGSExtractError(f"Failed to install genome {mirrors[0]['final']}{tried}.")


cmd_get = cli_handler(RefGetParams, run_get)
cmd_remove = cli_handler(RefRemoveParams, run_remove)
