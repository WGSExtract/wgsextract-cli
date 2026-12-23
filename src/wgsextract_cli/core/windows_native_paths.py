"""Read Windows native-tool manifests and report unsupported path arguments."""

from __future__ import annotations

import ctypes
import shutil
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any

from wgsextract_cli.core.errors import WGSExtractError

ASM = "urn:schemas-microsoft-com:asm.v1"

APPLICATION = "urn:schemas-microsoft-com:asm.v3"

SETTINGS = {
    "{http://schemas.microsoft.com/SMI/2019/WindowsSettings}activeCodePage": "UTF-8",
    "{http://schemas.microsoft.com/SMI/2016/WindowsSettings}longPathAware": "true",
}


def has_path_settings(manifest: bytes) -> bool:
    root = ET.fromstring(manifest)
    settings = root.find(
        f"{{{APPLICATION}}}application/{{{APPLICATION}}}windowsSettings"
    )
    return settings is not None and all(
        settings.findtext(tag) == value for tag, value in SETTINGS.items()
    )


def windows_api() -> Any:
    if sys.platform != "win32":
        raise OSError("Executable resources require native Windows")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "LoadLibraryExW": (
            [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD],
            wintypes.HMODULE,
        ),
        "FreeLibrary": ([wintypes.HMODULE], wintypes.BOOL),
        "FindResourceExW": (
            [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, wintypes.WORD],
            wintypes.HANDLE,
        ),
        "SizeofResource": ([wintypes.HMODULE, wintypes.HANDLE], wintypes.DWORD),
        "LoadResource": ([wintypes.HMODULE, wintypes.HANDLE], wintypes.HANDLE),
        "LockResource": ([wintypes.HANDLE], ctypes.c_void_p),
        "BeginUpdateResourceW": ([wintypes.LPCWSTR, wintypes.BOOL], wintypes.HANDLE),
        "UpdateResourceW": (
            [
                wintypes.HANDLE,
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.WORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ],
            wintypes.BOOL,
        ),
        "EndUpdateResourceW": ([wintypes.HANDLE, wintypes.BOOL], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(api, name)
        function.argtypes = arguments
        function.restype = result
    return api


def read_manifests(path: Path) -> dict[int, bytes]:
    if sys.platform != "win32":
        raise OSError("Executable resources require native Windows")
    api = windows_api()
    module = api.LoadLibraryExW(str(path.absolute()), None, 0x22)
    if not module:
        raise ctypes.WinError(ctypes.get_last_error())
    languages: list[int] = []
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMODULE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.WORD,
        ctypes.c_ssize_t,
    )

    def collect(
        _module: int, _type: int, _name: int, language: int, _parameter: int
    ) -> bool:
        languages.append(language)
        return True

    callback = callback_type(collect)
    api.EnumResourceLanguagesW.argtypes = [
        wintypes.HMODULE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        callback_type,
        ctypes.c_ssize_t,
    ]
    api.EnumResourceLanguagesW.restype = wintypes.BOOL
    try:
        if not api.EnumResourceLanguagesW(module, 24, 1, callback, 0):
            error = ctypes.get_last_error()
            if error not in {1812, 1813, 1814, 1815}:
                raise ctypes.WinError(error)
        result = {}
        for language in languages:
            resource = api.FindResourceExW(module, 24, 1, language)
            size = api.SizeofResource(module, resource)
            pointer = api.LockResource(api.LoadResource(module, resource))
            if not resource or not size or not pointer:
                raise ctypes.WinError(ctypes.get_last_error())
            result[language] = ctypes.string_at(pointer, size)
        return result
    finally:
        api.FreeLibrary(module)


_PACKAGED_TOOLS = frozenset(
    {
        "bcftools",
        "bgzip",
        "tabix",
        "htsfile",
        "samtools",
        "samtools-mimalloc",
        "bwa",
        "bwa-mem2",
        "bwa-mem2.sse41",
        "bwa-mem2.sse42",
        "bwa-mem2.avx",
        "bwa-mem2.avx2",
        "bwa-mem2.avx512bw",
        "wgse-bwa",
        "minimap2",
        "wgse-minimap2",
        "fastp",
        "samblaster",
    }
)


