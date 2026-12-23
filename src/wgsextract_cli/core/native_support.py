"""Architecture limits for tools without a qualified native ARM64 runtime."""

import json
from pathlib import Path

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.native_host import is_arm64_docker_host as is_arm64_docker_host
from wgsextract_cli.core.native_host import is_linux_arm64 as is_linux_arm64

_BROKEN_LONGPHASE = "longphase-2.1.1-h02b7777_0"


def tool_unsupported_reason(tool: str) -> str | None:
    if not is_linux_arm64():
        return None
    if tool == "longphase":
        return _longphase_build_unsupported_reason(tool)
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


def require_native_tool(tool: str) -> None:
    if reason := tool_unsupported_reason(tool):
        raise WGSExtractError(reason)


def _longphase_build_unsupported_reason(tool: str) -> str | None:
    """Why the installed LongPhase, or without one the build ``tools install``
    would get, can't run. Any other build is accepted."""
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.pixi_tools import locks_conda_build

    # Probe only the caller's tool: a literal here would make the command-needs
    # scan attribute LongPhase to every command checking native support.
    command = get_tool_path(tool)
    broken = (
        _is_broken_longphase(command)
        if command
        else locks_conda_build("phasing", "linux-aarch64", _BROKEN_LONGPHASE)
    )
    if not broken:
        return None
    return (
        "LongPhase 2.1.1 build h02b7777_0 is unavailable on Linux ARM64: its option "
        "parser loops indefinitely. Use --phaser whatshap; "
        "see https://github.com/WGSExtract/wgsextract-cli/issues/2971."
    )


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
