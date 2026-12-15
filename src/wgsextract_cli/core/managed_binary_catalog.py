"""Pinned catalog and local lookup for CLI-managed binary tool releases.

Isolated from ``core.managed_binaries``'s archive downloader/installer so
``core.dependencies`` and ``core.pixi_tools`` do not pull
``core.ref_library.downloads`` into config and test-startup closures.
"""

from __future__ import annotations

import platform
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import windows_arm64
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.policy import dorado_license_policy

ENVIRONMENT = "jartools"  # deps list's label for CLI-managed downloads


@dataclass(frozen=True)
class License:
    """A licence the user must accept before ``deps install`` fetches the tool."""

    name: str
    terms: str
    url: str


@dataclass(frozen=True)
class ManagedBinary:
    """An official release archive. ``unpack`` is the archive member install
    unpacks: a file, or a folder ending in ``/`` (installed as ``release``).
    ``executable`` is the tool's path under ``managed_binary_dir(tool)``.
    ``large`` asks for ``--allow-large-download`` under ``--network low``."""

    version: str
    url: str
    sha256: str
    size_label: str
    unpack: str
    executable: str
    license: License | None = None
    large: bool = True

    @property
    def installed(self) -> str:
        """What install leaves in ``managed_binary_dir(tool)``."""
        return "release" if self.unpack.endswith("/") else self.unpack


_DORADO_POLICY = dorado_license_policy()
DORADO_LICENSE = License(
    name=_DORADO_POLICY.name,
    terms=_DORADO_POLICY.terms,
    url=_DORADO_POLICY.url,
)
_DORADO_CDN = "https://cdn.oxfordnanoportal.com/software/analysis/"


def _dorado(platform_name: str, archive: str, sha256: str, size: str) -> ManagedBinary:
    exe = "dorado.exe" if platform_name == "win64" else "dorado"
    return ManagedBinary(
        version="2.2.0",
        url=f"{_DORADO_CDN}dorado-2.2.0-{platform_name}.{archive}",
        sha256=sha256,
        size_label=size,
        unpack=f"dorado-2.2.0-{platform_name}/",
        executable=f"release/bin/{exe}",
        license=DORADO_LICENSE if _DORADO_POLICY.requires_acceptance else None,
    )


_RGATK_RELEASES = "https://github.com/teepean/rgatk/releases/download/v0.1.0/"


def _rgatk(target: str, archive: str, sha256: str, size: str) -> ManagedBinary:
    exe = "rgatk.exe" if archive == "zip" else "rgatk"
    return ManagedBinary(
        version="0.1.0",
        url=f"{_RGATK_RELEASES}rgatk-v0.1.0-{target}.{archive}",
        sha256=sha256,
        size_label=size,
        unpack=f"rgatk-v0.1.0-{target}/",
        executable=f"release/{exe}",
        large=False,
    )


