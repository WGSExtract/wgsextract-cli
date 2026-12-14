"""Safe, bounded reading of local reference metadata files (e.g. ``.fai`` indexes).

Isolated from ``ref_library.assets`` so low-level callers such as
``core.alignment.memory`` do not pull in reference-library catalog, variant-file,
and resolver layers.
"""

from __future__ import annotations

import errno
import io
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import BinaryIO, NamedTuple

from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.dataless_io import (
    with_dataless_materialization,
    without_dataless_materialization,
)
from wgsextract_cli.core.paths import (
    PathInput,
    append_suffix,
    dataless_read_refused,
    is_cloud_offline,
)

if sys.platform == "win32":
    from wgsextract_cli.core import windows_no_reparse as _windows_no_reparse
else:
    _windows_no_reparse = None

MAX_INDEX_BYTES = 8 << 20


class ReferenceProbe(NamedTuple):
    """Metadata bounds: open no oversized or nonregular index or manifest,
    and select only from complete listings of up to ``max_entries`` entries.
    Raise :class:`ReferenceProbeLimit` rather than skipping a candidate.
    ``max_index_bytes=None`` keeps execution's streaming metadata reads."""

    max_index_bytes: int | None = MAX_INDEX_BYTES
    max_entries: int = 256


# Retry entry-limited searches with a complete listing (islice takes one more
# than the bound), while still bounding metadata reads.
DISCLOSURE_PROBE = ReferenceProbe(max_entries=sys.maxsize - 1)


