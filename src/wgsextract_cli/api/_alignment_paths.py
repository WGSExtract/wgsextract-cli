"""Alignment sidecars admitted by the same path guard as explicit inputs."""

from collections.abc import Iterator
from pathlib import Path

from wgsextract_cli.core.paths import absolute_path, append_suffix


def alignment_implied_paths(
    alignment: Path | None, reference: Path | None
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.alignment.samtools_commands import (
        alignment_index_candidates,
    )
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    if alignment is not None:
        path = alignment
        if ".." in path.parts:
            path = absolute_path(path)
            yield "alignment", path
        for index in alignment_index_candidates(path):
            yield "alignment_index", index
    if reference is not None:
        path = reference
        if ".." in path.parts:
            path = absolute_path(path)
            yield "alignment_reference", path
        for suffix in (".fai", ".gzi"):
            yield "alignment_reference_index", append_suffix(path, suffix)
        yield "alignment_reference_dictionary", Path(reference_dict_path(path))
