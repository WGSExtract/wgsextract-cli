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
def cached_locked_packages(
    path: Path, stamp: FileStamp
) -> dict[tuple[str, str], frozenset[str]]:
    return read_locked_packages(path)


def _conda_name(location: str) -> str | None:
    filename = unquote(urlsplit(location).path.rsplit("/", 1)[-1])
    for extension in (".conda", ".tar.bz2"):
        if filename.endswith(extension):
            parts = filename.removesuffix(extension).rsplit("-", 2)
            if len(parts) == 3 and all(parts):
                return parts[0]
    return None


def read_locked_packages(path: Path) -> dict[tuple[str, str], frozenset[str]]:
    """Package names by (environment, platform); omit entries Pixi must handle."""
    try:
        import yaml
    except ImportError:
        return {}

    try:
        with path.open("rb") as stream:
            data = yaml.load(
                stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)
            )
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    if not isinstance(data, dict) or data.get("version") != 7:
        return {}
    environments = data.get("environments")
    records = data.get("packages")
    if not isinstance(environments, dict) or not isinstance(records, list):
        return {}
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
