"""Which installs use the large entries of the shared cache folder.

Installs on one computer share downloads and conversions in
``wgsextract_cache_root()``. Each install keeps a record there of the entries it
made or reuses, so that uninstalling one removes only what no other install has
recorded. Entries without a record, such as those made before records existed, are
never removed; in any doubt an entry stays.

uninstall.sh and scripts/windows_install_layout.ps1 read this layout (keep them
in step)::

    installs/records.guard               locked to change or act on any record
    installs/<key>/install-root          the install's program folder
    installs/<key>/created-cache-home    only if it created the cache's parent
    installs/<key>/dorado-models/<name>  it uses dorado-models/<name>: an empty
                                         file if an install made that entry,
                                         else "found", which only protects it
    installs/<key>/running/dorado-models/<id>.guard
                                         a run is using that folder; until it
                                         ends, others remove nothing from there

Small per-install caches belong in ``state_directory()`` instead.
"""

import hashlib
import logging
import os
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from wgsextract_cli.core import install_record
from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.file_lock import (
    LockTimeoutError,
    exclusive_lock,
    try_local_lock,
)

RECORDS_FOLDER = "installs"
# An uninstaller holds the lock while it deletes, which can take minutes on a
# slow disk.
_LOCK_TIMEOUT = 600
_OPEN_ATTEMPTS = 40


@contextmanager
def _locked_records() -> Iterator[Path]:
    """This install's record folder, created if missing, under the lock that
    uninstallers also take. Raises OSError where records can't be kept or
    locked; no uninstaller deletes anything there either."""
    from wgsextract_cli.core.atomic_output import atomic_write

    cache = wgsextract_cache_root()
    installs = cache / RECORDS_FOLDER
    guard = installs / "records.guard"
    new_home = not cache.parent.exists()
    with ExitStack() as held:
        for attempt in range(_OPEN_ATTEMPTS):
            # The last install's uninstaller deletes the guard. A lock on the
            # deleted file excludes nobody, so lock the one now in its place.
            try:
                installs.mkdir(parents=True, exist_ok=True)
                guard.touch()
                before = guard.stat()
                with ExitStack() as opening:
                    opening.enter_context(
                        exclusive_lock(guard.with_suffix(""), _LOCK_TIMEOUT)
                    )
                    if os.path.samestat(before, guard.stat()):
                        held.push(opening.pop_all())
                        break
            except (OSError, WGSExtractError) as error:
                cause = error.__cause__ or error
                if not isinstance(cause, OSError):
                    raise
                # Windows denies access to a file that is being deleted.
                passing = isinstance(cause, FileNotFoundError) or (
                    os.name == "nt" and isinstance(cause, PermissionError)
                )
                if not passing or attempt + 1 == _OPEN_ATTEMPTS:
                    raise cause from None
            time.sleep(0.05)
        else:
            raise OSError(f"{guard} keeps being replaced")
        root = os.fsencode(install_record.source_checkout_root() or sys.prefix)
        record = installs / hashlib.sha256(root).hexdigest()[:32]
        record.mkdir(exist_ok=True)
        if new_home:
            (record / "created-cache-home").touch()
        root_file = record / "install-root"
        if not root_file.is_file():
            atomic_write(root_file, root + b"\n")
        yield record


def _in_cache(folder: Path) -> bool:
    return folder.parent == wgsextract_cache_root()


def _is_owned(use: Path) -> bool:
    return use.is_file() and use.stat().st_size == 0


def record_cache_use(entry: Path, *, created: bool | None = None) -> None:
    """Record that this install uses ``entry`` (``<cache>/<area>/<name>``), so
    that uninstalling another keeps it. Uninstalling this one removes it only if
    some install made it: ``created``, by default when it doesn't exist yet, or
    recorded so.

    Call it before creating or using an entry. Paths outside the cache, such as a
    configured models folder, are the user's own and are ignored."""
    if not _in_cache(entry.parent) or entry.name in ("", ".", ".."):
        return
    try:
        with _locked_records() as record:
            use = record / entry.parent.name / entry.name
            if _is_owned(use):
                return
            if created is None:
                created = not os.path.lexists(entry)
            owned = created or any(
                _is_owned(other / entry.parent.name / entry.name)
                for other in record.parent.iterdir()
            )
            use.parent.mkdir(exist_ok=True)
            use.write_bytes(b"" if owned else b"found\n")
    except (OSError, LockTimeoutError) as error:
        logging.debug("Could not record the use of %s: %s", entry, error)


def forget_missing_entry(entry: Path) -> None:
    """Drop this install's record of an ``entry`` that was never made, so that it
    can't claim one the user puts there later."""
    if not _in_cache(entry.parent) or os.path.lexists(entry):
        return
    try:
        with _locked_records() as record:
            if not os.path.lexists(entry):
                (record / entry.parent.name / entry.name).unlink(missing_ok=True)
    except (OSError, LockTimeoutError) as error:
        logging.debug("Could not drop the record of %s: %s", entry, error)


@contextmanager
def using_cache_folder(folder: Path) -> Iterator[frozenset[str]]:
    """Create ``folder`` and, if it is the cache's, keep other installs'
    uninstallers from removing anything in it meanwhile. For a program that picks
    the entries it uses itself. Yields the names of the entries that installs
    made: their makers' records can be gone by the end."""
    owned: frozenset[str] = frozenset()
    with ExitStack() as held:
        if _in_cache(folder):
            try:
                with _locked_records() as record:
                    owned = frozenset(
                        use.name
                        for use in record.parent.glob(f"*/{folder.name}/*")
                        if _is_owned(use)
                    )
                    runs = record / "running" / folder.name
                    runs.mkdir(parents=True, exist_ok=True)
                    _discard_finished_runs(runs)
                    run = runs / uuid.uuid4().hex
                    held.callback(_discard, Path(f"{run}.guard"))
                    held.enter_context(exclusive_lock(run))
            except (OSError, LockTimeoutError) as error:
                logging.debug("Could not record the use of %s: %s", folder, error)
        folder.mkdir(parents=True, exist_ok=True)
        yield owned


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        logging.debug("Could not remove %s: %s", path, error)


def _discard_finished_runs(runs: Path) -> None:
    """Remove the files of killed runs: a live run holds a lock on its own. Call
    it with the records locked, so that no run is between making and locking its
    file."""
    for run in runs.glob("*.guard"):
        with try_local_lock(run) as finished:
            pass
        if finished:
            _discard(run)
