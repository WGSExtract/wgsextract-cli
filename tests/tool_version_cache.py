"""Worker-scoped tool version cache matching production probe semantics."""

from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path

from wgsextract_cli.core import dependency_checks
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.native_support import tool_unsupported_reason
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.windows_arm64 import unsupported_windows_arm64_tool

_REAL_GET_TOOL_VERSION = dependency_checks.get_tool_version
_CACHE: dict[tuple[object, ...], str] = {}


def _file_fingerprint(path_str: str) -> tuple[str, int, int] | None:
    try:
        st = Path(path_str).stat()
    except OSError:
        return None
    return (path_str, st.st_mtime_ns, st.st_size)


def cached_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
    """Cache successful tool version probes across tests in the same worker.

    Mirrors ``dependency_checks.get_tool_version``: platform gates run on every
    call, missing or failing probes are never cached, and the cache key includes
    platform identity plus executable file fingerprints.
    """
    if reason := (
        unsupported_windows_arm64_tool(tool) or tool_unsupported_reason(tool)
    ):
        return f"Error: {reason}"
    cmd_base = get_tool_path(tool)
    if not cmd_base:
        return None
    full_cmd = _tool_command_parts(cmd_base)
    executable = shutil.which(full_cmd[0]) or full_cmd[0]
    fingerprints = (
        _file_fingerprint(executable),
        *(_file_fingerprint(arg) for arg in full_cmd[1:] if Path(arg).is_absolute()),
    )
    key: tuple[object, ...] = (
        tool,
        tuple(full_cmd),
        fingerprints,
        sys.platform,
        platform.machine(),
    )
    cached = _CACHE.get(key)
    if cached is not None:
        return cached if full_banner else cached.partition("\n")[0]
    version = _REAL_GET_TOOL_VERSION(tool, full_banner=True)
    if version is None or version.startswith("Error:"):
        return version
    _CACHE[key] = version
    return version if full_banner else version.partition("\n")[0]
