"""Active Pixi prefix metadata and child-process environment adjustment.

Kept separate from ``pixi_tools`` so low-level subprocess helpers such as
``ref_library.lookup`` can adjust child environments without creating a cycle
through ``process_registry`` and ``tool_catalog``.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import runtime
from wgsextract_cli.core.paths import absolute_path, expand_path


class PixiPrefixInfo(NamedTuple):
    name: str
    prefix: Path
    lock_hash: str | None


def _env_bin_dirs(prefix: Path, windows: bool) -> tuple[Path, ...]:
    if windows:
        return (
            prefix,
            prefix / "Library" / "mingw-w64" / "bin",
            prefix / "Library" / "usr" / "bin",
            prefix / "Library" / "bin",
            prefix / "Scripts",
            prefix / "bin",
        )
    return (prefix / "bin",)


def _is_relative_to(path: str, parent: str) -> bool:
    # resolve() can fail on broken Windows paths or symlink loops.
    try:
        return Path(path).resolve().is_relative_to(Path(parent).resolve())
    except (OSError, RuntimeError):
        return False


def current_pixi_prefix_info() -> PixiPrefixInfo | None:
    """Metadata from ``sys.prefix/conda-meta/pixi`` when running a Pixi Python."""
    prefix = Path(sys.prefix)
    marker = prefix / "conda-meta" / "pixi"
    try:
        if not marker.is_file():
            return None
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("environment_name")
    if not isinstance(name, str) or not name.strip():
        return None
    lock_hash = data.get("environment_lock_file_hash")
    return PixiPrefixInfo(
        name=name.strip(),
        prefix=prefix,
        lock_hash=lock_hash
        if isinstance(lock_hash, str) and lock_hash.strip()
        else None,
    )


def pixi_tool_prefix(path: str) -> Path | None:
    """The active Pixi prefix containing a resolved tool, if any."""
    expanded_path = str(absolute_path(expand_path(path)))
    pixi_prefix = os.environ.get("PIXI_PREFIX")
    if pixi_prefix and _is_relative_to(expanded_path, pixi_prefix):
        return Path(pixi_prefix)
    conda_prefix = os.environ.get("CONDA_PREFIX")
    if (
        conda_prefix
        and _is_pixi_environment_active()
        and _is_relative_to(expanded_path, conda_prefix)
    ):
        return Path(conda_prefix)
    prefix_info = current_pixi_prefix_info()
    if prefix_info is not None and _is_relative_to(
        expanded_path, str(prefix_info.prefix)
    ):
        return prefix_info.prefix
    return None


def _is_pixi_environment_active() -> bool:
    pixi_env_vars = (
        "PIXI_EXE",
        "PIXI_IN_SHELL",
        "PIXI_PROJECT_MANIFEST",
        "PIXI_PROJECT_NAME",
        "PIXI_PROJECT_ROOT",
        "PIXI_PROJECT_VERSION",
    )
    return any(os.environ.get(env_var) for env_var in pixi_env_vars)


def pixi_subprocess_env(
    command: Sequence[str], inherited: Mapping[str, str]
) -> dict[str, str] | None:
    """Return an updated child env when launching directly into an unactivated
    Pixi ``sys.prefix``, or ``None`` if ``inherited`` already has what it needs.

    Preserves all caller-supplied environment overrides and leaves commands
    outside ``sys.prefix`` untouched.
    """
    if not command:
        return None
    prefix_info = current_pixi_prefix_info()
    if prefix_info is None:
        return None
    executable = str(command[0])
    if not Path(executable).is_absolute() or not _is_relative_to(
        executable, str(prefix_info.prefix)
    ):
        return None
    exe_name = Path(executable).name.lower()
    if exe_name in {"pixi", "pixi.exe", "pixi.cmd", "pixi.bat"}:
        return None

    windows = runtime.is_windows_host()
    bin_dirs = [
        str(d) for d in _env_bin_dirs(prefix_info.prefix, windows) if d.is_dir()
    ]
    path_key = (
        next((k for k in inherited if k.upper() == "PATH"), "PATH")
        if windows
        else "PATH"
    )
    current_path = inherited.get(path_key, "")
    path_entries = current_path.split(os.pathsep) if current_path else []
    missing_bins = [d for d in bin_dirs if d not in path_entries]
    needs_conda_prefix = not inherited.get("CONDA_PREFIX")

    jvm_candidates = (
        (
            prefix_info.prefix / "Library" / "lib" / "jvm",
            prefix_info.prefix / "lib" / "jvm",
        )
        if windows
        else (prefix_info.prefix / "lib" / "jvm",)
    )
    jvm_dir = next((p for p in jvm_candidates if p.is_dir()), None)
    needs_java_home = jvm_dir is not None and not inherited.get("JAVA_HOME")
    server_lib = (jvm_dir / "lib" / "server") if jvm_dir is not None else None
    needs_java_ld = (
        server_lib is not None
        and server_lib.is_dir()
        and not inherited.get("JAVA_LD_LIBRARY_PATH")
    )

    if not (missing_bins or needs_conda_prefix or needs_java_home or needs_java_ld):
        return None

    child = dict(inherited)
    if missing_bins:
        child[path_key] = os.pathsep.join([*missing_bins, *path_entries])
    if needs_conda_prefix:
        child["CONDA_PREFIX"] = str(prefix_info.prefix)
    if needs_java_home and jvm_dir is not None:
        child["JAVA_HOME"] = str(jvm_dir)
    if needs_java_ld and server_lib is not None:
        child["JAVA_LD_LIBRARY_PATH"] = str(server_lib)
    return child
