"""Read-only lookups the server answers itself, over HTTP (``GET /v1/<name>``)
and MCP (tools of the same name): a result manifest, rows of a ``vcf export``
output, and sections of a ``report``. They read files in the allowed folders
and change nothing, so MCP offers them without ``--allow-jobs``.
"""

from __future__ import annotations

__lazy_modules__ = ["sqlite3"]

import csv
import errno
import gzip
import io
import json
import os
import re
import sqlite3
import stat
import sys
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import IO, Any, BinaryIO, Generic, TypeGuard, TypeVar, cast

from wgsextract_cli.core import acmg, personal_report
from wgsextract_cli.core import paths as core_paths
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.folder_scope import (
    is_network_path,
    normalize_windows_readlink_target,
)
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_reparse_link,
    online_only_message,
)
from wgsextract_cli.core.region_selection import region_coordinates
from wgsextract_cli.core.results import MANIFEST_SUFFIX
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_table import COLUMN_NAMES, COLUMNS, INTEGER, REAL
from wgsextract_cli.policy import load_default_policy

from . import online_only_approval
from .lookup_inputs import (
    CONFIDENCE_RANK,
    LookupInputs,
    ManifestInputs,
    ReportInputs,
    VariantInputs,
)
from .path_guard import PathGuard, RequestError
from .transport import VariantPage

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import open_windows_viewer

_FAR = 2**62
_TYPES = {c.name: c.type for c in COLUMNS}
_RSID = re.compile(r"rs\d+")
_TRUE = ("1", "true", "yes")
_FALSE = ("0", "false", "no")
_SIGNIFICANCE_SPLIT = re.compile(r"[/|,]")
_ACMG_COLUMNS = tuple(name for name in COLUMN_NAMES if name.startswith("acmg_"))
_QUERY_LIMITS = load_default_policy().limits.queries
DEFAULT_ROWS = _QUERY_LIMITS.default_rows
MAX_JSON_BYTES = _QUERY_LIMITS.max_json_bytes
MAX_SQLITE_BYTES = 256 * 1024 * 1024
MAX_PINNED_SQLITE_BYTES = 64 * 1024 * 1024
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_HEADER_BYTES = 100
MAX_SCAN_ROWS = _QUERY_LIMITS.max_scan_rows
MAX_SCAN_SECONDS = float(_QUERY_LIMITS.max_scan_seconds)
MAX_SQL_STEPS = _QUERY_LIMITS.max_sql_steps
_SQL_PROGRESS_INTERVAL = 1000
_MAX_TSV_LINE = _QUERY_LIMITS.max_tsv_line_bytes
_MTIME_DRIFT_NS = 1_000
InputT = TypeVar("InputT", bound=LookupInputs)


@dataclass(frozen=True)
class ArtifactIdentity:
    """Kernel stat identity pinning a saved-artifact lookup to one file object."""

    dev: int
    ino: int
    size: int
    mtime_ns: int

    def matches(self, info: os.stat_result) -> bool:
        if info.st_size != self.size:
            return False
        if abs(info.st_mtime_ns - self.mtime_ns) > _MTIME_DRIFT_NS:
            return False
        if self.dev == 0 and self.ino == 0:
            return False
        # The daemon sends a signed POSIX st_dev as uint64. st_ino is compared
        # whole: on ReFS it has 128 bits, and half of them prove nothing.
        mask = 0xFFFFFFFFFFFFFFFF
        return (info.st_dev & mask) == (self.dev & mask) and info.st_ino == self.ino


def _match_pinned_root(
    norm_path: Path, allowed_roots: Sequence[str]
) -> tuple[Path, tuple[str, ...]]:
    best_root: Path | None = None
    best_rel: tuple[str, ...] = ()
    for raw_root in allowed_roots:
        if not raw_root or "\0" in raw_root or is_network_path(raw_root):
            continue
        expanded_root = os.path.expanduser(raw_root)
        if "\0" in expanded_root or is_network_path(expanded_root):
            continue
        root = Path(os.path.normpath(os.path.abspath(expanded_root)))
        if sys.platform == "win32":
            norm_parts = tuple(p.casefold() for p in norm_path.parts)
            root_parts = tuple(p.casefold() for p in root.parts)
            if (
                len(norm_parts) > len(root_parts)
                and norm_parts[: len(root_parts)] == root_parts
            ):
                rel = norm_path.parts[len(root.parts) :]
                if best_root is None or len(root.parts) > len(best_root.parts):
                    best_root = root
                    best_rel = rel
        else:
            try:
                rel = norm_path.relative_to(root).parts
            except ValueError:
                continue
            if rel and (best_root is None or len(root.parts) > len(best_root.parts)):
                best_root = root
                best_rel = rel
    if best_root is None or not best_rel:
        raise RequestError(
            403, "path_not_allowed", "The saved file is no longer accessible."
        )
    return best_root, best_rel


