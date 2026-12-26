"""Best-effort storage advisories without probing the selected filesystem."""

import ntpath
import os
import posixpath
import re
import stat
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from wgsextract_cli.core.paths import PathInput, absolute_path, expand_path
from wgsextract_cli.core.result_context import warn
from wgsextract_cli.core.result_warnings import CLOUD_SYNCED_STORAGE, NETWORK_STORAGE

StorageKind = Literal["cloud", "network"]
StorageRole = Literal["scratch", "reference", "output"]

_NETWORK_FILESYSTEMS = frozenset(
    {
        "afs",
        "ceph",
        "cifs",
        "davfs",
        "fuse.davfs",
        "fuse.glusterfs",
        "fuse.sshfs",
        "glusterfs",
        "nfs",
        "nfs4",
        "smb",
        "smb2",
        "smb3",
        "smbfs",
        "sshfs",
    }
)
_CLOUD_FILESYSTEMS = frozenset({"fuse.drivefs"})
_CLOUD_NAMES = re.compile(
    r"onedrive(?: - .+)?|dropbox(?: \(.+\)|-.+)?|"
    r"google drive(?: - .+)?|googledrive(?:-.+)?|icloud ?drive"
)


def _cloud_path(parts: tuple[str, ...]) -> bool:
    parts = tuple(part.casefold() for part in parts)
    return any(_CLOUD_NAMES.fullmatch(part) for part in parts) or any(
        parent == "library" and name in {"mobile documents", "cloudstorage"}
        for parent, name in zip(parts, parts[1:], strict=False)
    )


def _unescape_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def linux_mounts() -> dict[PurePosixPath, tuple[str, str]]:
    """Map Linux mount points to filesystem types and decoded mount sources."""
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(
            encoding="utf-8", errors="surrogateescape"
        )
    except OSError:
        return {}
    mounts: dict[PurePosixPath, tuple[str, str]] = {}
    for line in mountinfo.splitlines():
        prefix, separator, suffix = line.partition(" - ")
        fields = prefix.split()
        # A mount source can be empty, so separators after " - " are positional.
        filesystem = suffix.split(" ", 2)
        if not separator or len(fields) < 6 or len(filesystem) < 3:
            continue
        fstype, source, options = filesystem
        target = PurePosixPath(_unescape_mount_path(fields[4]))
        if target.is_absolute() and fstype and options:
            mounts[target] = fstype, _unescape_mount_path(source)
    return mounts