def needs_utf8(path: str, code_page: int = 0) -> bool:
    """Ask Windows, not Python's codec aliases (e.g. GBK omits cp936's euro)."""
    if path.isascii() or sys.platform != "win32":
        return False
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    code_page = code_page or api.GetACP()
    if code_page == 65001:
        return False
    convert = api.WideCharToMultiByte
    convert.argtypes = [
        wintypes.UINT,
        wintypes.DWORD,
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.LPSTR,
        ctypes.c_int,
        wintypes.LPCSTR,
        ctypes.POINTER(wintypes.BOOL),
    ]
    convert.restype = ctypes.c_int
    substituted = wintypes.BOOL()
    # WC_NO_BEST_FIT_CHARS forces substitutions to use the default character.
    size = convert(code_page, 0x400, path, -1, None, 0, None, ctypes.byref(substituted))
    return bool(size and substituted.value)


@lru_cache(maxsize=1)
def long_path_environment() -> tuple[int, bool] | None:
    """Windows build and long-path opt-in, or unknown if the key is unreadable."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
        ) as key:
            value, kind = winreg.QueryValueEx(key, "LongPathsEnabled")
    except OSError:
        return None
    if kind != winreg.REG_DWORD:
        return None
    return sys.getwindowsversion().build, bool(value)


def _long_path_warning() -> str | None:
    environment = long_path_environment()
    if environment is None:
        return None
    build, enabled = environment
    if build < 18362:
        reason = "This tool needs Windows 10 version 1903 or later for full filename support."
    elif not enabled:
        reason = "Windows long paths (LongPathsEnabled) are turned off."
    else:
        return None
    return (
        f"{reason} A path of 260 characters or more may fail. "
        "Choose a folder with a shorter path. An administrator can change the "
        "Windows long paths setting (LongPathsEnabled)."
    )


def _absolute_paths(argument: str) -> list[str]:
    # HTSlib joins two filenames in one argument. Do not interpret lists,
    # expressions, option values or device paths as ordinary filenames.
    parts = argument.split("##idx##")
    if len(parts) > 2:
        return []
    for part in parts:
        if not PureWindowsPath(part).is_absolute() or part.replace(
            "/", "\\"
        ).startswith("\\\\.\\"):
            return []
        if any(c in part for c in ',;=|<>"?*\t\r\n') or ":" in part[2:]:
            return []
    return parts


@lru_cache(maxsize=64)
def _manifest_support(path: Path, stamp: tuple[int, int, int]) -> tuple[bool, bool]:
    manifests = read_manifests(path)
    if not manifests:
        return False, False
    support = []
    for data in manifests.values():
        root = ET.fromstring(data)
        settings = root.find(
            f"{{{APPLICATION}}}application/{{{APPLICATION}}}windowsSettings"
        )
        support.append(
            tuple(
                settings is not None and settings.findtext(tag) == value
                for tag, value in SETTINGS.items()
            )
        )
    return all(item[0] for item in support), all(item[1] for item in support)


def validate_native_paths(
    command: Sequence[str], *, env: Mapping[str, str] | None = None
) -> None:
    # Packaging imports the resource helpers with only the standard library.
    from wgsextract_cli.core.runtime import is_windows_host

    if not is_windows_host() or not command:
        return
    name = PureWindowsPath(command[0]).name.casefold().removesuffix(".exe")
    if name not in _PACKAGED_TOOLS:
        return
    paths = [
        part
        for argument in command[1:]
        if len(argument) >= 260 or not argument.isascii()
        for part in _absolute_paths(argument)
        if len(part) >= 260 or not part.isascii()
    ]
    if not paths:
        return
    from wgsextract_cli.core.pixi_tools import is_pixi_tool_path

    executable = shutil.which(
        command[0], path=env.get("PATH") if env is not None else None
    )
    if (
        not executable
        or Path(executable).suffix.casefold() != ".exe"
        or not is_pixi_tool_path(executable)
    ):
        return
    path = Path(executable)
    try:
        info = path.stat()
        utf8_support, long_support = _manifest_support(
            path, (info.st_ino, info.st_size, info.st_mtime_ns)
        )
    except (OSError, ET.ParseError):
        # Preserve normal launch diagnostics when resources cannot be inspected.
        return
    long_path = False
    for argument in paths:
        needs_long = (
            len(argument.encode("utf-16-le", errors="surrogatepass")) // 2 >= 260
        )
        long_path |= needs_long
        if (needs_long and not long_support) or (
            not utf8_support and needs_utf8(argument)
        ):
            raise WGSExtractError(
                f"{name} cannot use {argument} with this Windows tool build. "
                "Choose short paths with plain ASCII names for inputs, outputs and temporary files. "
                "Native tools need UTF-8 and long-path support to use these paths."
            )
    if long_path and (message := _long_path_warning()):
        from wgsextract_cli.core.result_context import warn
        from wgsextract_cli.core.result_warnings import WINDOWS_LONG_PATHS

        warn(WINDOWS_LONG_PATHS, message)
