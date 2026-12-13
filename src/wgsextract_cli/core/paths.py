"""Filesystem paths shared by the CLI and its string-based tool boundaries."""

import errno
import ntpath
import os
import stat
import sys
import time
from collections.abc import Callable
from os import PathLike, fspath
from pathlib import Path, PurePath, PureWindowsPath
from typing import TypeAlias, TypeVar
from urllib.parse import quote

PathInput: TypeAlias = str | PathLike[str]
_Result = TypeVar("_Result")


def sqlite_readonly_uri(path: PurePath, *, immutable: bool = True) -> str:
    """Make a SQLite URI from an absolute path, with no remote authority.

    Defaults to ``immutable=True`` so read-only opens never follow unchecked
    ``-wal``/``-shm`` sidecars or create ``-shm`` files on disk.
    """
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


def stat_file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identity within a checked folder, for pathname and descriptor stat."""
    # Windows pathname and handle queries can encode the volume ID differently.
    device = 0 if os.name == "nt" else info.st_dev
    return (
        device,
        info.st_ino,
        stat_identity_time_ns(info),
        info.st_mtime_ns,
        info.st_size,
    )


def same_stat_file(first: os.stat_result, second: os.stat_result) -> bool:
    """Compare file generations without treating an absent file index as one."""
    if os.name == "nt" and not first.st_ino:
        return False
    return stat_file_identity(first) == stat_file_identity(second)


ONLINE_ONLY_APPROVAL_FLAG = "--allow-online-only"

FILE_ATTRIBUTE_OFFLINE: int = stat.FILE_ATTRIBUTE_OFFLINE
FILE_ATTRIBUTE_RECALL_ON_OPEN: int = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS: int = 0x400000
_CLOUD_OFFLINE_ATTRIBUTES: int = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
_REPARSE_TAG_NAME_SURROGATE_BIT: int = 0x20000000
_SF_DATALESS: int = stat.SF_DATALESS


def is_cloud_offline_attributes(attributes: int) -> bool:
    """Whether Windows file attributes indicate an offline or recall placeholder."""
    return bool(attributes & _CLOUD_OFFLINE_ATTRIBUTES)


def is_cloud_offline(info: os.stat_result) -> bool:
    """Detect a regular file marked dataless on macOS or offline on Windows.

    Directories are never flagged, even when a provider marks them offline.
    """
    if not stat.S_ISREG(info.st_mode):
        return False
    if sys.platform == "darwin" and (getattr(info, "st_flags", 0) or 0) & _SF_DATALESS:
        return True
    attributes = getattr(info, "st_file_attributes", 0) or 0
    return is_cloud_offline_attributes(attributes)


def is_darwin_platform() -> bool:
    """Whether the active platform (including test overrides) is macOS."""
    return sys.platform == "darwin"


def cloud_placeholders_supported() -> bool:
    return sys.platform in ("darwin", "win32")


def is_cloud_offline_path(path: PathInput, *, follow_symlinks: bool = True) -> bool:
    """Check for a macOS or Windows cloud placeholder without opening it.

    Defaults to ``follow_symlinks=True`` so callers that follow symlinks when
    opening inspect the target's attributes.
    """
    if not cloud_placeholders_supported():
        return False
    try:
        info = os.stat(path, follow_symlinks=follow_symlinks)
    except OSError:
        return False
    return is_cloud_offline(info)


def is_reparse_link(info: os.stat_result) -> bool:
    """Return True for symlinks and link or unknown Windows reparse points.

    Allows non-surrogate Windows cloud reparse points (such as OneDrive Files
    On-Demand) while failing closed on symlinks, mount points/junctions, and
    reparse points whose tag is 0.
    """
    if stat.S_ISLNK(info.st_mode):
        return True
    if not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return False
    return is_reparse_link_tag(getattr(info, "st_reparse_tag", 0))


def is_reparse_link_tag(tag: int) -> bool:
    """Whether a reparse point's tag is unknown or identifies a name surrogate."""
    return tag == 0 or bool(tag & _REPARSE_TAG_NAME_SURROGATE_BIT)


def dataless_read_refused(error: BaseException) -> bool:
    return (
        sys.platform == "darwin"
        and isinstance(error, OSError)
        and error.errno == errno.EDEADLK
    )


def online_only_message(path: PathInput) -> str:
    """User-facing message when an action needs an online-only cloud file."""
    return f"Make {Path(path).name} available on this device first."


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


# ERROR_ACCESS_DENIED and ERROR_SHARING_VIOLATION: what Windows reports when
# another handle without delete sharing holds a rename's source or target.
_WINDOWS_FILE_IN_USE_ERRORS = frozenset({5, 32})
WINDOWS_FILE_IN_USE_ATTEMPTS = 5
WINDOWS_FILE_IN_USE_DELAY_SECONDS = 0.05


def retry_windows_file_in_use(action: Callable[[], _Result]) -> _Result:
    """Run ``action``, retrying briefly while another Windows handle holds a file.

    A reader such as an indexer, antivirus or a concurrent request can hold a
    file for a moment, and Windows then refuses to rename over it. ``action``
    is rerun as a whole, so any check it makes before renaming is repeated.
    Other errors, and every error off Windows, are raised at once.
    """
    for attempt in range(1, WINDOWS_FILE_IN_USE_ATTEMPTS + 1):
        try:
            return action()
        except PermissionError as error:
            if (
                sys.platform != "win32"
                or getattr(error, "winerror", None) not in _WINDOWS_FILE_IN_USE_ERRORS
                or attempt == WINDOWS_FILE_IN_USE_ATTEMPTS
            ):
                raise
        time.sleep(WINDOWS_FILE_IN_USE_DELAY_SECONDS * attempt)
    raise AssertionError("unreachable")
