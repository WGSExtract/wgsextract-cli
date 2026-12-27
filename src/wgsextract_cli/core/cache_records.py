"""Which installs use the large entries of the shared cache folder.

Installs on one computer share downloads and conversions in
``wgsextract_cache_root()``. Each install keeps a record there of the entries it
made or reuses, so that uninstalling one removes only what no other install has
recorded. Entries without a record, such as those 0.18.1 and earlier made, are
never removed.

A record is a folder of empty files, which uninstall.sh and
scripts/windows_install_layout.ps1 read (keep them in step)::

    installs/<key>/install-root          the install's program folder
    installs/<key>/created-cache-home    only if it created the cache's parent
    installs/<key>/dorado-models/<name>  it uses dorado-models/<name>

Small per-install caches belong in ``state_directory()`` instead.
"""

import hashlib
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from wgsextract_cli.core import install_record
from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root

RECORDS_FOLDER = "installs"


def _open_record() -> Path:
    """This install's record folder, created if missing."""
    from wgsextract_cli.core.atomic_output import atomic_write

    root = os.fsencode(install_record.source_checkout_root() or sys.prefix)
    cache = wgsextract_cache_root()
    record = cache / RECORDS_FOLDER / hashlib.sha256(root).hexdigest()[:32]
    root_file = record / "install-root"
    if not root_file.is_file():
        new_home = not cache.parent.exists()
        record.mkdir(parents=True, exist_ok=True)
        if new_home:
            (record / "created-cache-home").touch()
        atomic_write(root_file, root + b"\n")
    return record


def record_cache_use(entry: Path, *, created: bool) -> None:
    """Record that this install made ``entry`` (``<cache>/<area>/<name>``), or
    reuses it. Reusing an entry that no install has recorded does not claim it.

    Call it before creating an entry, so an interrupted run leaves nothing
    unrecorded. Paths outside the cache, such as a configured models folder, are
    the user's own and are ignored."""
    cache = wgsextract_cache_root()
    if entry.parent.parent != cache or entry.name in ("", ".", ".."):
        return
    use = Path(entry.parent.name, entry.name)
    try:
        if not created and not any(
            (record / use).is_file() for record in (cache / RECORDS_FOLDER).iterdir()
        ):
            return
        mine = _open_record() / use
        mine.parent.mkdir(exist_ok=True)
        mine.touch()
    except OSError as error:
        logging.debug("Could not record the use of %s: %s", entry, error)


@contextmanager
def recording_new_entries(folder: Path) -> Iterator[None]:
    """Create ``folder``, and if it is the cache's, record what another program
    adds to it, also when that program fails."""
    in_cache = folder.parent == wgsextract_cache_root()
    if in_cache:
        with suppress(OSError):
            _open_record()
    folder.mkdir(parents=True, exist_ok=True)
    before = set(os.listdir(folder)) if in_cache else set()
    try:
        yield
    finally:
        if in_cache:
            for name in set(os.listdir(folder)) - before:
                record_cache_use(folder / name, created=True)