def _verify_opened_identity(
    stream: BinaryIO, path: Path, expected: ArtifactIdentity
) -> os.stat_result:
    try:
        finfo = os.fstat(stream.fileno())
    except OSError:
        raise RequestError(
            409, "file_changed", "The saved file changed after this job finished."
        ) from None
    if not stat.S_ISREG(finfo.st_mode):
        raise RequestError(403, "not_regular", "Saved artifacts must be regular files.")
    if core_paths.is_cloud_offline(finfo):
        raise online_only_approval.OnlineOnlyRefused([path], changed=False)
    if not expected.matches(finfo):
        raise RequestError(
            409, "file_changed", "The saved file changed after this job finished."
        )
    return finfo


@contextmanager
def open_pinned_artifact(
    raw_path: str,
    allowed_roots: Sequence[str],
    expected: ArtifactIdentity,
) -> Iterator[BinaryIO]:
    """Open a receipt-authorized artifact without following symlinks and verify its identity."""
    if not raw_path or "\0" in raw_path or ".." in re.split(r"[\\/]", raw_path):
        raise RequestError(
            403, "path_not_allowed", "The saved file is no longer accessible."
        )
    expanded = os.path.expanduser(raw_path)
    if "\0" in expanded or is_network_path(raw_path) or is_network_path(expanded):
        raise RequestError(
            403, "path_not_allowed", "The saved file is no longer accessible."
        )
    norm_path = Path(os.path.normpath(expanded))
    if not norm_path.is_absolute():
        raise RequestError(
            403, "path_not_allowed", "The saved file is no longer accessible."
        )
    root, rel_parts = _match_pinned_root(norm_path, allowed_roots)

    if sys.platform == "win32":
        try:
            cm = open_windows_viewer(
                root, rel_parts, share_write=False, share_delete=False
            )
        except FileNotFoundError:
            raise RequestError(
                404, "not_found", "The saved file was moved or deleted."
            ) from None
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32:
                raise RequestError(
                    409,
                    "file_changed",
                    "The saved file is busy; close writers and retry.",
                ) from None
            raise RequestError(
                403, "path_not_allowed", "The saved file is no longer accessible."
            ) from None
        with cm as stream:
            _verify_opened_identity(stream, norm_path, expected)
            yield stream
        return

    if not (
        os.open in os.supports_dir_fd
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_NONBLOCK")
    ):
        raise RequestError(
            503,
            "viewer_unavailable",
            "This platform lacks safe directory-relative file opens.",
        )

    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec

    dir_fd = -1
    file_fd = -1
    stream_out: BinaryIO | None = None
    try:
        segments = [seg for seg in norm_path.parts if seg not in ("", "/")]
        if not segments:
            raise RequestError(
                403, "path_not_allowed", "The saved file is no longer accessible."
            )
        try:
            dir_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | cloexec)
            for seg in segments[:-1]:
                if seg in (".", ".."):
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        "The saved file is no longer accessible.",
                    )
                next_fd = os.open(seg, dir_flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            leaf = segments[-1]
            # Metadata-only pre-check refuses symlinks, non-regular files, and
            # cloud-offline placeholders before opening file data.
            pre_info = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(pre_info.st_mode):
                raise RequestError(
                    403, "path_not_allowed", "The saved file is no longer accessible."
                )
            if not stat.S_ISREG(pre_info.st_mode):
                raise RequestError(
                    403, "not_regular", "Saved artifacts must be regular files."
                )
            if core_paths.is_cloud_offline(pre_info):
                raise online_only_approval.OnlineOnlyRefused([norm_path], changed=False)
            file_fd = os.open(leaf, file_flags, dir_fd=dir_fd)
        except RequestError:
            raise
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise RequestError(
                    404, "not_found", "The saved file was moved or deleted."
                ) from None
            raise RequestError(
                403, "path_not_allowed", "The saved file is no longer accessible."
            ) from None

        os.close(dir_fd)
        dir_fd = -1
        stream_out = os.fdopen(file_fd, "rb")
        file_fd = -1
        _verify_opened_identity(stream_out, norm_path, expected)
        yield stream_out
    finally:
        if stream_out is not None:
            stream_out.close()
        if file_fd >= 0:
            os.close(file_fd)
        if dir_fd >= 0:
            os.close(dir_fd)


@dataclass(frozen=True)
class Query(Generic[InputT]):
    """A lookup: MCP tool ``name``, HTTP ``GET /v1/<route>``."""

    name: str
    route: str
    summary: str
    inputs: type[InputT]
    answer: Callable[[PathGuard, InputT], Mapping[str, object]]

    @property
    def properties(self) -> dict[str, dict[str, object]]:
        return self.inputs.properties()

    @property
    def required(self) -> tuple[str, ...]:
        return self.inputs.required()

    @property
    def schema(self) -> dict[str, object]:
        return self.inputs.schema()

    def run(
        self, guard: PathGuard, arguments: Mapping[str, object]
    ) -> dict[str, object]:
        return dict(self.answer(guard, self.inputs.parse(arguments)))

    def from_query_string(self, query: Mapping[str, list[str]]) -> dict[str, object]:
        """HTTP query parameters as JSON values of this query's schema."""
        arguments: dict[str, object] = {}
        properties = self.properties
        for name, values in query.items():
            spec = properties.get(name)
            if spec is not None and spec["type"] == "array":
                # Comma-separated, repeated, or both.
                arguments[name] = [v for text in values for v in text.split(",") if v]
                continue
            if not values:
                raise RequestError(400, "usage", f"{name} must have a value.")
            value = values[-1]
            if spec is None:
                arguments[name] = value
            elif spec["type"] == "integer":
                try:
                    arguments[name] = int(value)
                except ValueError:
                    raise RequestError(
                        400, "usage", f"{name} must be an integer."
                    ) from None
            elif spec["type"] == "boolean":
                text = value.lower()
                if text not in _TRUE + _FALSE:
                    raise RequestError(400, "usage", f"{name} must be true or false.")
                arguments[name] = text in _TRUE
            else:
                arguments[name] = value
        return arguments


def _path(guard: PathGuard, arguments: LookupInputs) -> Path:
    text = arguments.path
    guard.check_path("path", text)
    return Path(os.path.expanduser(text))


def _read_json_stream(
    stream: BinaryIO, path: Path, expected: ArtifactIdentity | None = None
) -> object:
    try:
        data = stream.read(MAX_JSON_BYTES + 1)
        if len(data) > MAX_JSON_BYTES:
            raise RequestError(413, "too_large", "JSON files are limited to 16 MiB.")
        if expected is not None:
            _verify_opened_identity(stream, path, expected)
        value: object = json.loads(data.decode("utf-8"))
        return value
    except RequestError:
        raise
    except (OSError, ValueError, RecursionError) as e:
        raise RequestError(404, "unreadable", f"Can't read {path}: {e}") from None


@contextmanager
def open_lookup_dir(path: Path) -> Iterator[int | Path]:
    dir_fd: int | None = None
    if (
        sys.platform != "win32"
        and os.open in os.supports_dir_fd
        and hasattr(os, "O_DIRECTORY")
    ):
        try:
            dir_fd = os.open(
                path,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0),
            )
        except OSError:
            dir_fd = None
    try:
        yield dir_fd if dir_fd is not None else path
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