# By tool, then by Pixi platform.
# - PLINK 2 has no Bioconda win-64 build; its author publishes versioned
#   Windows builds (GPL-3). The generic x86-64 build, not AVX2, runs on any
#   64-bit Intel or AMD CPU.
# - Dorado has no conda package; ONT publishes per-platform releases (their
#   Linux and Windows builds bundle CUDA). The Linux ARM64 build is ONT's
#   default one (CUDA 12), not the CUDA 13 build for Jetson Thor / DGX Spark.
MANAGED_BINARIES: dict[str, dict[str, ManagedBinary]] = {
    "plink2": {
        "win-64": ManagedBinary(
            version="2.0.0-b.1.4 (7 Nov 2026)",
            url="https://s3.amazonaws.com/plink2-assets/beta1/plink2_win64_20261107.zip",
            sha256="0a7c1bff1d5a3a7a01a27f789c4fbd92f7631c7ed27fd376b8c36fe2cf6f3f48",
            size_label="~11 MB",
            unpack="plink2.exe",
            executable="plink2.exe",
            large=False,
        ),
    },
    "dorado": {
        "linux-64": _dorado(
            "linux-x64",
            "tar.gz",
            "c2376701a48bc6227a9cb5ad1d0b9ada60b5f3c8760a657066131fdf0d9545c4",
            "~3.5 GB",
        ),
        "linux-aarch64": _dorado(
            "linux-arm64",
            "tar.gz",
            "5f2056d5d09562cc284b8340e0a0e13a317e2aa8476dc8f442f1a3136049dad5",
            "~1.8 GB",
        ),
        "osx-arm64": _dorado(
            "osx-arm64",
            "zip",
            "6e5e0291353c9d82044541301803da33119a1a3b46595fcca24f87d7cf79f651",
            "~52 MB",
        ),
        "win-64": _dorado(
            "win64",
            "zip",
            "7db872d3333e25f76613a634b3c30085851167ece8dc81ecffad0d40ddecebd5",
            "~2.8 GB",
        ),
    },
    "rgatk": {
        "linux-64": _rgatk(
            "x86_64-unknown-linux-gnu",
            "tar.gz",
            "c293153d353ed4c5de7552d62ca7a5c4f1ac900645a3bd1adb1f59e4f6b27890",
            "~3.2 MB",
        ),
        "linux-aarch64": _rgatk(
            "aarch64-unknown-linux-gnu",
            "tar.gz",
            "0c8df9c0a9d07788da6b11b98ecb151977e508c962b175f691779453ffd18b34",
            "~3.2 MB",
        ),
        "osx-arm64": _rgatk(
            "aarch64-apple-darwin",
            "tar.gz",
            "656f2c626a45a7c56e0118293e05be9f185caa392cedeae9a77492114bd3a33f",
            "~3.0 MB",
        ),
        "osx-64": _rgatk(
            "x86_64-apple-darwin",
            "tar.gz",
            "4fdb1e671baa8bc38e6fbed0de2ddc2423e194db5c385b23a3bd532bf0bdb667",
            "~3.1 MB",
        ),
        "win-64": _rgatk(
            "x86_64-pc-windows-msvc",
            "zip",
            "2f3d7d98dbda79ef4f1a50d3b47065685201bf444b1c1f0e984e8ad0cdda1431",
            "~8.8 MB",
        ),
        "win-arm64": _rgatk(
            "aarch64-pc-windows-msvc",
            "zip",
            "8880bda46a7d0b7237cdafccdf7ee1c26ad8c0e12bdb9d0f511023e7b15a6c27",
            "~8.4 MB",
        ),
    },
}


def host_platform() -> str | None:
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


def managed_binary(tool: str) -> ManagedBinary | None:
    """The release ``deps install`` unpacks for ``tool`` on this computer."""
    host = host_platform()
    return MANAGED_BINARIES.get(tool, {}).get(host) if host else None


def license_required(tool: str) -> License | None:
    """The licence the user must accept before ``tool`` installs, if any."""
    spec = managed_binary(tool)
    return spec.license if spec else None


def license_fields(spec: ManagedBinary) -> dict[str, Any]:
    """What ``deps list`` and ``deps install`` report about a release's licence."""
    if spec.license is None:
        return {}
    return {
        "license": {
            "name": spec.license.name,
            "terms": spec.license.terms,
            "url": spec.license.url,
        }
    }


def describe(tool: str, spec: ManagedBinary) -> str:
    """The ``deps list`` note of an installable release."""
    note = f"Downloads the official {tool} {spec.version} release ({spec.size_label})."
    if spec.license:
        note += f" Licensed under the {spec.license.name}: {spec.license.terms}."
    return note


def managed_binary_dir(tool: str) -> Path:
    """Folder ``deps install`` unpacks ``tool``'s release into:
    ``<managed_jar_dir()>/<tool>``."""
    from wgsextract_cli.core.dependencies import managed_jar_dir

    return managed_jar_dir() / tool


def _is_link(path: Path) -> bool:
    from wgsextract_cli.core.paths import is_reparse_link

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


def managed_executable(tool: str) -> str | None:
    """``tool``'s executable as ``deps install`` unpacked it, if it is there."""
    spec = managed_binary(tool)
    if spec is None:
        return None
    folder = managed_binary_dir(tool)
    if _is_link(folder.parent) or _is_link(folder) or not folder.is_dir():
        return None
    path = folder / spec.executable
    if _is_link(path) or not path.is_file():
        return None
    if not _inside(path, folder):
        return None
    return str(path)


def is_managed(tool: str) -> bool:
    """Whether ``deps install`` has unpacked ``tool``, so uninstall can remove
    it (whichever copy PATH finds first)."""
    return managed_executable(tool) is not None