class ReferenceProbeLimit(Exception):
    """A reference index or folder ``path`` beyond the probe's bounds, or an
    input VCF whose build only its records tell."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is beyond the reference probe's bounds")
        self.path = path


def _raise_if_metadata_refused(
    error: OSError, path: Path, probe: ReferenceProbe | None
) -> None:
    if probe is not None and dataless_read_refused(error):
        raise ReferenceProbeLimit(path) from error


@contextmanager
def _open_pinned_regular_binary(
    path: Path,
    probe: ReferenceProbe | None,
    *,
    allow_online_only: bool = False,
) -> Iterator[BinaryIO]:
    """Open an authorized reference metadata file through a pinned parent without
    following symlinks, verifying the opened FD is a local regular file and holding
    the no-materialization guard active through resolution and unapproved reads."""
    max_bytes = probe.max_index_bytes if probe is not None else None
    with without_dataless_materialization():
        resolved = read_scope.resolve_allowed(path)
        if (
            resolved is None
            or not online_only.may_read(path)
            or not online_only.may_read(resolved)
        ):
            raise OSError(
                errno.EACCES, "reference metadata path not allowed", str(path)
            )
        approved = (not online_only.is_local_reads_only()) and (
            allow_online_only
            or execution_context.has_online_only_approval(path)
            or execution_context.has_online_only_approval(resolved)
        )
        if not approved and execution_context.is_unapproved_online_only(resolved):
            raise OSError(errno.EACCES, "reference metadata is online-only", str(path))

        read_guard = with_dataless_materialization() if approved else nullcontext()
        with read_guard:
            if _windows_no_reparse is not None:
                if not _windows_no_reparse.on_local_drive(resolved):
                    raise OSError(
                        errno.EACCES,
                        "non-local reference metadata path refused",
                        str(path),
                    )
                anchor = Path(f"{resolved.drive}\\")
                parts = tuple(resolved.parts[1:])
                with _windows_no_reparse.open_windows_viewer(
                    anchor,
                    parts,
                    share_write=True,
                    share_delete=True,
                    check_offline=not approved,
                ) as stream:
                    fd_info = os.fstat(stream.fileno())
                    if stat.S_ISDIR(fd_info.st_mode):
                        raise IsADirectoryError(path)
                    if not stat.S_ISREG(fd_info.st_mode):
                        if max_bytes is not None:
                            raise ReferenceProbeLimit(path)
                        raise OSError(errno.EINVAL, "not a regular file", str(path))
                    if not approved and is_cloud_offline(fd_info):
                        raise OSError(errno.EACCES, "online-only file", str(path))
                    if max_bytes is not None and fd_info.st_size > max_bytes:
                        raise ReferenceProbeLimit(path)
                    yield stream
                return

            cloexec = getattr(os, "O_CLOEXEC", 0)
            o_directory = getattr(os, "O_DIRECTORY", 0)
            o_nofollow = getattr(os, "O_NOFOLLOW", 0)
            o_nonblock = getattr(os, "O_NONBLOCK", 0)
            # Conda-forge Python on macOS may omit os.O_SEARCH even though XNU supports it
            # (O_EXEC | O_DIRECTORY = 0x40100000); use it so 0o111 ancestor dirs open safely.
            dir_search = getattr(
                os,
                "O_SEARCH",
                0x40100000
                if sys.platform == "darwin"
                else getattr(os, "O_PATH", os.O_RDONLY),
            )
            if not (os.open in os.supports_dir_fd and o_directory and o_nofollow):
                raise OSError(
                    errno.ENOSYS, "pinned directory open unavailable", str(path)
                )

            segments = [seg for seg in resolved.parts if seg not in ("", "/")]
            if not segments:
                raise OSError(
                    errno.ENOENT, "invalid reference metadata path", str(path)
                )

            dir_fd = -1
            file_fd = -1
            stream_out: BinaryIO | None = None
            try:
                dir_fd = os.open("/", dir_search | o_directory | cloexec)
                for seg in segments[:-1]:
                    if seg in (".", ".."):
                        raise OSError(errno.ELOOP, "invalid path segment", str(path))
                    next_fd = os.open(
                        seg,
                        dir_search | o_directory | o_nofollow | cloexec,
                        dir_fd=dir_fd,
                    )
                    os.close(dir_fd)
                    dir_fd = next_fd
                leaf = segments[-1]
                pre_info = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISLNK(pre_info.st_mode):
                    raise OSError(errno.ELOOP, "symlink refused", str(path))
                if stat.S_ISDIR(pre_info.st_mode):
                    raise IsADirectoryError(path)
                if not stat.S_ISREG(pre_info.st_mode):
                    if max_bytes is not None:
                        raise ReferenceProbeLimit(path)
                    raise OSError(errno.EINVAL, "not a regular file", str(path))
                if not approved and is_cloud_offline(pre_info):
                    raise OSError(errno.EACCES, "online-only file", str(path))
                if max_bytes is not None and pre_info.st_size > max_bytes:
                    raise ReferenceProbeLimit(path)

                file_fd = os.open(
                    leaf,
                    os.O_RDONLY | o_nofollow | o_nonblock | cloexec,
                    dir_fd=dir_fd,
                )
                os.close(dir_fd)
                dir_fd = -1

                fd_info = os.fstat(file_fd)
                if not stat.S_ISREG(fd_info.st_mode):
                    if max_bytes is not None:
                        raise ReferenceProbeLimit(path)
                    raise OSError(errno.EINVAL, "not a regular file", str(path))
                if (
                    fd_info.st_dev != pre_info.st_dev
                    or fd_info.st_ino != pre_info.st_ino
                ):
                    raise OSError(errno.ELOOP, "file replaced during open", str(path))
                if not approved and is_cloud_offline(fd_info):
                    raise OSError(errno.EACCES, "online-only file", str(path))
                if max_bytes is not None and fd_info.st_size > max_bytes:
                    raise ReferenceProbeLimit(path)

                stream_out = os.fdopen(file_fd, "rb")
                file_fd = -1
                yield stream_out
            finally:
                if stream_out is not None:
                    stream_out.close()
                if file_fd >= 0:
                    os.close(file_fd)
                if dir_fd >= 0:
                    os.close(dir_fd)


@contextmanager
def _open_reference_metadata(
    path: Path,
    probe: ReferenceProbe | None,
    *,
    allow_online_only: bool = False,
) -> Iterator[io.TextIOBase]:
    max_bytes = probe.max_index_bytes if probe is not None else None
    with _open_pinned_regular_binary(
        path, probe, allow_online_only=allow_online_only
    ) as stream:
        if max_bytes is None:
            with io.TextIOWrapper(stream, encoding="utf-8") as text_stream:
                yield text_stream
            return
        # The file may grow after stat(); bound the actual read too.
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ReferenceProbeLimit(path)
    with io.StringIO(raw.decode("utf-8"), newline=None) as text:
        yield text


def read_fai_lengths(
    fasta: PathInput,
    *,
    allow_online_only: bool = False,
    probe: ReferenceProbe | None = None,
) -> dict[str, int]:
    """Contig lengths from the FASTA's .fai index; empty if it is missing,
    unreadable, or online-only without this job's approval (unless
    ``allow_online_only``, a caller's own consent for this index)."""
    lengths: dict[str, int] = {}
    index = append_suffix(fasta, ".fai")
    if (
        not read_scope.may_follow(index)
        or not online_only.may_read(index)
        or (
            not allow_online_only and execution_context.is_unapproved_online_only(index)
        )
    ):
        return lengths
    try:
        with _open_reference_metadata(
            Path(index), probe, allow_online_only=allow_online_only
        ) as fai:
            for line in fai:
                cols = line.split("\t")
                if len(cols) >= 2:
                    lengths[cols[0]] = int(cols[1])
    except OSError as error:
        _raise_if_metadata_refused(error, Path(index), probe)
        return {}
    except ValueError:
        return {}
    return lengths