@contextmanager
def open_lookup_file(
    path: Path,
    *,
    permission_error: tuple[int, str] = (404, "unreadable"),
) -> Iterator[BinaryIO]:
    """Open a regular lookup file without materializing cloud-offline files or following FIFOs."""
    if sys.platform != "win32" and os.open in os.supports_dir_fd:
        cloexec = getattr(os, "O_CLOEXEC", 0)
        file_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | cloexec
        )
        with open_lookup_dir(path.parent) as directory:
            try:
                if isinstance(directory, int):
                    pre = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                else:
                    pre = os.lstat(path)
            except FileNotFoundError:
                raise RequestError(404, "not_found", f"No such file: {path}.") from None
            except OSError as exc:
                if dataless_read_refused(exc):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    ) from None
                if exc.errno in (errno.EACCES, errno.EPERM):
                    raise RequestError(
                        permission_error[0],
                        permission_error[1],
                        f"Can't read {path}: {exc}",
                    ) from None
                raise RequestError(
                    404, "unreadable", f"Can't read {path}: {exc}"
                ) from None
            if core_paths.is_cloud_offline(pre):
                raise RequestError(409, "file_online_only", online_only_message(path))
            if not stat.S_ISREG(pre.st_mode):
                raise RequestError(403, "not_regular", f"{path} is not a regular file.")
            try:
                if isinstance(directory, int):
                    fd = os.open(path.name, file_flags, dir_fd=directory)
                else:
                    fd = os.open(path, file_flags)
            except FileNotFoundError:
                raise RequestError(404, "not_found", f"No such file: {path}.") from None
            except OSError as exc:
                if dataless_read_refused(exc):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    ) from None
                if exc.errno == errno.ELOOP:
                    raise RequestError(
                        403, "path_not_allowed", f"{path} is not a regular file."
                    ) from None
                if exc.errno in (errno.EACCES, errno.EPERM):
                    raise RequestError(
                        permission_error[0],
                        permission_error[1],
                        f"Can't read {path}: {exc}",
                    ) from None
                raise RequestError(
                    404, "unreadable", f"Can't read {path}: {exc}"
                ) from None
            try:
                finfo = os.fstat(fd)
            except OSError as exc:
                os.close(fd)
                raise RequestError(
                    404, "unreadable", f"Can't read {path}: {exc}"
                ) from None
            if core_paths.is_cloud_offline(finfo):
                os.close(fd)
                raise RequestError(409, "file_online_only", online_only_message(path))
            if not stat.S_ISREG(finfo.st_mode):
                os.close(fd)
                raise RequestError(403, "not_regular", f"{path} is not a regular file.")
            stream = os.fdopen(fd, "rb")
            try:
                yield stream
            finally:
                stream.close()
        return

    if sys.platform == "win32":
        with open_lookup_dir(path.parent):
            try:
                pre = os.lstat(path)
            except FileNotFoundError:
                raise RequestError(404, "not_found", f"No such file: {path}.") from None
            except OSError as exc:
                if dataless_read_refused(exc):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    ) from None
                if exc.errno in (errno.EACCES, errno.EPERM):
                    raise RequestError(
                        permission_error[0],
                        permission_error[1],
                        f"Can't read {path}: {exc}",
                    ) from None
                raise RequestError(
                    404, "unreadable", f"Can't read {path}: {exc}"
                ) from None
            if core_paths.is_cloud_offline(pre):
                raise RequestError(409, "file_online_only", online_only_message(path))
            if not stat.S_ISREG(pre.st_mode):
                raise RequestError(403, "not_regular", f"{path} is not a regular file.")
            try:
                with open_windows_viewer(
                    path.parent,
                    (path.name,),
                    share_write=False,
                    share_delete=False,
                    check_offline=True,
                ) as stream:
                    yield stream
            except OnlineOnlyError:
                raise RequestError(
                    409, "file_online_only", online_only_message(path)
                ) from None
            except FileNotFoundError:
                raise RequestError(404, "not_found", f"No such file: {path}.") from None
            except OSError as exc:
                if dataless_read_refused(exc):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    ) from None
                if getattr(exc, "winerror", None) == 32:
                    raise RequestError(
                        409, "file_changed", f"{path} is busy; close writers and retry."
                    ) from None
                if exc.errno in (errno.EACCES, errno.EPERM):
                    raise RequestError(
                        permission_error[0],
                        permission_error[1],
                        f"Can't read {path}: {exc}",
                    ) from None
                raise RequestError(
                    404, "unreadable", f"Can't read {path}: {exc}"
                ) from None
        return

    try:
        pre = os.lstat(path)
    except FileNotFoundError:
        raise RequestError(404, "not_found", f"No such file: {path}.") from None
    except OSError as exc:
        if dataless_read_refused(exc):
            raise RequestError(
                409, "file_online_only", online_only_message(path)
            ) from None
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise RequestError(
                permission_error[0],
                permission_error[1],
                f"Can't read {path}: {exc}",
            ) from None
        raise RequestError(404, "unreadable", f"Can't read {path}: {exc}") from None
    if core_paths.is_cloud_offline(pre):
        raise RequestError(409, "file_online_only", online_only_message(path))
    if not stat.S_ISREG(pre.st_mode):
        raise RequestError(403, "not_regular", f"{path} is not a regular file.")
    try:
        with path.open("rb") as stream:
            yield stream
    except FileNotFoundError:
        raise RequestError(404, "not_found", f"No such file: {path}.") from None
    except OSError as exc:
        if dataless_read_refused(exc):
            raise RequestError(
                409, "file_online_only", online_only_message(path)
            ) from None
        if getattr(exc, "winerror", None) == 32:
            raise RequestError(
                409, "file_changed", f"{path} is busy; close writers and retry."
            ) from None
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise RequestError(
                permission_error[0],
                permission_error[1],
                f"Can't read {path}: {exc}",
            ) from None
        raise RequestError(404, "unreadable", f"Can't read {path}: {exc}") from None


