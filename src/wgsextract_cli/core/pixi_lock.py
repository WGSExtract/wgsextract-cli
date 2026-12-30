"""Read package membership from the supported Pixi lockfile format."""

import re
import threading
from _thread import LockType
from collections.abc import Callable, Hashable, Iterator
from concurrent.futures import Future, wait
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

FileStamp = tuple[int, int, int, int, int]
_query_lock = threading.Lock()
_queries: dict[tuple[Hashable, str], Future[frozenset[str]]] = {}


@contextmanager
def hold_metadata_lock(lock: LockType) -> Iterator[None]:
    from wgsextract_cli.core.operation_signals import checkpoint

    while not lock.acquire(timeout=0.1):
        checkpoint()
    try:
        checkpoint()
        yield
    finally:
        lock.release()
    checkpoint()


def file_stamp(path: Path) -> FileStamp | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def coalesced_package_query(
    key: tuple[Hashable, str], query: Callable[[], frozenset[str]]
) -> frozenset[str]:
    """Share in-flight fallback answers (including errors), not future retries."""
    from wgsextract_cli.core.operation_signals import Cancelled, checkpoint

    while True:
        checkpoint()
        with _query_lock:
            pending = _queries.get(key)
            if pending is None:
                pending = _queries[key] = Future()
                break

        while not pending.done():
            checkpoint()
            wait((pending,), timeout=0.1)
        checkpoint()
        if not pending.cancelled():
            return pending.result()

    check_on_exit = True
    try:
        result = query()
    except Cancelled:
        # The owner stopped, not the shared query's other callers.
        check_on_exit = False
        raise
    except BaseException as error:
        pending.set_exception(error)
        check_on_exit = isinstance(error, Exception)
        raise
    else:
        pending.set_result(result)
        return result
    finally:
        with _query_lock:
            del _queries[key]
            pending.cancel()
        # A completed answer is shareable, but a cancelled owner must stop.
        if check_on_exit:
            checkpoint()


@lru_cache(maxsize=8)
def _cached_lockfile_summary(
    content: bytes | None,
) -> tuple[
    dict[tuple[str, str], frozenset[str]],
    dict[tuple[str, str], int],
    dict[tuple[str, str], frozenset[str]],
]:
    loaded = _parse_lockfile_v7(content)
    if loaded is None:
        return {}, {}, {}
    environments, records = loaded
    return (
        _extract_locked_packages(environments, records),
        _extract_locked_environment_sizes(environments, records),
        _extract_locked_conda_files(environments),
    )


def cached_locked_packages(
    path: Path, stamp: FileStamp
) -> dict[tuple[str, str], frozenset[str]]:
    if read_locked_packages is _DEFAULT_READ_LOCKED_PACKAGES:
        return _cached_lockfile_summary(_read_lockfile(path))[0]
    return read_locked_packages(path)


def cached_locked_environment_sizes(
    path: Path, stamp: FileStamp
) -> dict[tuple[str, str], int]:
    if read_locked_environment_sizes is _DEFAULT_READ_LOCKED_ENVIRONMENT_SIZES:
        return _cached_lockfile_summary(_read_lockfile(path))[1]
    return read_locked_environment_sizes(path)


def clear_lock_caches() -> None:
    """Clear all in-process Pixi lockfile caches."""
    _cached_lockfile_summary.cache_clear()


def _read_lockfile(path: Path) -> bytes | None:
    # Native file stamps can alias after equal-size edits (notably on Windows).
    # Verify current bytes on each lookup; only YAML parsing is cached.
    try:
        return path.read_bytes()
    except OSError:
        return None


def _load_lockfile_v7(
    path: Path,
) -> tuple[dict[object, object], list[object]] | None:
    return _parse_lockfile_v7(_read_lockfile(path))


