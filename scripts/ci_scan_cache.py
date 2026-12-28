"""Content-keyed repository scans shared by pytest sessions and worktrees (#2297).

The disk cache is off unless ``DIRECTORY`` is set; the test session sets it to
``shared_directory`` in the user's cache folder. Keys cover every input a result
depends on, so a cached value is always the value a fresh scan would return,
whichever checkout stored it.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

# Where scans are shared; None scans in memory only (CI scripts, one-off runs).
DIRECTORY: Path | None = None
# Builds of more entries than this wait for each other rather than repeat.
_LOCKED_BUILD = 100
# Answers kept per test-input key: the checkout and its test clones can differ.
_VARIANTS = 4
# Shared folders are swept hourly: entries unused for two weeks go, then the
# least recently used beyond the size limit. One checkout's scans take ~25 MB.
_SWEEP_SECONDS = 3600
_MAX_AGE_SECONDS = 14 * 24 * 3600
_MAX_BYTES = 512 * 1024**2
# A hit renews an entry this old, so reads stay cheap.
_RENEW_SECONDS = 24 * 3600


def digest(*parts: bytes) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(len(part).to_bytes(8, "little"))
        hasher.update(part)
    return hasher.hexdigest()


# Read at import, so an edit during a run can't file old results under new code.
_CODE = digest(
    *(
        path.read_bytes()
        for name in (
            "ci_scan_cache.py",
            "ci_test_dependencies.py",
            "ci_test_markers.py",
        )
        if (path := Path(__file__).with_name(name)).is_file()
    )
)[:16]


def shared_directory(cache: Path, fallback: Path) -> Path:
    """The folder for this scanner code's results under ``cache``.

    A sandbox may only allow writes in the checkout; ``fallback`` serves it.
    """
    folder = cache / _CODE
    probe = folder / f"{os.getpid()}.tmp"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.touch()
        probe.unlink()
    except OSError:
        return fallback
    return folder


def sweep(cache: Path) -> None:
    """Delete old entries of every scanner version from a shared cache folder.

    Losing an entry or lock that another session is using only costs a rescan.
    """
    now = time.time()
    marker = cache / "swept"
    with suppress(OSError):
        if now - marker.stat().st_mtime < _SWEEP_SECONDS:
            return
    found: list[tuple[float, int, Path]] = []
    folders: list[Path] = []
    with suppress(OSError):
        marker.touch()
    for path in cache.rglob("*"):
        with suppress(OSError):
            if path.is_dir():
                folders.append(path)
            elif path != marker:
                status = path.stat()
                found.append((status.st_mtime, status.st_size, path))
    total = 0
    for modified, size, path in sorted(found, reverse=True):
        total += size
        if now - modified > _MAX_AGE_SECONDS or total > _MAX_BYTES:
            with suppress(OSError):
                path.unlink()
    for folder in sorted(folders, reverse=True):
        with suppress(OSError):
            folder.rmdir()


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """One builder at a time; the OS releases the lock if its holder dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + 60
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError as error:
                    if (
                        error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
                        or time.monotonic() >= deadline
                    ):
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read(path: Path) -> Any:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - path.stat().st_mtime > _RENEW_SECONDS:
            os.utime(path)
    except (OSError, ValueError):
        return None
    return value


def _write(path: Path, value: object) -> None:
    temporary = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        temporary.write_text(json.dumps(value), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def shared_entries(
    name: str,
    keys: set[str],
    build: Callable[[set[str]], dict[str, Any]],
) -> dict[str, Any]:
    """Return ``{key: entry}``, building only the keys no earlier scan stored.

    Each entry is its own file, so small scans stay cheap. A large build holds
    a lock, so workers that start together scan a checkout once. A cache that
    can't be read or written only costs the scan.
    """
    if DIRECTORY is None:
        return build(keys)
    folder = DIRECTORY / name
    entries: dict[str, Any] = {}

    def load(wanted: set[str]) -> set[str]:
        for key in wanted:
            stored = _read(folder / f"{key}.json")
            if isinstance(stored, list) and len(stored) == 1:
                entries[key] = stored[0]
        return wanted - entries.keys()

    def store(missing: set[str]) -> None:
        built = build(missing)
        entries.update((key, built[key]) for key in missing)
        with suppress(OSError):
            folder.mkdir(parents=True, exist_ok=True)
            for key in missing:
                _write(folder / f"{key}.json", [built[key]])

    missing = load(keys)
    if len(missing) > _LOCKED_BUILD:
        with ExitStack() as stack:
            with suppress(OSError):
                stack.enter_context(_exclusive(DIRECTORY / f"{name}.lock"))
            missing = load(missing)
            if missing:
                store(missing)
    elif missing:
        store(missing)
    return entries


def validated(
    name: str,
    key: str,
    build: Callable[[], tuple[list[str], dict[str, bool]]],
    probe: Callable[[str], bool],
) -> list[str]:
    """Return stored paths whose recorded filesystem probes still hold.

    ``build`` returns the value and the probes it made (``{query: answer}``);
    ``probe`` answers a query again. A changed answer or damaged entry
    requires a fresh scan of the source.
    """
    if DIRECTORY is None:
        return build()[0]

    def checksum(paths: list[str], probes: dict[str, bool]) -> str:
        return digest(key.encode(), json.dumps([paths, probes]).encode())

    path = DIRECTORY / name / f"{key}.json"

    def load() -> tuple[list[str] | None, list[Any]]:
        stored = _read(path)
        variants: list[Any] = stored if isinstance(stored, list) else []
        for variant in variants:
            if not isinstance(variant, list) or len(variant) != 3:
                continue
            paths, answers, expected = variant
            if (
                isinstance(paths, list)
                and isinstance(answers, dict)
                and checksum(paths, answers) == expected
                and all(probe(query) == answer for query, answer in answers.items())
            ):
                return paths, variants
        return None, variants

    # Atomic replacement makes hits safe without taking a lock per test file.
    hit, _ = load()
    if hit is not None:
        return hit
    with ExitStack() as stack:
        try:
            stack.enter_context(_exclusive(path.with_suffix(".lock")))
        except OSError:
            return build()[0]
        hit, variants = load()
        if hit is not None:
            return hit
        value, probes = build()
        with suppress(OSError):
            entry = [value, probes, checksum(value, probes)]
            _write(path, [entry, *variants][:_VARIANTS])
    return value


def warm(root: Path) -> None:
    """Scan a checkout the way the CI-policy tests first ask for it."""
    from scripts.ci_select_tests import selection_context
    from scripts.ci_test_dependencies import test_inputs

    selection_context(root.resolve())
    test_inputs(root)


if __name__ == "__main__":
    # Run as __main__, this file is a second copy of the module: configure the
    # copy that the scanners import.
    from scripts import ci_scan_cache

    ci_scan_cache.DIRECTORY = Path(sys.argv[1])
    ci_scan_cache.warm(Path(sys.argv[2]))
