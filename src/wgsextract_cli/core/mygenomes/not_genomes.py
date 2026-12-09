"""What a library scan never proposes as someone's genome: reference
libraries (the configured ones and folders laid out like one), the DNA-test
header templates WGS Extract ships, and header-only copies of them."""

from __future__ import annotations

import re
from pathlib import Path

from wgsextract_cli.core.config import settings

HEADER_TEMPLATE_BYTES = 4096
_SEPARATORS = re.compile(r"[\s._-]+")
_HEADER_TEMPLATE = re.compile(
    r"(?:23andme|ancestry|ftdna|myheritage|livingdna)_[a-z0-9_]+\.(?:txt|csv)$"
)
_REFERENCE_NAMES = frozenset(
    {"reflib", "ref_library", "reference_library", "reference", "references"}
)


def folder_key(name: str) -> str:
    """A folder name compared without case or separators."""
    return _SEPARATORS.sub("_", name.casefold()).strip("_")


def may_be_header_template(path: Path) -> bool:
    """Whether ``path`` is named like a DNA-test header template in a
    ``head/`` or ``header/`` folder."""
    return folder_key(path.parent.name) in {"head", "header"} and bool(
        _HEADER_TEMPLATE.fullmatch(path.name.casefold())
    )


def header_only(head: bytes) -> bool:
    """Whether a small file's first bytes hold only comments and the column
    labels of microarray raw data, with no marker rows."""
    for line in head.splitlines():
        if line.strip() and not line.lstrip().startswith(b"#"):
            columns = line.replace(b'"', b"").replace(b",", b"\t").lower().split()
            if not {b"rsid", b"chromosome", b"position"}.issubset(columns):
                return False
    return True


def reference_folder(folder: Path) -> bool:
    """Whether ``folder`` is WGS Extract's DNA-test templates or laid out like
    a reference library (``genomes/`` beside ``downloads/``, ``ref/`` or
    ``microarray/``)."""
    key = folder_key(folder.name)
    if key == "raw_file_templates":
        return True
    if key not in _REFERENCE_NAMES:
        return False
    return (folder / "genomes").is_dir() and any(
        (folder / marker).is_dir() for marker in ("downloads", "ref", "microarray")
    )


def reference_roots() -> tuple[Path, ...]:
    """The configured reference library folders that exist."""
    roots: list[Path] = []
    for key in ("reference_library", "reference_genome_library"):
        if (value := settings.get(key)) and isinstance(value, str):
            root = Path(value).expanduser()
            if root.is_dir():
                roots.append(root.resolve())
    return tuple(roots)


def in_reference_folder(folder: Path, roots: tuple[Path, ...]) -> bool:
    """Whether ``folder`` is in one of ``roots`` or in a reference folder,
    by the path it is named by or the one it resolves to, so a link to a
    folder in one is left out as the folder is."""
    resolved = folder.resolve()
    if any(resolved.is_relative_to(root) for root in roots):
        return True
    return any(
        reference_folder(ancestor)
        for named in (folder.absolute(), resolved)
        for ancestor in (named, *named.parents)
    )
