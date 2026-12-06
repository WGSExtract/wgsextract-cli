"""Filesystem paths shared by the CLI and its string-based tool boundaries."""

import ntpath
import os
import stat
import sys
from os import PathLike, fspath
from pathlib import Path, PurePath, PureWindowsPath
from typing import TypeAlias
from urllib.parse import quote

PathInput: TypeAlias = str | PathLike[str]


def sqlite_readonly_uri(path: PurePath, *, immutable: bool = False) -> str:
    """Make a SQLite URI from an absolute path, with no remote authority."""
    if isinstance(path, PureWindowsPath) and path.drive.startswith("\\\\"):
        # SQLite needs the two UNC slashes in the path, not in the authority.
        uri = "file://" + quote(path.as_posix(), safe="/")
    else:
        uri = path.as_uri()
    return uri + ("?mode=ro&immutable=1" if immutable else "?mode=ro")


def java_local_path(path: PathInput) -> str:
    """Keep local Windows drive paths from being mistaken for URI schemes."""
    value = fspath(path)
    if sys.platform == "win32":
        from urllib.parse import urlsplit

        if ntpath.splitdrive(value)[0] or not urlsplit(value).scheme:
            return ntpath.normpath(value)
    return value


def absolute_path(path: PathInput) -> Path:
    """Normalize dot segments without resolving symlinks, unlike Path.resolve()."""
    absolute = Path(path).absolute()
    parts: list[str] = []
    for part in absolute.parts[1:]:
        if part == "..":
            if parts:
                parts.pop()
        else:
            parts.append(part)
    return Path(absolute.anchor, *parts)


def same_path(first: PathInput, second: PathInput) -> bool:
    """Compare filesystem identity, falling back to names for absent paths."""
    try:
        return Path(first).samefile(second)
    except FileNotFoundError:
        return absolute_path(first) == absolute_path(second)


def stat_identity_time_ns(info: os.stat_result) -> int:
    # Windows pathname stat uses creation time for ctime, but fstat can report
    # the change time instead. Use creation time when comparing the two.
    if os.name == "nt":
        return getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return info.st_ctime_ns


FILE_ATTRIBUTE_OFFLINE = stat.FILE_ATTRIBUTE_OFFLINE
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_CLOUD_OFFLINE_ATTRIBUTES = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)


def is_cloud_offline(info: os.stat_result) -> bool:
    """Return True when Windows marks a file offline or recall-on-access."""
    return bool(getattr(info, "st_file_attributes", 0) & _CLOUD_OFFLINE_ATTRIBUTES)


def is_cloud_offline_path(path: PathInput) -> bool:
    """Return True when ``path`` itself is a Windows online-only cloud placeholder.

    Uses ``lstat()`` so it inspects the path entry without following symlinks.
    Callers that follow symlinks when opening a file must check
    ``is_cloud_offline()`` on the ``stat()`` result of the file actually opened;
    person-photo paths reject links separately via ``is_linked()``.
    """
    try:
        return is_cloud_offline(Path(path).lstat())
    except OSError:
        return False


def file_generation(path: PathInput) -> tuple[int, int, int, int, int]:
    """A stat-based fingerprint that detects ordinary writes and replacements."""
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def windows_local_app_dir(app: str, author: str) -> Path | None:
    """%LOCALAPPDATA%\\<author>\\<app> on Windows, where platformdirs puts per-user
    config and data. platformdirs asks the shell for the folder and ignores the
    variable, which other Windows programs (and test isolation) go by."""
    local = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return Path(local, author, app) if local else None


def expand_path(path: PathInput) -> str:
    """Expand a leading tilde without changing command strings or empty settings."""
    value = fspath(path)
    if not value.startswith("~"):
        return value
    try:
        return str(Path(value).expanduser())
    except RuntimeError:
        import logging

        logging.warning(
            "Could not expand home directory in %s; keeping the path unchanged.",
            value,
        )
        return value


def command_is_path(command: str) -> bool:
    """A wrapper command may exceed filesystem name limits on Python < 3.14."""
    try:
        return Path(command).exists()
    except OSError as exc:
        import logging

        logging.debug("Command is not a filesystem path (errno %s).", exc.errno)
        return False


def append_suffix(path: PathInput, suffix: str) -> Path:
    """Append a sidecar suffix without replacing the file's existing extension."""
    file = Path(path)
    return file.with_name(file.name + suffix)
