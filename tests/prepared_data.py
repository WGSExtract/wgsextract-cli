"""Reusable real-tool inputs; tests always receive their own writable copies."""

import ctypes
import hashlib
import inspect
import shutil
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

from wgsextract_cli.core.file_lock import build_lock

_WINDOWS = sys.platform == "win32"


@cache
def _recipe_identity() -> bytes:
    root = Path(__file__).resolve().parents[1]
    return hashlib.sha256(
        Path(__file__).read_bytes() + (root / "pixi.lock").read_bytes()
    ).digest()


@cache
def _tool_identity(tool: str) -> bytes:
    return hashlib.sha256(Path(tool).read_bytes()).digest()


def cacheable_tool(tool: str) -> bool:
    """Wrapper launch commands have no single executable identity to cache."""
    try:
        return Path(tool).is_file()
    except OSError:
        return False


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _complete(root: Path, names: tuple[str, ...]) -> bool:
    return (root / "complete").is_file() and all(
        (root / name).is_file() for name in names
    )


def prepared_files(
    content: bytes,
    tool: str,
    names: tuple[str, ...],
    build: Callable[[Path], None],
) -> Path:
    """Cache by input, helper implementation and tool binary, across workers."""
    digest = hashlib.sha256(
        content
        + _recipe_identity()
        + inspect.getsource(build).encode()
        + _tool_identity(tool)
        + repr(names).encode()
    ).hexdigest()
    cache_dir = Path(__file__).resolve().parents[1] / "out" / "test-fixtures"
    root = cache_dir / digest
    if _complete(root, names):
        return root
    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"{digest}.staging"
    with build_lock(str(root) + ".lock"):
        if not _complete(root, names):
            _clear_path(root)
            _clear_path(staging)
            staging.mkdir(parents=True)
            try:
                build(staging)
                missing = [name for name in names if not (staging / name).is_file()]
                if missing:
                    raise FileNotFoundError(
                        f"Prepared fixture builder did not produce: {', '.join(missing)}"
                    )
                (staging / "complete").touch()
                staging.rename(root)
            except BaseException:
                _clear_path(staging)
                raise
    return root


def copy_prepared(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def sparse_truncate(path: Path, size: int) -> None:
    """Resize without allocating tens of GiB on NTFS (POSIX already does this)."""
    with path.open("r+b" if path.exists() else "w+b") as stream:
        if _WINDOWS:
            import msvcrt
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            ioctl = kernel.DeviceIoControl
            ioctl.argtypes = (
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                wintypes.LPVOID,
            )
            ioctl.restype = wintypes.BOOL
            returned = wintypes.DWORD()
            handle = msvcrt.get_osfhandle(stream.fileno())
            # FSCTL_SET_SPARSE preserves existing bytes when growing an index.
            if not ioctl(
                handle,
                0x900C4,
                None,
                0,
                None,
                0,
                ctypes.byref(returned),
                None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            # Python 3.13's Windows truncate extends via _chsize_s, which writes
            # zeros even for sparse files. SetEndOfFile only moves the EOF.
            stream.seek(size)
            end = kernel.SetEndOfFile
            end.argtypes = (wintypes.HANDLE,)
            end.restype = wintypes.BOOL
            if not end(handle):
                raise ctypes.WinError(ctypes.get_last_error())
            return
        stream.truncate(size)
