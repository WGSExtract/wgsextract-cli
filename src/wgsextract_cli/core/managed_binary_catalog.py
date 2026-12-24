"""Pinned catalog and local lookup for CLI-managed binary tool releases.

Isolated from ``core.managed_binaries``'s archive downloader/installer so
``core.dependencies`` and ``core.pixi_tools`` do not pull
``core.ref_library.downloads`` into config and test-startup closures.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core._managed_binary_paths import (
    MANAGED_BINARY_EXECUTABLES,
    _host_platform_impl,
)
from wgsextract_cli.core._managed_binary_paths import (
    _ensure_confined_tool_dir as _ensure_confined_tool_dir,
)
from wgsextract_cli.core._managed_binary_paths import (
    _inside as _inside,
)
from wgsextract_cli.core._managed_binary_paths import (
    _is_link as _is_link,
)
from wgsextract_cli.core._managed_jar_dir import managed_jar_dir
from wgsextract_cli.core.errors import WGSExtractError as WGSExtractError
from wgsextract_cli.policy import dorado_license_policy

ENVIRONMENT = "jartools"  # tools list's label for CLI-managed downloads


@dataclass(frozen=True)
class License:
    """A licence the user must accept before ``tools get`` fetches the tool."""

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


def _dorado(
    pixi_platform: str, platform_name: str, archive: str, sha256: str, size: str
) -> ManagedBinary:
    return ManagedBinary(
        version="2.2.0",
        url=f"{_DORADO_CDN}dorado-2.2.0-{platform_name}.{archive}",
        sha256=sha256,
        size_label=size,
        unpack=f"dorado-2.2.0-{platform_name}/",
        executable=MANAGED_BINARY_EXECUTABLES["dorado"][pixi_platform],
        license=DORADO_LICENSE if _DORADO_POLICY.requires_acceptance else None,
    )


_RGATK_RELEASES = "https://github.com/teepean/rgatk/releases/download/v0.2.0/"


def _rgatk(
    pixi_platform: str, target: str, archive: str, sha256: str, size: str
) -> ManagedBinary:
    return ManagedBinary(
        version="0.2.0",
        url=f"{_RGATK_RELEASES}rgatk-v0.2.0-{target}.{archive}",
        sha256=sha256,
        size_label=size,
        unpack=f"rgatk-v0.2.0-{target}/",
        executable=MANAGED_BINARY_EXECUTABLES["rgatk"][pixi_platform],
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
            executable=MANAGED_BINARY_EXECUTABLES["plink2"]["win-64"],
            large=False,
        ),
    },
    "dorado": {
        "linux-64": _dorado(
            "linux-64",
            "linux-x64",
            "tar.gz",
            "c2376701a48bc6227a9cb5ad1d0b9ada60b5f3c8760a657066131fdf0d9545c4",
            "~3.5 GB",
        ),
        "linux-aarch64": _dorado(
            "linux-aarch64",
            "linux-arm64",
            "tar.gz",
            "5f2056d5d09562cc284b8340e0a0e13a317e2aa8476dc8f442f1a3136049dad5",
            "~1.8 GB",
        ),
        "osx-arm64": _dorado(
            "osx-arm64",
            "osx-arm64",
            "zip",
            "6e5e0291353c9d82044541301803da33119a1a3b46595fcca24f87d7cf79f651",
            "~52 MB",
        ),
        "win-64": _dorado(
            "win-64",
            "win64",
            "zip",
            "7db872d3333e25f76613a634b3c30085851167ece8dc81ecffad0d40ddecebd5",
            "~2.8 GB",
        ),
    },
    "rgatk": {
        "linux-64": _rgatk(
            "linux-64",
            "x86_64-unknown-linux-gnu",
            "tar.gz",
            "a6215b0ab8af4298031f11d33b0bbadd841eb28748cd7372fe00e06bfb786888",
            "~3.2 MB",
        ),
        "linux-aarch64": _rgatk(
            "linux-aarch64",
            "aarch64-unknown-linux-gnu",
            "tar.gz",
            "c1e62da97569d661dbf4cf7ded4f72a44f299679de41f01e9775e25fe161c5b0",
            "~3.2 MB",
        ),
        "osx-arm64": _rgatk(
            "osx-arm64",
            "aarch64-apple-darwin",
            "tar.gz",
            "921da8a8c41c6417ac13143bf94bb27346d15616abef774e1288271209150bd7",
            "~3.0 MB",
        ),
        "osx-64": _rgatk(
            "osx-64",
            "x86_64-apple-darwin",
            "tar.gz",
            "2674a64cd3a890f0bc3e326d5480b6cb99f21000f304e4e4834dd89c3cdf630d",
            "~3.1 MB",
        ),
        "win-64": _rgatk(
            "win-64",
            "x86_64-pc-windows-msvc",
            "zip",
            "53e4991de064c4934038357d1661bba401b9a2b952c1633b0a0ac679bec2cae6",
            "~8.9 MB",
        ),
        "win-arm64": _rgatk(
            "win-arm64",
            "aarch64-pc-windows-msvc",
            "zip",
            "633c7389e8d077a65bf7b07dae14bce6db257d722ac2d0ec183340e66f6c24d5",
            "~8.6 MB",
        ),
    },
}


host_platform = _host_platform_impl


def managed_binary(tool: str) -> ManagedBinary | None:
    """The release ``tools get`` unpacks for ``tool`` on this computer."""
    host = host_platform()
    return MANAGED_BINARIES.get(tool, {}).get(host) if host else None


def license_required(tool: str) -> License | None:
    """The licence the user must accept before ``tool`` installs, if any."""
    spec = managed_binary(tool)
    return spec.license if spec else None


def license_fields(spec: ManagedBinary) -> dict[str, Any]:
    """What ``tools list`` and ``tools get`` report about a release's licence."""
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
    """The ``tools list`` note of an installable release."""
    note = f"Downloads the official {tool} {spec.version} release ({spec.size_label})."
    if spec.license:
        note += f" Licensed under the {spec.license.name}: {spec.license.terms}."
    return note


def managed_binary_dir(tool: str) -> Path:
    """Folder ``tools get`` unpacks ``tool``'s release into:
    ``<managed_jar_dir()>/<tool>``."""
    return managed_jar_dir() / tool


def managed_executable(tool: str) -> str | None:
    """``tool``'s executable as ``tools get`` unpacked it, if it is there."""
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
    """Whether ``tools get`` has unpacked ``tool``, so uninstall can remove
    it (whichever copy PATH finds first)."""
    return managed_executable(tool) is not None
