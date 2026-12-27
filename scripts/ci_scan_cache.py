"""Content-keyed repository scans shared by pytest workers and sessions (#2297).

The disk cache is off unless ``DIRECTORY`` is set; the test session sets it to
the ignored ``out/test-fixtures/repo-scan``. Keys cover every input a result
depends on, so a cached value is always the value a fresh scan would return.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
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


def digest(*parts: bytes) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(len(part).to_bytes(8, "little"))
        hasher.update(part)
    return hasher.hexdigest()


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """One builder at a time; the OS releases the lock if its holder dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:  # LK_LOCK gives up after about 10 s; keep waiting.
                    continue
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
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path: Path, value: object) -> None:
    temporary = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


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
