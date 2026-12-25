"""Run Windows tools without path manifests in folders they cannot name."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path

from . import runtime, windows_native_paths

# Without a long-path manifest, a new folder's full path can have 247
# characters. Leave room for the ones tools add: bcftools sort writes
# "sorta12345\00000.bcf" and tabix "input.vcf.gz.tbi".
_LONGEST_FOLDER = 200


def tool_cannot_open(path: Path) -> bool:
    """Whether a native tool may be unable to open ``path`` as an argument."""
    return windows_native_paths.needs_utf8(str(path)) or _longer_than(path, 259)


def _longer_than(path: Path, limit: int) -> bool:
    # Windows counts UTF-16 units.
    return (
        runtime.is_windows_host()
        and len(str(path).encode("utf-16-le", errors="surrogatepass")) // 2 > limit
    )


@contextmanager
def tool_directory(folder: Path, *, always: bool = False) -> Iterator[str | None]:
    """The working directory in which a tool can use plain relative names for
    the files in ``folder``, or None when it can be given their full paths.

    Windows keeps the working directory in Unicode, so a tool that reads its
    arguments in the ANSI code page still finds relative ASCII names there.
    It cannot start a tool in a long folder, so that one gets a short alias.
    """
    if _longer_than(folder, _LONGEST_FOLDER):
        with _short_alias(folder) as alias:
            yield str(alias) if alias else None
    else:
        yield str(folder) if always or tool_cannot_open(folder) else None


@contextmanager
def _short_alias(folder: Path) -> Iterator[Path | None]:
    """A temporary junction to ``folder``: files stay on its disk, and nothing
    is copied. None if Windows cannot make one, as for a network folder."""
    with tempfile.TemporaryDirectory(prefix="wgse_") as parent:
        alias = Path(parent, "work")
        try:
            import_module("_winapi").CreateJunction(str(folder), str(alias))
            usable = not _longer_than(alias, _LONGEST_FOLDER) and alias.samefile(folder)
        except (OSError, ImportError):
            # ImportError: no junctions outside Windows, as in simulated hosts.
            usable = False
        try:
            yield alias if usable else None
        finally:
            # A refused junction can leave an empty folder. rmdir() removes that
            # or the junction, never the files behind it.
            if alias.is_symlink():
                alias.unlink()
            elif alias.exists() or alias.is_junction():
                alias.rmdir()