def _read_json(path: Path) -> object:
    try:
        with open_lookup_file(path) as stream:
            return _read_json_stream(stream, path)
    except RequestError:
        raise
    except (OSError, ValueError, RecursionError) as e:
        if isinstance(e, OSError) and dataless_read_refused(e):
            raise RequestError(
                409, "file_online_only", online_only_message(path)
            ) from None
        raise RequestError(404, "unreadable", f"Can't read {path}: {e}") from None


# Manifests -------------------------------------------------------------------


def _is_object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def _format_manifest(
    path: Path, document: object, arguments: ManifestInputs
) -> dict[str, object]:
    if not _is_object(document) or document.get("schema") != RESULT_SCHEMA:
        raise RequestError(400, "usage", f"{path} is not a {RESULT_SCHEMA} manifest.")
    if not arguments.full:
        document.pop("provenance", None)
    return document


def read_manifest(guard: PathGuard, arguments: ManifestInputs) -> dict[str, object]:
    path = _path(guard, arguments)
    if not path.name.endswith(MANIFEST_SUFFIX):
        raise RequestError(
            400, "usage", f"path must be a result manifest (*{MANIFEST_SUFFIX})."
        )
    return _format_manifest(path, _read_json(path), arguments)


def read_manifest_from_stream(
    stream: BinaryIO,
    path: Path,
    arguments: ManifestInputs,
    expected: ArtifactIdentity,
) -> dict[str, object]:
    if not path.name.endswith(MANIFEST_SUFFIX):
        raise RequestError(
            400, "usage", f"path must be a result manifest (*{MANIFEST_SUFFIX})."
        )
    return _format_manifest(path, _read_json_stream(stream, path, expected), arguments)


# Variants --------------------------------------------------------------------


def _region(text: str) -> tuple[str, int, int]:
    try:
        chrom, start, end = region_coordinates(text)
    except ValueError as exc:
        raise RequestError(400, "usage", f"Invalid region {text!r}: {exc}") from exc
    # Beyond any chromosome, and within SQLite's integers.
    return chrom, min(start, _FAR), min(end if end is not None else _FAR, _FAR)


