"""Parameter declarations for the examples API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from wgsextract_cli.core.utils import WGSExtractError

from .._params import Params, param
from ._examples_catalog import COLLECTION_DIR, _select_examples, _target_root

METHODS = ("auto", "https", "aspera")


def _target_root_param() -> Any:
    return param(
        None,
        help=(
            "My Genomes library root. Defaults to config mygenomes_library, "
            "else mygenomes/ in the users workspace (~/wgs-extract)."
        ),
        doc="My Genomes library folder holding the test-1000genomes collection "
        "(default: config mygenomes_library, else mygenomes/ in the users "
        "workspace).",
        path="directory",
    )


@dataclass(frozen=True, kw_only=True)
class ExampleGenomeListParams(Params):
    """List the curated examples: each one's id, label, data type, size,
    tags and file count."""

    COMMAND = "example-genome list"

    target_root: Path | None = _target_root_param()
    tag: tuple[str, ...] | None = param(
        None,
        help="Only list examples with this tag. May be repeated (e.g. --tag pacbio).",
        doc="Only examples carrying every one of these tags.",
        action="append",
    )


@dataclass(frozen=True, kw_only=True)
class ExampleGenomeDownloadParams(Params):
    """Download curated examples into the dataset library and write their
    genome configs. With no ``example_ids``, ``tag`` or ``all``, the small
    starter set (a chrMT VCF and a chr20 BAM) is downloaded."""

    COMMAND = "example-genome download"

    example_ids: tuple[str, ...] = param(
        (),
        help="Example IDs to download. Defaults to a small starter set.",
        doc="Example ids, as list_examples gives them; not with tag or all.",
        metavar="EXAMPLE_ID",
        positional=True,
    )
    tag: tuple[str, ...] | None = param(
        None,
        help="Download every example with this tag. May be repeated "
        "(e.g. --tag pacbio).",
        doc="Download every example carrying all of these tags.",
        action="append",
    )
    all: bool = param(
        False,
        help="Download every curated example, including large full-genome data.",
        action="store_true",
    )
    method: str = param(
        "auto",
        help=(
            "Transfer method. Auto is an alias for HTTPS and does not probe "
            "Aspera; use --method aspera explicitly for Aspera."
        ),
        choices=METHODS,
    )
    aspera_key: Path | None = param(
        None,
        help="Private key for Aspera ascp downloads. Required with --method aspera.",
        doc="Private key for Aspera downloads (default: the Aspera Connect key, "
        "if installed).",
        path="file",
    )
    target_root: Path | None = _target_root_param()
    force: bool = param(
        False,
        help="Discard existing and partially downloaded files and download again. "
        "Without it, completed files are kept and interrupted downloads resume.",
        action="store_true",
    )
    dry_run: bool = param(
        False,
        help="Print the planned downloads without creating files.",
        doc="Plan the downloads (the result's details) without creating files.",
        action="store_true",
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # The library may come from config, and a folder or file in it may be
        # a symlink out of the allowed folders (the guard resolves those).
        from wgsextract_cli.core.config import mygenomes_library

        root = self.target_root or mygenomes_library()
        collection = Path(root).expanduser() / COLLECTION_DIR
        yield "target_root", collection
        for folder, files in written_paths(self, collection).items():
            yield "target_root", folder
            yield from (("target_root", file) for file in files)

    def write_folders(self) -> Iterator[Path]:
        collection = _target_root(self.target_root) / COLLECTION_DIR
        yield collection
        yield from written_paths(self, collection)


def _filename(url_path: str) -> str:
    parsed = urlparse(url_path)
    name = Path(parsed.path if parsed.scheme else url_path).name
    if not name:
        from wgsextract_cli.core.download_progress import redact_urls

        raise WGSExtractError(
            f"URL path must end with a filename: {redact_urls(url_path)}"
        )
    return name


def _partial_path(destination: Path) -> Path:
    return destination.with_name(destination.name + ".partial")


def _download_paths(destination: Path) -> list[Path]:
    """A download's file and the sidecars resuming it."""
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    partial = _partial_path(destination)
    return [
        destination,
        partial,
        Path(str(partial) + ".segments"),
        Path(str(partial) + ".source"),
        manifest_path(destination),
    ]


def written_paths(
    params: ExampleGenomeDownloadParams, collection: Path
) -> dict[Path, list[Path]]:
    """Each selected example's folder in ``collection`` and the files a
    download writes in it; empty when the selection is invalid (the download
    fails before writing)."""
    from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME

    try:
        selected = _select_examples(params.example_ids, params.all, params.tag)
    except WGSExtractError:
        return {}
    written = {}
    for example in selected:
        folder = collection / example.example_id
        written[folder] = [
            *(
                path
                for file in example.files
                for path in _download_paths(folder / _filename(file.url_path))
            ),
            folder / GENOME_CONFIG_NAME,
        ]
    return written
