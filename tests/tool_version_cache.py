"""Worker-scoped tool-version probe cache matching production semantics."""

from __future__ import annotations

import platform
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from wgsextract_cli.core import dependency_checks, operation_signals
from wgsextract_cli.core.dependencies import tool_versions
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.tool_commands import _tool_command_parts

_REAL_GET_TOOL_VERSION = dependency_checks.get_tool_version
_CACHE: dict[
    tuple[tuple[str, ...], tuple[object, ...], tuple[str, str]],
    str,
] = {}


def _platform_key() -> tuple[str, str]:
    return (dependency_checks.sys.platform, platform.machine())


def _worker_cache_key(
    cmd_key: tuple[str, ...],
    fingerprint: tuple[object, ...],
    current_platform: tuple[str, str],
) -> tuple[tuple[str, ...], tuple[object, ...], tuple[str, str]]:
    """Normalize direct tool symlinks (such as ``only_tools`` host bins) to
    their resolved executable so identical real binaries share cached probes."""
    if len(cmd_key) == 2:
        executable = Path(cmd_key[1])
        if executable.is_symlink():
            resolved = executable.resolve()
            return (
                (cmd_key[0], str(resolved)),
                (resolved, file_stamp(resolved), *fingerprint[2:]),
                current_platform,
            )
    return (cmd_key, fingerprint, current_platform)


def _seed_tool_versions(current_platform: tuple[str, str]) -> None:
    """Populate production's per-process cache with entries for this platform."""
    for (cmd_key, fingerprint, cached_platform), version in _CACHE.items():
        if cached_platform == current_platform:
            tool_versions[cmd_key] = fingerprint, version


def cached_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
    """Cache successful tool version probes across tests in the same worker.

    Mirrors ``dependency_checks.get_tool_version``: platform, native-Windows,
    and optional Pixi environment gates run on every call, missing or failing
    probes are never cached, and the cache key includes executable/argument
    file stamps, optional Pixi install stamp, and platform identity.
    """
    if reason := (
        dependency_checks.unsupported_windows_arm64_tool(tool)
        or dependency_checks.tool_unsupported_reason(tool)
    ):
        return f"Error: {reason}"
    cmd_base = dependency_checks.get_tool_path(tool)
    if not cmd_base:
        return _REAL_GET_TOOL_VERSION(tool, full_banner=full_banner)
    full_cmd = _tool_command_parts(cmd_base)
    try:
        checked = dependency_checks.assert_native_windows_command(full_cmd)
    except (OSError, ValueError) as error:
        return f"Error: {error}"
    optional_env = dependency_checks._optional_pixi_env(full_cmd)
    install_stamp = None
    if optional_env:
        install_stamp = dependency_checks.pixi_run_install_stamp(full_cmd, optional_env)
        if install_stamp is None:
            return _REAL_GET_TOOL_VERSION(tool, full_banner=full_banner)
        if "--no-install" not in full_cmd:
            full_cmd.insert(full_cmd.index("run") + 1, "--no-install")
        if "--frozen" not in full_cmd:
            full_cmd.insert(full_cmd.index("--no-install") + 1, "--frozen")

    cmd_key = (tool, *full_cmd)
    executable = Path(checked or shutil.which(full_cmd[0]) or full_cmd[0])
    fingerprint: tuple[object, ...] = (
        executable,
        file_stamp(executable),
        install_stamp,
        *(
            (arg, file_stamp(Path(arg)))
            for arg in full_cmd[1:]
            if Path(arg).is_absolute()
        ),
    )
    current_platform = _platform_key()
    worker_key = _worker_cache_key(cmd_key, fingerprint, current_platform)
    cached = _CACHE.get(worker_key)
    if cached is not None:
        operation_signals.checkpoint()
        tool_versions[cmd_key] = fingerprint, cached
        return _REAL_GET_TOOL_VERSION(tool, full_banner=full_banner)
    tool_versions.pop(cmd_key, None)
    version = _REAL_GET_TOOL_VERSION(tool, full_banner=True)
    if version is None or version.startswith("Error:"):
        return version
    _CACHE[worker_key] = version
    return version if full_banner else version.partition("\n")[0]


def install_tool_version_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable worker-scoped tool-version caching for the current test."""
    _seed_tool_versions(_platform_key())
    monkeypatch.setattr(dependency_checks, "get_tool_version", cached_tool_version)


@pytest.fixture
def reuse_tool_versions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reuse fingerprinted real tool version probes across tests in a worker."""
    start_platform = _platform_key()
    install_tool_version_cache(monkeypatch)
    try:
        yield
    finally:
        if _platform_key() == start_platform:
            for cmd_key, (fingerprint, version) in tool_versions.items():
                if not version.startswith("Error:"):
                    _CACHE[_worker_cache_key(cmd_key, fingerprint, start_platform)] = (
                        version
                    )
