"""Read Windows native-tool manifests and report unsupported path arguments."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any

WINDOWS_NATIVE_PATHS = "windows_native_paths"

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
        "fastq-extractor",
        "genotyper",
        "analyzer",
    }
)


@lru_cache(maxsize=1)
def _ansi_api() -> Any:
    if sys.platform != "win32":
        raise OSError("Windows ANSI conversion requires native Windows")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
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
    return api


def needs_utf8(path: str, code_page: int = 0) -> bool:
    """Ask Windows, not Python's codec aliases (e.g. GBK omits cp936's euro)."""
    if path.isascii() or sys.platform != "win32":
        return False
    api = _ansi_api()
    code_page = code_page or api.GetACP()
    if code_page == 65001:
        return False
    convert = api.WideCharToMultiByte
    substituted = wintypes.BOOL()
    # WC_NO_BEST_FIT_CHARS forces substitutions to use the default character.
    size = convert(code_page, 0x400, path, -1, None, 0, None, ctypes.byref(substituted))
    return bool(size and substituted.value)


def ansi_alias(path: str, cwd: str | Path | None = None) -> str | None:
    """Model the best-fit conversion Windows performs for a legacy argv."""
    if sys.platform != "win32":
        return None
    convert = _ansi_api().WideCharToMultiByte
    size = convert(0, 0, path, -1, None, 0, None, None)
    if not size:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not convert(0, 0, path, -1, buffer, size, None, None):
        return None
    try:
        alternative = buffer.value.decode("mbcs")
        if alternative == path or "?" in alternative:
            return None
        if PureWindowsPath(path).is_absolute():
            return alternative if Path(alternative).exists() else None
        root = Path(cwd or ".")
        if (root / path).is_file() and (root / alternative).is_file():
            return alternative
    except (OSError, UnicodeError):
        pass
    return None


def _sidecars(path: Path) -> tuple[Path, ...]:
    from wgsextract_cli.core.alignment._index_sidecars import alignment_sidecars
    from wgsextract_cli.core.ref_library.index_paths import (
        is_fasta_path,
        reference_indexes,
    )
    from wgsextract_cli.core.variant_index_paths import variant_index_candidates

    if is_fasta_path(path):
        return reference_indexes(path)
    return alignment_sidecars(path) or variant_index_candidates(path)


def _same_file(first: Path, second: Path) -> bool:
    """An unavailable file ID cannot prove that an ANSI alias is safe."""
    try:
        left, right = first.stat(), second.stat()
    except OSError:
        return False
    return bool(left.st_ino) and os.path.samestat(left, right)


def _different_sidecars(first: Path, second: Path) -> bool:
    # A hard link to a BAM need not also link its .bai or .csi.
    try:
        if first.name == second.name and _same_file(first.parent, second.parent):
            return False
        for left, right in zip(_sidecars(first), _sidecars(second), strict=True):
            if (left.exists() or right.exists()) and not _same_file(left, right):
                return True
    except (OSError, ValueError):
        return True
    return False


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
            try:
                value, kind = winreg.QueryValueEx(key, "LongPathsEnabled")
            except FileNotFoundError:
                return sys.getwindowsversion().build, False
    except OSError:
        return None
    if kind != winreg.REG_DWORD:
        return None
    return sys.getwindowsversion().build, bool(value)


def _path_warning(utf8: bool, long_path: bool) -> str | None:
    environment = long_path_environment()
    if environment is None:
        return None
    build, enabled = environment
    if utf8 and build < 18362:
        return (
            "Windows versions before Windows 10 version 1903 ignore this tool's UTF-8 setting. "
            "If the tool fails, use plain ASCII file and folder names."
        )
    if long_path and (build < 14393 or not enabled):
        reason = (
            "Windows long paths require Windows 10 version 1607 or later."
            if build < 14393
            else "Windows long paths are turned off."
        )
        return (
            f"{reason} A path of 260 characters or more may fail. "
            "Choose a folder with a shorter path. An administrator can change the "
            "Windows long paths setting (LongPathsEnabled)."
        )
    return None


@lru_cache(maxsize=64)
def _verify_ownership(prefix: Path, executable: Path) -> None:
    """Use installed files, not just an active environment or a familiar name."""
    for record in (prefix / "conda-meta").glob("*wgse_*.json"):
        try:
            package = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(package, dict) or not str(package.get("url")).startswith(
            "https://github.com/WGSExtract/wgsextract-cli/releases/download/windows-tools-"
        ):
            continue
        files = package.get("files")
        if isinstance(files, list) and any(
            isinstance(file, str) and prefix / file == executable for file in files
        ):
            return
    # A prefix may still be installing. Do not cache a negative lookup.
    raise FileNotFoundError(executable)


def _path_arguments(argument: str) -> list[str]:
    # HTSlib joins two filenames with ##idx## and passes a flagstat
    # reference as a format option. Other option values stay opaque.
    parts = argument.removeprefix("reference=").split("##idx##")
    if len(parts) > 2:
        return []
    for part in parts:
        parsed = PureWindowsPath(part)
        if not parsed.is_absolute() and (parsed.anchor or part.startswith(("-", "@"))):
            return []
        if part.replace("/", "\\").startswith("\\\\.\\"):
            return []
        if any(c in part for c in '|<>"?*\t\r\n') or ":" in part[2:]:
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


def _long_path(path: str) -> bool:
    return len(path.encode("utf-16-le", errors="surrogatepass")) // 2 >= 260


def _output_advice(argument: str, utf8: bool, long_path: bool) -> tuple[str, str]:
    path = PureWindowsPath(argument)
    # atomic_output inserts a UUID before the suffix, sometimes in a private folder.
    staged = re.fullmatch(r"\.(.+)\.[0-9a-f]{32}\.partial(\..*)?", path.name)
    if staged:
        path = path.with_name(staged[1] + (staged[2] or ""))
        if path.parent.name.startswith(".wgse_stage_"):
            path = path.parent.parent / path.name
    folder = str(path.parent)
    if (utf8 and needs_utf8(folder)) or (
        long_path and (_long_path(folder) or (not utf8 and not _long_path(str(path))))
    ):
        return (
            folder,
            "Choose an output folder with a short path in plain English letters.",
        )
    return str(path), "Choose a short output name in plain English letters."


def _warn_path(message: str, path: str, *, log: bool = True) -> None:
    # Use the active result directly: result_context also loads docs and config,
    # whose initialization can itself launch a process.
    from wgsextract_cli.core.execution_context import current

    active = current().result
    if active is not None and not active.warn(WINDOWS_NATIVE_PATHS, message, path=path):
        return
    if log:
        logging.warning(message)


def _require_same_file(
    name: str, intended: Path, other: Path, shown: str, target: str, exists: bool
) -> None:
    from wgsextract_cli.core.errors import WGSExtractError

    if _same_file(intended, other):
        return
    advice = (
        "Copy or rename the intended file to a short path with plain English letters."
    )
    if not exists:
        _, advice = _output_advice(str(intended), True, _long_path(str(intended)))
    message = (
        f"This Windows build of {name} would use {target} instead of {shown}. "
        f"Stopped to avoid reading or overwriting the wrong file. {advice}"
    )
    # Preserve the reason through wrapped failures; the error handler logs it.
    _warn_path(message, shown, log=False)
    raise WGSExtractError(message)


def validate_native_paths(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    private_arguments: bool = False,
    cwd: str | Path | None = None,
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
        for part in _path_arguments(argument)
        if len(part) >= 260 or not part.isascii()
    ]
    if not paths:
        return
    from wgsextract_cli.core._pixi_env import pixi_tool_prefix

    executable = shutil.which(
        command[0], path=env.get("PATH") if env is not None else None
    )
    if not executable or Path(executable).suffix.casefold() != ".exe":
        return
    prefix = pixi_tool_prefix(executable)
    if prefix is None:
        return
    try:
        path = Path(executable).resolve()
        _verify_ownership(prefix.resolve(), path)
        info = path.stat()
        utf8_support, long_support = _manifest_support(
            path, (info.st_ino, info.st_size, info.st_mtime_ns)
        )
    except (OSError, ET.ParseError):
        # Preserve normal launch diagnostics when resources cannot be inspected.
        return

    root = Path(cwd or ".")
    for argument in paths:
        absolute = PureWindowsPath(argument).is_absolute()
        intended = Path(argument) if absolute else root / argument
        try:
            exists = intended.exists() if absolute else intended.is_file()
            if not exists and (
                not absolute
                or (any(c in argument for c in ",;=") and not intended.parent.is_dir())
            ):
                continue  # Could be a label, a list or an expression.
        except OSError:
            if not absolute:
                continue
            exists = True  # No evidence that this is a new output.
        long_path = _long_path(argument)
        utf8 = needs_utf8(argument)
        shown = (
            "a private file path"
            if private_arguments
            else (argument if absolute else str(intended))
        )
        sidecar_warning = ""
        if utf8 and (
            not utf8_support
            or (sys.platform == "win32" and sys.getwindowsversion().build < 18362)
        ):
            if alias := ansi_alias(argument, cwd):
                other = Path(alias) if absolute else root / alias
                target = (
                    "another existing file"
                    if private_arguments
                    else (alias if absolute else str(other))
                )
                _require_same_file(name, intended, other, shown, target, exists)
                utf8 = False
                if _different_sidecars(intended, other):
                    sidecar_warning = (
                        f"This Windows build of {name} may miss the index for {shown} or read a different one. "
                        "Use a short path with plain English letters for the file and its index."
                    )
            elif not exists and not needs_utf8(intended.name):
                # A new output may be reachable through a junction to its folder.
                parent = intended.parent
                if alias := ansi_alias(str(parent)):
                    utf8 = not _same_file(parent, Path(alias))
        message = ""
        if (long_path and not long_support) or (utf8 and not utf8_support):
            advice = "Copy or rename it to a short path with plain English letters."
            if not exists:
                output, advice = _output_advice(
                    argument, utf8 and not utf8_support, long_path and not long_support
                )
                if not private_arguments:
                    shown = output
            message = (
                f"This Windows build of {name} can't open {shown}. "
                f"What the command says about this file may be wrong or missing. {advice}"
            )
        elif (utf8 or long_path) and (os_advice := _path_warning(utf8, long_path)):
            if not exists and not private_arguments:
                shown, _ = _output_advice(argument, utf8, long_path)
            message = f"{shown}: {os_advice}"
        if message or sidecar_warning:
            _warn_path(f"{message} {sidecar_warning}".strip(), shown)
