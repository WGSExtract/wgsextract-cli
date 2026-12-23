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
from wgsextract_cli.core.runtime import is_windows_host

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
        "wgse-bwa",
        "minimap2",
        "wgse-minimap2",
        "fastp",
        "samblaster",
    }
)


def ansi_encoding() -> str:
    """The ANSI code page inherited by legacy native executables on Windows."""
    if sys.platform != "win32":
        raise OSError("Windows ANSI code pages require native Windows")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetACP.restype = wintypes.UINT
    return f"cp{api.GetACP()}"


def path_requirements(path: str, encoding: str) -> tuple[bool, bool]:
    try:
        path.encode(encoding)
        needs_utf8 = False
    except UnicodeEncodeError:
        needs_utf8 = True
    return needs_utf8, len(path.encode("utf-16-le")) // 2 >= 260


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
    if not is_windows_host() or not command:
        return
    name = PureWindowsPath(command[0]).stem.casefold()
    if name not in _PACKAGED_TOOLS and not name.startswith("bwa-mem2."):
        return
    # HTSlib carries output and explicit index paths in one argv token. Keep
    # the command unchanged, but apply each filesystem limit to each path.
    paths = [
        part
        for argument in command[1:]
        for part in argument.split("##idx##")
        if PureWindowsPath(part).is_absolute()
    ]
    if not any(not path.isascii() or len(path) >= 260 for path in paths):
        return
    encoding = ansi_encoding()
    requirements = [(path, path_requirements(path, encoding)) for path in paths]
    if not any(utf8 or long for _, (utf8, long) in requirements):
        return
    executable = shutil.which(
        command[0], path=env.get("PATH") if env is not None else None
    )
    if not executable or Path(executable).suffix.casefold() != ".exe":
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
    for argument, (needs_utf8, needs_long) in requirements:
        if (needs_utf8 and not utf8_support) or (needs_long and not long_support):
            raise WGSExtractError(
                f"{name} cannot use {argument} with this Windows tool build. "
                "Choose short paths with plain ASCII names for inputs, outputs and temporary files. "
                "Native tools need UTF-8 and long-path support to use these paths."
            )