def _mount_types() -> dict[PurePosixPath, str]:
    """Read the kernel mount list; never query a mount for free space or status."""
    mounts: dict[PurePosixPath, str] = {}
    try:
        if sys.platform == "linux":
            return {target: fs for target, (fs, _) in linux_mounts().items()}
        elif sys.platform == "darwin":
            # With no arguments mount lists the cached kernel mount table.
            listing = subprocess.run(
                ["/sbin/mount"],
                check=True,
                capture_output=True,
                encoding="utf-8",
                errors="surrogateescape",
                timeout=2,
            ).stdout
            for line in listing.splitlines():
                mounted, options_sep, options = line.rpartition(" (")
                _, path_sep, target = mounted.partition(" on /")
                if options_sep and path_sep:
                    mounts[PurePosixPath("/" + target)] = options.rstrip(")").split(
                        ",", 1
                    )[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return mounts


_DRIVE_REMOTE = 4


def windows_remote_drive(root: str) -> bool:
    """Ask the Win32 volume API whether a drive root is a mapped share."""
    if sys.platform == "win32":
        from ctypes import WinDLL
        from ctypes.wintypes import LPCWSTR, UINT

        try:
            get_drive_type = WinDLL("kernel32").GetDriveTypeW
        except OSError:
            return False
        get_drive_type.argtypes = (LPCWSTR,)
        get_drive_type.restype = UINT
        # DRIVE_REMOTE: ask about the drive root, not the selected path.
        return int(get_drive_type(root)) == _DRIVE_REMOTE
    return False


def _filesystem(path: PurePosixPath, mounts: dict[PurePosixPath, str]) -> str | None:
    return next(
        (mounts[parent] for parent in (path, *path.parents) if parent in mounts), None
    )


_LOCAL_CHANGE_TIMES = {"apfs", "btrfs", "ext2", "ext3", "ext4", "tmpfs", "xfs", "zfs"}
_LOCAL_NOTIFICATIONS = _LOCAL_CHANGE_TIMES | {"exfat", "hfs", "msdos", "vfat"}


def local_write_notifications(path: Path) -> bool:
    """Local watches cannot observe a write made on a remote server."""
    return _filesystem(PurePosixPath(path), _mount_types()) in _LOCAL_NOTIFICATIONS


def macos_local_filesystem(fd: int) -> str | None:
    """The filesystem type of an open file, or None if it is remote or unknown.

    Matching its path against the mount list would miss other spellings of the
    mount point: macOS volumes usually ignore case.
    """
    if sys.platform != "darwin":
        return None
    import ctypes

    class StatFs(ctypes.Structure):
        # struct statfs with 64-bit inodes, from <sys/mount.h>
        _fields_ = [
            ("block_sizes", ctypes.c_uint32 * 2),
            ("counts", ctypes.c_uint64 * 5),
            ("fsid", ctypes.c_int32 * 2),
            ("owner", ctypes.c_uint32),
            ("type", ctypes.c_uint32),
            ("flags", ctypes.c_uint32),
            ("subtype", ctypes.c_uint32),
            ("type_name", ctypes.c_char * 16),
            ("mount_names", ctypes.c_char * 2048),
            ("reserved", ctypes.c_uint32 * 8),
        ]

    libc = ctypes.CDLL(None)
    # Intel Macs keep the older layout under the plain name.
    fstatfs = getattr(libc, "fstatfs$INODE64", None) or libc.fstatfs
    fstatfs.argtypes = [ctypes.c_int, ctypes.POINTER(StatFs)]
    info = StatFs()
    if fstatfs(fd, ctypes.byref(info)) or not info.flags & 0x1000:  # MNT_LOCAL
        return None
    return bytes(info.type_name).decode("ascii", "replace")


def reliable_change_times(paths: Iterable[Path]) -> bool:
    """Only trust change times on known local filesystems, not FUSE or FAT.

    Windows callers must check the handle's FileBasicInfo.ChangeTime instead.
    """
    if sys.platform == "win32":
        from ctypes import WinDLL, create_unicode_buffer
        from ctypes.wintypes import BOOL, DWORD, LPCWSTR, LPDWORD, LPWSTR

        try:
            kernel = WinDLL("kernel32")
            volume = kernel.GetVolumePathNameW
            volume.argtypes = (LPCWSTR, LPWSTR, DWORD)
            volume.restype = BOOL
            info = kernel.GetVolumeInformationW
            info.argtypes = (
                LPCWSTR,
                LPWSTR,
                DWORD,
                LPDWORD,
                LPDWORD,
                LPDWORD,
                LPWSTR,
                DWORD,
            )
            info.restype = BOOL
            root = create_unicode_buffer(32768)
            name = create_unicode_buffer(256)
            for path in paths:
                if (
                    not volume(str(path), root, len(root))
                    or windows_remote_drive(root.value)
                    or not info(root.value, None, 0, None, None, None, name, len(name))
                    or name.value.casefold() not in {"ntfs", "refs"}
                ):
                    return False
        except OSError:
            return False
        return True
    if sys.platform == "darwin":
        for path in paths:
            try:
                fd = os.open(path, os.O_EVTONLY | os.O_NONBLOCK)
            except OSError:
                return False
            try:
                if macos_local_filesystem(fd) not in _LOCAL_CHANGE_TIMES:
                    return False
            finally:
                os.close(fd)
        return True
    mounts = _mount_types()
    return all(
        _filesystem(PurePosixPath(path.resolve()), mounts) in _LOCAL_CHANGE_TIMES
        for path in paths
    )


if sys.platform == "darwin" or sys.platform == "linux":

    def _local_entry(
        path: PurePosixPath, mounts: dict[PurePosixPath, str]
    ) -> tuple[os.stat_result, str | None]:
        """Read a known macOS directory entry without crossing links or non-local mounts."""
        if any(
            _filesystem(parent, mounts) not in {"apfs", "hfs"}
            for parent in (path, *path.parents)
        ):
            raise FileNotFoundError
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", flags)
        try:
            for name in path.parts[1:-1]:
                child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            link = (
                os.readlink(path.name, dir_fd=fd)
                if stat.S_ISLNK(info.st_mode)
                else None
            )
            return info, link
        finally:
            os.close(fd)
else:

    def _local_entry(
        path: PurePosixPath, mounts: dict[PurePosixPath, str]
    ) -> tuple[os.stat_result, str | None]:
        raise FileNotFoundError


def _icloud_home_folder(path: PurePosixPath, mounts: dict[PurePosixPath, str]) -> bool:
    try:
        home = PurePosixPath(Path.home().as_posix())
    except RuntimeError:
        return False
    if not path.is_relative_to(home):
        return False
    parts = path.relative_to(home).parts
    if not parts or parts[0] not in {"Desktop", "Documents"}:
        return False
    folder = home / parts[0]
    synced = home / "Library/Mobile Documents/com~apple~CloudDocs" / parts[0]
    try:
        info, link = _local_entry(folder, mounts)
        if link is not None:
            target = PurePosixPath(posixpath.normpath(folder.parent / link))
            return _cloud_path(target.parts)
        synced_info, _ = _local_entry(synced, mounts)
        return stat.S_ISDIR(info.st_mode) and os.path.samestat(info, synced_info)
    except OSError:
        return False


class StorageInspector:
    def __init__(self) -> None:
        self._mounts = _mount_types()

    def classify(self, value: PathInput) -> StorageKind | None:
        """Classify a directory without traversing it, even if it is not yet created."""
        path = expand_path(value)
        if sys.platform == "win32":
            windows = PureWindowsPath(ntpath.abspath(path))
            drive = windows.drive.casefold()
            unc = drive.startswith("\\\\?\\unc\\") or (
                drive.startswith("\\\\")
                and not drive.startswith(("\\\\?\\", "\\\\.\\"))
            )
            parts = (
                (drive.rsplit("\\", 1)[-1], *windows.parts[1:])
                if unc
                else windows.parts
            )
            if _cloud_path(parts):
                return "cloud"
            if unc:
                return "network"
            if windows.anchor and windows_remote_drive(windows.anchor):
                return "network"
            return None

        posix = PurePosixPath("/" + posixpath.abspath(path).lstrip("/"))
        if _cloud_path(posix.parts):
            return "cloud"
        filesystem = _filesystem(posix, self._mounts)
        if filesystem in _NETWORK_FILESYSTEMS:
            return "network"
        if filesystem in _CLOUD_FILESYSTEMS or (
            sys.platform == "darwin" and _icloud_home_folder(posix, self._mounts)
        ):
            return "cloud"
        return None


_ROLE_LABEL: dict[StorageRole, str] = {
    "scratch": "Temporary work",
    "reference": "Reference data",
    "output": "Final output",
}


def warn_storage(
    storage: StorageInspector,
    path: PathInput,
    role: StorageRole,
    *,
    scratch_fallback: bool = False,
    system_temp: bool = False,
) -> None:
    path = absolute_path(expand_path(path))
    kind = storage.classify(path)
    # A network drive is fine for finished files when scratch is elsewhere.
    if kind is None or (role == "output" and kind == "network"):
        return
    location = "cloud-synced" if kind == "cloud" else "on a network filesystem"
    if role == "scratch":
        hint = "Set temp_directory (or --tmp-dir) to a fast local SSD with ample free space."
    elif role == "reference":
        hint = "Keep the reference genomes and indexes on a fast local SSD."
    else:
        hint = "Write to a non-synced folder and copy completed files to the synced folder if needed."
    label = _ROLE_LABEL[role]
    if scratch_fallback:
        label += " (using the output directory)"
    elif system_temp:
        label += " (using the system temp directory)"
    warn(
        CLOUD_SYNCED_STORAGE if kind == "cloud" else NETWORK_STORAGE,
        f"{label} appears to be {location}: {path}. {hint}",
        path=os.fspath(path),
        role=role,
        hint=hint,
        scratch_fallback=scratch_fallback,
    )


def warn_reference_storage(reference: PathInput) -> None:
    """Check a reference FASTA selected independently of the main job setup."""
    warn_storage(
        StorageInspector(),
        absolute_path(expand_path(reference)).parent,
        "reference",
    )
