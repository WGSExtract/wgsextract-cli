"""Architecture limits for tools without a qualified native ARM64 runtime."""

import json
from pathlib import Path
from types import EllipsisType

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.native_host import is_arm64_docker_host as is_arm64_docker_host
from wgsextract_cli.core.native_host import is_linux_arm64 as is_linux_arm64

_BROKEN_LONGPHASE = "longphase-2.1.1-h02b7777_0"
_BROKEN_LONGPHASE_REASON = (
    "LongPhase 2.1.1 build h02b7777_0 is unavailable on Linux ARM64: its option "
    "parser loops indefinitely. Use --phaser whatshap; "
    "see https://github.com/WGSExtract/wgsextract-cli/issues/2971."
)


def tool_unsupported_reason(
    tool: str, command: str | None | EllipsisType = ...
) -> str | None:
    """Why ``tool`` can't run here. A caller that has just looked the tool up
    passes its ``command`` (None: not found), so that an older cached lookup
    doesn't answer for it."""
    if not is_linux_arm64():
        return None
    if tool == "longphase":
        return _longphase_build_unsupported_reason(tool, command)
    if tool == "gatk":
        return (
            "GATK is not supported on Linux ARM64 in phase 1: the pinned GKL "
            "native PairHMM/Smith-Waterman kernels are x86-only. A slow "
            "pure-Java fallback is not enabled. Use bcftools calling instead; "
            "native GKL support is tracked in #236 phase 2."
        )
    if tool == "parabricks":
        return (
            "Parabricks --gpu is not supported on Linux ARM64 in phase 1: "
            "no qualified native ARM64 image is available. x86 Docker images "
            "and emulation are not supported. Use the native CPU pipeline instead."
        )
    return None


def tool_install_unsupported_reason(tool: str) -> str | None:
    """Why ``tools install`` can't provide a working ``tool`` here. A build
    already on this computer, working or broken, doesn't change what the
    lockfile would install. Only the known broken build is refused, so an
    unreadable lockfile isn't: ``tools install`` checks what it installed."""
    if tool == "longphase" and is_linux_arm64():
        return _BROKEN_LONGPHASE_REASON if _locks_broken_longphase() else None
    return tool_unsupported_reason(tool)


def require_native_tool(tool: str) -> None:
    if reason := tool_unsupported_reason(tool):
        raise WGSExtractError(reason)


def require_installable_tool(tool: str) -> None:
    if reason := tool_install_unsupported_reason(tool):
        raise WGSExtractError(reason)


def _longphase_build_unsupported_reason(
    tool: str, command: str | None | EllipsisType
) -> str | None:
    """Why the installed LongPhase, or without one the build ``tools install``
    would get, can't run. Any other build is accepted."""
    if command is ...:
        from wgsextract_cli.core.dependencies import get_tool_path

        # Probe only the caller's tool: a literal here would make the command-needs
        # scan attribute LongPhase to every command checking native support.
        command = get_tool_path(tool)
    broken = _is_broken_longphase(command) if command else _locks_broken_longphase()
    return _BROKEN_LONGPHASE_REASON if broken else None


def _locks_broken_longphase() -> bool:
    from wgsextract_cli.core.pixi_tools import locks_conda_build

    return locks_conda_build("phasing", "linux-aarch64", _BROKEN_LONGPHASE)


def _is_broken_longphase(command: str) -> bool:
    from wgsextract_cli.core.pixi_tools import is_pixi_tool_command, pixi_env_prefix

    prefix = (
        pixi_env_prefix("phasing")
        if is_pixi_tool_command(command)
        else Path(command).resolve().parent.parent
    )
    if prefix is None:
        return False
    metadata = prefix / "conda-meta" / f"{_BROKEN_LONGPHASE}.json"
    try:
        record = json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and all(
        record.get(key) == value
        for key, value in {
            "name": "longphase",
            "version": "2.1.1",
            "build": "h02b7777_0",
            "subdir": "linux-aarch64",
        }.items()
    )
