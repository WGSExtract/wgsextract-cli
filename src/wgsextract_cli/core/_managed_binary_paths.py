"""Platform and local-executable lookup for CLI-managed binary releases.

Kept free of ``wgsextract_cli.policy``, ``core.config``, and
``core.dependencies`` so ``core.pixi_tools``, ``core.dependencies``, and
``core.utils`` can check or locate unpacked managed binaries without pulling
release licence metadata or the config/policy SCC into tool resolution.
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path
from types import MappingProxyType
from typing import cast

from wgsextract_cli.core import windows_arm64
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import is_reparse_link

# Relative executable path under ``managed_binary_dir(tool)``, by tool then Pixi platform.
# ``core.managed_binary_catalog.MANAGED_BINARIES`` uses this map as its single source of truth.
MANAGED_BINARY_EXECUTABLES: MappingProxyType[str, MappingProxyType[str, str]] = (
    MappingProxyType(
        {
            "plink2": MappingProxyType({"win-64": "plink2.exe"}),
            "dorado": MappingProxyType(
                {
                    "linux-64": "release/bin/dorado",
                    "linux-aarch64": "release/bin/dorado",
                    "osx-arm64": "release/bin/dorado",
                    "win-64": "release/bin/dorado.exe",
                }
            ),
            "rgatk": MappingProxyType(
                {
                    "linux-64": "release/rgatk",
                    "linux-aarch64": "release/rgatk",
                    "osx-arm64": "release/rgatk",
                    "osx-64": "release/rgatk",
                    "win-64": "release/rgatk.exe",
                    "win-arm64": "release/rgatk.exe",
                }
            ),
            "bonefish": MappingProxyType(
                {
                    "linux-64": "release/bonefish",
                    "linux-aarch64": "release/bonefish",
                    "osx-arm64": "release/bonefish",
                }
            ),
        }
    )
)


def _host_platform_impl() -> str | None:
    """This computer's Pixi platform name, where a managed release may apply."""
    machine = platform.machine().lower()
    if sys.platform == "win32":
        native = windows_arm64.windows_native_machine()
        if native == 0x8664:
            return "win-64"
        if native == windows_arm64.IMAGE_FILE_MACHINE_ARM64:
            return "win-arm64"
        return None
    if sys.platform.startswith("linux"):
        return {"x86_64": "linux-64", "aarch64": "linux-aarch64"}.get(machine)
    if sys.platform == "darwin":
        return {"arm64": "osx-arm64", "x86_64": "osx-64"}.get(machine)
    return None


def current_host_platform() -> str | None:
    """Resolve host platform, honoring live ``core.managed_binary_catalog`` patches."""
    catalog_mod = sys.modules.get(f"{__package__}.managed_binary_catalog")
    patched = (
        getattr(catalog_mod, "host_platform", None) if catalog_mod is not None else None
    )
    if (
        callable(patched)
        and patched is not _host_platform_impl
        and patched is not current_host_platform
    ):
        return cast(str | None, patched())
    return _host_platform_impl()


def is_managed_binary_tool(tool: str) -> bool:
    """Whether ``tool`` has any CLI-managed binary releases defined."""
    return tool in MANAGED_BINARY_EXECUTABLES


def managed_executable_relpath(tool: str) -> str | None:
    """Relative executable path for ``tool`` on this computer's platform, if any."""
    host = current_host_platform()
    if not host:
        return None
    by_host = MANAGED_BINARY_EXECUTABLES.get(tool)
    return by_host.get(host) if by_host is not None else None


def has_managed_binary(tool: str) -> bool:
    """Whether ``tools install`` unpacks a managed release for ``tool`` on this host."""
    return managed_executable_relpath(tool) is not None


def _is_link(path: Path) -> bool:
    try:
        return is_reparse_link(path.lstat())
    except (FileNotFoundError, NotADirectoryError):
        return False


def _inside(path: Path, folder: Path) -> bool:
    try:
        return path.resolve().is_relative_to(folder.resolve())
    except (OSError, RuntimeError):
        return False


def _ensure_confined_tool_dir(folder: Path, *, create: bool = False) -> None:
    """Refuse a symlinked/redirected managed tool directory before sweeping or writing."""
    parent = folder.parent
    if _is_link(parent):
        raise WGSExtractError(
            f"Refusing to manage tool directory inside a symbolic link: {parent}"
        )
    if create:
        parent.mkdir(parents=True, exist_ok=True)
    if _is_link(folder):
        raise WGSExtractError(
            f"Refusing to manage a symlinked tool directory: {folder}"
        )
    if create and not folder.exists():
        folder.mkdir(exist_ok=True)
    if folder.exists():
        if not folder.is_dir() or not _inside(folder, parent):
            raise WGSExtractError(
                f"Managed tool directory resolves outside its parent: {folder}"
            )


def managed_executable_in(tool: str, jar_dir: Path) -> str | None:
    """``tool``'s unpacked executable under ``jar_dir``, if present and confined."""
    relpath = managed_executable_relpath(tool)
    if relpath is None:
        return None
    folder = jar_dir / tool
    if _is_link(folder.parent) or _is_link(folder) or not folder.is_dir():
        return None
    path = folder / relpath
    if _is_link(path) or not path.is_file():
        return None
    if not _inside(path, folder):
        return None
    return str(path)
