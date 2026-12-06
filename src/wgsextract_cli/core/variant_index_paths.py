"""Path collision checks for HTSlib's alternate VCF index names."""

import os
from pathlib import Path

from .paths import append_suffix

_INDEX_SUFFIXES = (".tbi", ".csi")


def variant_index_candidates(vcf: Path) -> tuple[Path, ...]:
    """Every index name HTSlib looks for next to ``vcf``."""
    return tuple(
        dict.fromkeys(
            index
            for index in (
                *(append_suffix(vcf, ext) for ext in _INDEX_SUFFIXES),
                *(vcf.with_suffix(ext) for ext in _INDEX_SUFFIXES),
            )
            if index != vcf
        )
    )


def _same_index_path(first: Path, second: Path) -> bool:
    try:
        return first.samefile(second)
    except FileNotFoundError:
        # A dangling symlink can still be the same directory entry under
        # two spellings. If either entry is absent, compare the path names.
        try:
            return os.path.samestat(first.lstat(), second.lstat())
        except FileNotFoundError:
            return os.path.normcase(first) == os.path.normcase(second)


def short_index_sibling(vcf: Path, index: Path) -> Path | None:
    """Another compressed VCF that HTSlib could read using this short index."""
    aliases = [
        path
        for path in vcf.parent.iterdir()
        if path.suffix.lower() in {".gz", ".bgz"} and path.is_file()
    ]
    # An alternate spelling on a case-insensitive filesystem is the same
    # directory entry, but a hard link with a different name is not.
    own = next((path for path in aliases if path.name == vcf.name), None)
    if own is None and vcf.is_file():
        own = next(
            (
                path
                for path in aliases
                if path.name.casefold() == vcf.name.casefold() and path.samefile(vcf)
            ),
            None,
        )
    for path in aliases:
        if path is not own and any(
            _same_index_path(index, other)
            for other in (
                path.with_suffix(index.suffix),
                append_suffix(path, index.suffix),
            )
        ):
            return path
    return None