def _parse_lockfile_v7(
    content: bytes | None,
) -> tuple[dict[object, object], list[object]] | None:
    if content is None:
        return None
    try:
        import yaml
    except ImportError:
        return None
    try:
        data = yaml.load(content, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except (ValueError, yaml.YAMLError):
        return None
    if not isinstance(data, dict) or data.get("version") != 7:
        return None
    environments = data.get("environments")
    records = data.get("packages")
    if not isinstance(environments, dict) or not isinstance(records, list):
        return None
    return environments, records


def _extract_locked_environment_sizes(
    environments: dict[object, object], records: list[object]
) -> dict[tuple[str, str], int]:
    pkg_sizes: dict[tuple[str, str], int] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        size = record.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            continue
        for kind in ("conda", "pypi"):
            loc = record.get(kind)
            if isinstance(loc, str):
                pkg_sizes[(kind, loc)] = size
    result: dict[tuple[str, str], int] = {}
    for env, spec in environments.items():
        platforms = spec.get("packages") if isinstance(spec, dict) else None
        if not isinstance(env, str) or not isinstance(platforms, dict):
            continue
        for platform, entries in platforms.items():
            if not isinstance(platform, str) or not isinstance(entries, list):
                continue
            total = 0
            for entry in entries:
                if not isinstance(entry, dict) or len(entry) != 1:
                    continue
                kind, loc = next(iter(entry.items()))
                if isinstance(kind, str) and isinstance(loc, str):
                    total += pkg_sizes.get((kind, loc), 0)
            if total > 0:
                result[(env, platform)] = total
    return result


def _extract_locked_conda_files(
    environments: dict[object, object],
) -> dict[tuple[str, str], frozenset[str]]:
    result: dict[tuple[str, str], frozenset[str]] = {}
    for env, spec in environments.items():
        platforms = spec.get("packages") if isinstance(spec, dict) else None
        if not isinstance(env, str) or not isinstance(platforms, dict):
            continue
        for platform, entries in platforms.items():
            if isinstance(platform, str) and isinstance(entries, list):
                result[env, platform] = frozenset(
                    entry["conda"].rsplit("/", 1)[-1]
                    for entry in entries
                    if isinstance(entry, dict) and isinstance(entry.get("conda"), str)
                )
    return result


def cached_locked_conda_files(
    path: Path, stamp: FileStamp
) -> dict[tuple[str, str], frozenset[str]]:
    """Exact conda package files (name-version-build) by (environment, platform)."""
    return _cached_lockfile_summary(_read_lockfile(path))[2]


def read_locked_environment_sizes(path: Path) -> dict[tuple[str, str], int]:
    """Total compressed package download bytes per (environment, platform) in a Pixi v7 lockfile."""
    loaded = _load_lockfile_v7(path)
    if loaded is None:
        return {}
    environments, records = loaded
    return _extract_locked_environment_sizes(environments, records)


def locked_environment_download_bytes(env: str, platform: str | None) -> int | None:
    """Locked download bytes for ``env`` on ``platform`` from the workspace's ``pixi.lock``."""
    import os

    from wgsextract_cli.core import runtime

    if not platform:
        return None
    candidates: list[Path] = []
    root = runtime.source_checkout_root()
    if root is not None:
        candidates.append(root / "pixi.lock")
    if inherited := os.environ.get("PIXI_PROJECT_MANIFEST"):
        candidates.append(Path(inherited).parent / "pixi.lock")
    candidates.append(Path.cwd() / "pixi.lock")
    lock_path = next((p for p in candidates if p.is_file()), None)
    if lock_path is None:
        return None
    stamp = file_stamp(lock_path)
    if stamp is None:
        return None
    sizes = cached_locked_environment_sizes(lock_path, stamp)
    platforms = (
        ("linux-64-cuda", platform)
        if env == "deepvariant" and platform == "linux-64"
        else (platform,)
    )
    for plat in platforms:
        if (total := sizes.get((env, plat))) is not None:
            return total
    return None


def _conda_name(location: str) -> str | None:
    filename = unquote(urlsplit(location).path.rsplit("/", 1)[-1])
    for extension in (".conda", ".tar.bz2"):
        if filename.endswith(extension):
            parts = filename.removesuffix(extension).rsplit("-", 2)
            if len(parts) == 3 and all(parts):
                return parts[0]
    return None


def _extract_locked_packages(
    environments: dict[object, object], records: list[object]
) -> dict[tuple[str, str], frozenset[str]]:
    names = {
        (kind, record[kind]): record["name"]
        for record in records
        if isinstance(record, dict) and isinstance(record.get("name"), str)
        for kind in ("conda", "pypi")
        if isinstance(record.get(kind), str)
    }

    def package_name(entry: object) -> str | None:
        if not isinstance(entry, dict) or len(entry) != 1:
            return None
        kind, location = next(iter(entry.items()))
        if not isinstance(location, str):
            return None
        if kind == "conda":
            try:
                return names.get((kind, location)) or _conda_name(location)
            except ValueError:
                return None
        if kind == "pypi" and (name := names.get((kind, location))):
            # `pixi list --json` uses the wheel-normalized distribution name.
            return re.sub(r"[-_.]+", "_", name).lower()
        return None

    result: dict[tuple[str, str], frozenset[str]] = {}
    for env, spec in environments.items():
        platforms = spec.get("packages") if isinstance(spec, dict) else None
        if not isinstance(env, str) or not isinstance(platforms, dict):
            continue
        for platform, entries in platforms.items():
            if not isinstance(platform, str) or not isinstance(entries, list):
                continue
            packages = [package_name(entry) for entry in entries]
            if None not in packages:
                result[env, platform] = frozenset(p for p in packages if p is not None)
    return result


def read_locked_packages(path: Path) -> dict[tuple[str, str], frozenset[str]]:
    """Package names by (environment, platform); omit entries Pixi must handle."""
    loaded = _load_lockfile_v7(path)
    if loaded is None:
        return {}
    environments, records = loaded
    return _extract_locked_packages(environments, records)


_DEFAULT_READ_LOCKED_PACKAGES = read_locked_packages
_DEFAULT_READ_LOCKED_ENVIRONMENT_SIZES = read_locked_environment_sizes