def _typed(name: str, text: str) -> str | int | float | None:
    if text == "":
        return None
    kind = _TYPES.get(name)
    try:
        if kind == INTEGER:
            return int(text)
        if kind == REAL:
            return float(text)
    except ValueError:
        return text
    return text


def _query_limit() -> RequestError:
    return RequestError(
        400,
        "query_limit",
        "Variant query exceeded its scan budget. Try an indexed gene or region "
        "filter on the SQLite variant table.",
    )


def _iter_tsv_text(text_stream: io.TextIOBase) -> Iterator[tuple[int, dict[str, Any]]]:
    def lines() -> Iterator[str]:
        while line := text_stream.readline(_MAX_TSV_LINE + 1):
            if len(line.encode("utf-8")) > _MAX_TSV_LINE:
                raise _query_limit()
            yield line

    reader = csv.reader(lines(), delimiter="\t", quoting=csv.QUOTE_NONE)
    header = next(reader, [])
    for number, values in enumerate(reader, 1):
        yield (
            number,
            {k: _typed(k, v) for k, v in zip(header, values, strict=False)},
        )


def _tsv_rows(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    with open_lookup_file(path) as stream:
        yield from _tsv_rows_from_stream(
            stream, gzipped=path.name.lower().endswith(".gz")
        )


def _tsv_rows_from_stream(
    stream: BinaryIO, *, gzipped: bool
) -> Iterator[tuple[int, dict[str, Any]]]:
    gz_stream = gzip.GzipFile(fileobj=stream, mode="rb") if gzipped else None
    raw_stream: IO[bytes] = (
        cast("IO[bytes]", gz_stream) if gz_stream is not None else stream
    )
    text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8", newline="")
    try:
        yield from _iter_tsv_text(text_stream)
    finally:
        try:
            text_stream.detach()
        except (ValueError, OSError):
            pass
        if gz_stream is not None:
            gz_stream.close()


def _parquet_rows_from_source(
    source: Path | BinaryIO, path: Path, columns: set[str]
) -> Iterator[tuple[int, dict[str, Any]]]:
    from wgsextract_cli.core.table_writer import require_pyarrow

    try:
        pq = require_pyarrow()
    except WGSExtractError as e:
        raise RequestError(400, "usage", str(e)) from None
    from pyarrow import ArrowException

    number = 0
    try:
        with pq.ParquetFile(source) as parquet:
            present = [name for name in parquet.schema_arrow.names if name in columns]
            for batch in parquet.iter_batches(
                batch_size=1024, columns=present, use_threads=False
            ):
                for row in batch.to_pylist():
                    number += 1
                    yield number, row
    except ArrowException as e:
        raise RequestError(400, "usage", f"Can't read {path}: {e}") from None


def _parquet_rows(
    path: Path, columns: set[str]
) -> Iterator[tuple[int, dict[str, Any]]]:
    with open_lookup_file(path) as stream:
        yield from _parquet_rows_from_source(stream, path, columns)


def _json_value(value: Any) -> Any:
    """SQLite's typing is per value: a BLOB (or anything else that isn't
    JSON) in any column is returned as text."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _iter_sqlite_connection(
    db: sqlite3.Connection,
    path: Path,
    after: int,
    where: list[str],
    values: list[Any],
    deadline: float,
) -> Iterator[tuple[int, dict[str, Any]]]:
    steps = 0
    stopped = False

    def interrupt() -> int:
        nonlocal steps, stopped
        steps += _SQL_PROGRESS_INTERVAL
        stopped = steps >= MAX_SQL_STEPS or monotonic() >= deadline
        return int(stopped)

    try:
        db.set_progress_handler(interrupt, _SQL_PROGRESS_INTERVAL)
        db.row_factory = sqlite3.Row
        sql = " AND ".join(["rowid > ?", *where])
        for row in db.execute(
            f"SELECT rowid, * FROM variants WHERE {sql} ORDER BY rowid",  # noqa: S608
            [after, *values],
        ):
            values_ = {k: _json_value(v) for k, v in dict(row).items()}
            yield values_.pop("rowid"), values_
    except sqlite3.Error as e:
        if stopped:
            raise _query_limit() from None
        raise RequestError(
            400, "usage", f"{path} isn't a variant database: {e}"
        ) from None
    finally:
        db.close()


def _refuse_live_wal(canonical: Path, pinned: os.stat_result | None) -> None:
    """Refuse a SQLite database that has a non-empty regular -wal sidecar."""
    wal_name = f"{canonical.name}-wal"
    with open_lookup_dir(canonical.parent) as directory:
        if isinstance(directory, int):
            if pinned is not None:
                try:
                    current = os.stat(
                        canonical.name, dir_fd=directory, follow_symlinks=False
                    )
                except OSError:
                    raise RequestError(
                        409, "file_changed", f"{canonical} changed while opening."
                    ) from None
                if is_reparse_link(current) or not os.path.samestat(pinned, current):
                    raise RequestError(
                        409, "file_changed", f"{canonical} changed while opening."
                    )
            try:
                wal_info = os.stat(wal_name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return
            except OSError:
                raise RequestError(
                    409,
                    "sqlite_wal_active",
                    f"{canonical} has an unreadable WAL sidecar ({wal_name}); "
                    "checkpoint or export it before querying.",
                ) from None
        else:
            try:
                wal_info = (directory / wal_name).lstat()
            except FileNotFoundError:
                return
            except OSError:
                raise RequestError(
                    409,
                    "sqlite_wal_active",
                    f"{canonical} has an unreadable WAL sidecar ({wal_name}); "
                    "checkpoint or export it before querying.",
                ) from None
    if is_reparse_link(wal_info):
        return
    if stat.S_ISREG(wal_info.st_mode) and wal_info.st_size > 0:
        raise RequestError(
            409,
            "sqlite_wal_active",
            f"{canonical} has an uncheckpointed WAL file ({wal_name}); "
            "checkpoint or export it before querying.",
        )


def _sqlite_snapshot(path: Path) -> bytes:
    """Read a bounded snapshot directly from the pinned SQLite file descriptor."""
    try:
        cm = open_lookup_file(path, permission_error=(400, "usage"))
        raw = cm.__enter__()
    except RequestError as exc:
        if exc.code == "file_changed":
            try:
                canonical = path.resolve(strict=True)
            except OSError:
                raise exc from None
            try:
                _refuse_live_wal(canonical, pinned=None)
            except RequestError as wal_exc:
                if wal_exc.code == "sqlite_wal_active":
                    raise wal_exc from None
        raise
    try:
        pinned = os.fstat(raw.fileno())
        if pinned.st_size > MAX_SQLITE_BYTES:
            limit_mib = MAX_SQLITE_BYTES // (1024 * 1024)
            raise RequestError(
                413,
                "too_large",
                f"SQLite variant tables are limited to {limit_mib} MiB.",
            )
        try:
            canonical = path.resolve(strict=True)
        except OSError:
            raise RequestError(404, "not_found", f"No variant table {path}.") from None
        _refuse_live_wal(canonical, pinned)
        data = bytearray(raw.read(MAX_SQLITE_BYTES + 1))
        if len(data) > MAX_SQLITE_BYTES:
            limit_mib = MAX_SQLITE_BYTES // (1024 * 1024)
            raise RequestError(
                413,
                "too_large",
                f"SQLite variant tables are limited to {limit_mib} MiB.",
            )
        after = os.fstat(raw.fileno())
        if (
            after.st_size != len(data)
            or after.st_size != pinned.st_size
            or after.st_mtime_ns != pinned.st_mtime_ns
        ):
            raise RequestError(409, "file_changed", f"{path} changed while reading.")
        if len(data) < _SQLITE_HEADER_BYTES or data[:16] != _SQLITE_MAGIC:
            raise RequestError(400, "usage", f"{path} isn't a variant database.")
        if data[18] == 2 or data[19] == 2:
            _refuse_live_wal(canonical, pinned)
            data[18] = 1
            data[19] = 1
        return bytes(data)
    finally:
        cm.__exit__(None, None, None)


def _sqlite_rows(
    path: Path, after: int, where: list[str], values: list[Any], deadline: float
) -> Iterator[tuple[int, dict[str, Any]]]:
    snapshot = _sqlite_snapshot(path)
    db = sqlite3.connect(":memory:")
    deserialize = getattr(db, "deserialize", None)
    if not callable(deserialize):
        db.close()
        raise RequestError(
            501,
            "unsupported_format",
            "SQLite variant database cannot be read safely through a pinned handle.",
        )
    try:
        deserialize(snapshot)
        db.execute("PRAGMA query_only = ON")
    except (sqlite3.Error, ValueError) as e:
        db.close()
        raise RequestError(
            400, "usage", f"{path} isn't a variant database: {e}"
        ) from None
    yield from _iter_sqlite_connection(db, path, after, where, values, deadline)


def _sqlite_rows_from_stream(
    stream: BinaryIO,
    path: Path,
    expected: ArtifactIdentity,
    after: int,
    where: list[str],
    values: list[Any],
    deadline: float,
) -> Iterator[tuple[int, dict[str, Any]]]:
    finfo = _verify_opened_identity(stream, path, expected)
    if finfo.st_size > MAX_PINNED_SQLITE_BYTES:
        raise RequestError(
            413,
            "too_large",
            "Saved SQLite variant database exceeds the handle-pinned lookup limit.",
        )
    db = sqlite3.connect(":memory:")
    deserialize = getattr(db, "deserialize", None)
    if not callable(deserialize):
        db.close()
        raise RequestError(
            501,
            "unsupported_format",
            "Saved SQLite variant database cannot be read safely through a pinned handle.",
        )
    try:
        data = stream.read(MAX_PINNED_SQLITE_BYTES + 1)
        if len(data) > MAX_PINNED_SQLITE_BYTES:
            db.close()
            raise RequestError(
                413,
                "too_large",
                "Saved SQLite variant database exceeds the handle-pinned lookup limit.",
            )
        _verify_opened_identity(stream, path, expected)
        deserialize(data)
        db.execute("PRAGMA query_only = ON")
    except RequestError:
        db.close()
        raise
    except (OSError, sqlite3.Error, ValueError) as e:
        db.close()
        raise RequestError(
            400, "usage", f"{path} isn't a variant database: {e}"
        ) from None
    yield from _iter_sqlite_connection(db, path, after, where, values, deadline)


def _run_variant_query(
    path: Path,
    arguments: VariantInputs,
    *,
    stream: BinaryIO | None = None,
    expected: ArtifactIdentity | None = None,
) -> VariantPage:
    deadline = monotonic() + MAX_SCAN_SECONDS
    gene = arguments.gene
    rsid = arguments.rsid
    if rsid is not None and not _RSID.fullmatch(rsid):
        raise RequestError(400, "usage", f"rsid {rsid!r} isn't an rsID (rs123).")
    region = _region(arguments.region) if arguments.region else None
    clinvar = (arguments.clinvar or "").lower()
    least = CONFIDENCE_RANK.get(arguments.min_confidence or "", -1)
    limit = arguments.limit or DEFAULT_ROWS
    cursor = arguments.cursor or "0"
    # ASCII digits only (str.isdigit accepts "²"), within SQLite's integers.
    if not re.fullmatch(r"[0-9]{1,19}", cursor) or int(cursor) > _FAR:
        raise RequestError(400, "usage", "cursor must be a next_cursor value.")
    after = int(cursor)

    def keep(row: Mapping[str, object]) -> bool:
        if gene is not None and row.get("gene") != gene:
            return False
        if rsid is not None and rsid not in str(row.get("rsid") or "").split(";"):
            return False
        if region is not None:
            chrom, start, end = region
            pos = row.get("pos")
            if row.get("chrom") != chrom or not isinstance(pos, int):
                return False
            if not start <= pos <= end:
                return False
        if clinvar:
            terms = _SIGNIFICANCE_SPLIT.split(
                str(row.get("clinvar_significance") or "")
            )
            if clinvar not in (t.lower() for t in terms):
                return False
        rank = CONFIDENCE_RANK.get(str(row.get("confidence") or ""), -1)
        return least < 0 or rank >= least

    wanted = arguments.columns or COLUMN_NAMES
    name = path.name.lower()
    if name.endswith(".sqlite"):
        # Narrow with the database's indexes; keep() decides. An rsID can be
        # one of several in a cell (rs1;rs2), so that filter scans the table.
        where: list[str] = []
        values: list[Any] = []
        if gene is not None:
            where.append("gene = ?")
            values.append(gene)
        if rsid is not None:
            where.append("rsid LIKE ?")
            values.append(f"%{rsid}%")
        if region is not None:
            where.append("chrom = ? AND pos BETWEEN ? AND ?")
            values.extend(region)
        if stream is not None:
            assert expected is not None
            rows = _sqlite_rows_from_stream(
                stream, path, expected, after, where, values, deadline
            )
        else:
            rows = _sqlite_rows(path, after, where, values, deadline)
    elif name.endswith(".parquet"):
        columns = set(wanted)
        if gene is not None:
            columns.add("gene")
        if rsid is not None:
            columns.add("rsid")
        if region is not None:
            columns.update(("chrom", "pos"))
        if clinvar:
            columns.add("clinvar_significance")
        if least >= 0:
            columns.add("confidence")
        if stream is not None:
            rows = _parquet_rows_from_source(stream, path, columns)
        else:
            rows = _parquet_rows(path, columns)
    elif name.endswith((".tsv", ".tsv.gz")):
        if stream is not None:
            rows = _tsv_rows_from_stream(stream, gzipped=name.endswith(".gz"))
        else:
            rows = _tsv_rows(path)
    else:
        raise RequestError(
            400,
            "usage",
            "path must be a vcf export output: *_variants.tsv, .parquet or .sqlite.",
        )
    found: list[dict[str, object]] = []
    next_cursor = None
    last = after
    try:
        for scanned, (number, row) in enumerate(rows, 1):
            if scanned > MAX_SCAN_ROWS or monotonic() >= deadline:
                raise _query_limit()
            if number <= after or not keep(row):
                continue
            if len(found) == limit:
                next_cursor = str(last)
                break
            found.append({k: row[k] for k in wanted if row.get(k) not in (None, "")})
            last = number
        if monotonic() >= deadline:
            raise _query_limit()
        if stream is not None and expected is not None:
            _verify_opened_identity(stream, path, expected)
    except RequestError:
        raise
    except (OSError, EOFError, ValueError, csv.Error, zlib.error) as e:
        raise RequestError(400, "usage", f"Can't read {path}: {e}") from None
    finally:
        close = getattr(rows, "close", None)
        if close:
            close()
    page: VariantPage = {"path": str(path), "rows": found, "next_cursor": next_cursor}
    if any(key in row for row in found for key in _ACMG_COLUMNS):
        page["disclaimer"] = acmg.DISCLAIMER
    return page


def query_variants(guard: PathGuard, arguments: VariantInputs) -> VariantPage:
    path = _path(guard, arguments)
    if not path.is_file():
        raise RequestError(404, "not_found", f"No variant table {path}.")
    return _run_variant_query(path, arguments)


def query_variants_from_stream(
    stream: BinaryIO,
    path: Path,
    arguments: VariantInputs,
    expected: ArtifactIdentity,
) -> VariantPage:
    return _run_variant_query(path, arguments, stream=stream, expected=expected)


# Report ----------------------------------------------------------------------

_REPORT_SUFFIX = "_personal_report.json"


def _report_file(guard: PathGuard, path: Path) -> Path:
    try:
        is_dir = stat.S_ISDIR(os.stat(path).st_mode)
    except OSError:
        is_dir = False
    if not is_dir:
        return path
    newest: tuple[tuple[float, str], Path] | None = None
    with open_lookup_dir(path) as directory:
        try:
            with os.scandir(directory) as listing:
                for entry in listing:
                    if not entry.name.endswith(_REPORT_SUFFIX):
                        continue
                    candidate = path / entry.name
                    try:
                        if isinstance(directory, int):
                            info = os.stat(
                                entry.name, dir_fd=directory, follow_symlinks=False
                            )
                        else:
                            info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_reparse_link(info):
                        # Refuse out-of-scope symlinks without calling stat() on their target;
                        # skip in-scope or in-scope dangling symlinks rather than following them.
                        if not guard.allows(candidate):
                            in_scope_dangling = False
                            if stat.S_ISLNK(info.st_mode):
                                try:
                                    raw_target = normalize_windows_readlink_target(
                                        os.readlink(entry.name, dir_fd=directory)
                                        if isinstance(directory, int)
                                        else os.readlink(candidate)
                                    )
                                except OSError:
                                    raw_target = ""
                                if (
                                    raw_target
                                    and "\0" not in raw_target
                                    and not is_network_path(raw_target)
                                ):
                                    lexical_target = (
                                        raw_target
                                        if os.path.isabs(raw_target)
                                        else os.path.normpath(
                                            os.path.join(str(path), raw_target)
                                        )
                                    )
                                    in_scope_dangling = guard.allows(lexical_target)
                            if not in_scope_dangling:
                                guard.check_path("path", candidate)
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    key = (info.st_mtime, str(candidate))
                    if newest is None or key > newest[0]:
                        newest = (key, candidate)
        except OSError:
            newest = None
    if newest is None:
        raise RequestError(
            404,
            "no_report",
            f"{path} has no report; run the report operation on it first.",
        )
    chosen = newest[1]
    guard.check_path("path", chosen)
    return chosen


def _format_report_section(
    path: Path, document: object, arguments: ReportInputs
) -> dict[str, object]:
    if not _is_object(document) or document.get("schema") != (
        personal_report.SCHEMA_ID
    ):
        raise RequestError(
            400, "usage", f"{path} is not a {personal_report.SCHEMA_ID} report."
        )
    sections = document.get("sections", {})
    if not _is_object(sections) or not all(_is_object(s) for s in sections.values()):
        raise RequestError(400, "usage", f"{path} has malformed report sections.")
    section_objects = {
        key: section for key, section in sections.items() if _is_object(section)
    }
    head: dict[str, object] = {
        "path": str(path),
        "generated": document.get("generated"),
        "sample": document.get("sample"),
        "disclaimer": document.get("disclaimer"),
    }
    name = arguments.section
    if not name:
        return {
            **head,
            "sections": {
                key: {"status": s.get("status"), "summary": s.get("summary")}
                for key, s in section_objects.items()
            },
        }
    if name not in section_objects:
        raise RequestError(
            404,
            "no_section",
            f"No section {name!r}; the report has {', '.join(section_objects)}.",
        )
    return {**head, "section": name, **section_objects[name]}


def report_section(guard: PathGuard, arguments: ReportInputs) -> dict[str, object]:
    path = _report_file(guard, _path(guard, arguments))
    return _format_report_section(path, _read_json(path), arguments)


def report_section_from_stream(
    stream: BinaryIO,
    path: Path,
    arguments: ReportInputs,
    expected: ArtifactIdentity,
) -> dict[str, object]:
    return _format_report_section(
        path, _read_json_stream(stream, path, expected), arguments
    )


LookupQuery = Query[ManifestInputs] | Query[VariantInputs] | Query[ReportInputs]
QUERIES: dict[str, LookupQuery] = {
    q.name: q
    for q in (
        Query[ManifestInputs](
            "read_manifest",
            "manifest",
            "Read a result manifest (*.manifest.json) a WGS Extract command "
            "wrote: its outputs, metrics, warnings and details.",
            ManifestInputs,
            read_manifest,
        ),
        Query[VariantInputs](
            "query_variants",
            "variants",
            "Look up a sample's variants in a `vcf export` output (*_variants "
            ".sqlite, .tsv or .parquet) by gene, rsID, region, ClinVar "
            "significance or confidence. Returns at most `limit` rows and a "
            "next_cursor to continue. A page with automated ACMG classes "
            "(acmg_* columns, research only) carries their disclaimer.",
            VariantInputs,
            query_variants,
        ),
        Query[ReportInputs](
            "report_section",
            "report",
            "Read a sample's personal report (from the report make operation): each "
            "section's status and summary, or one section in full.",
            ReportInputs,
            report_section,
        ),
    )
}
