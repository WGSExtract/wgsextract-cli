"""Leaf managed-JAR directory lookup shared by core.dependencies and core.managed_binary_catalog."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

from wgsextract_cli.core import runtime
from wgsextract_cli.core._context_state import active_settings
from wgsextract_cli.core.paths import expand_path


def _managed_jar_dir_impl() -> Path:
    """Writable directory where CLI-installed optional JAR tools are stored."""
    settings = active_settings()
    configured = settings.get("jar_directory")
    if isinstance(configured, str) and configured.strip():
        return Path(expand_path(configured.strip()))
    # A machine install keeps them apart from its shared reference library,
    # which every user may write to: jars are programs.
    if install := runtime.machine_install():
        return install.data_root / "jartools"
    reflib = settings.get("reference_library")
    if isinstance(reflib, str) and reflib.strip():
        return Path(expand_path(reflib.strip()), "jartools")
    return runtime.app_data_root() / "jartools"


def managed_jar_dir() -> Path:
    """Resolve the managed JAR directory, honoring live ``core.dependencies`` patches."""
    deps_mod = sys.modules.get(f"{__package__}.dependencies")
    patched = (
        getattr(deps_mod, "managed_jar_dir", None) if deps_mod is not None else None
    )
    if (
        callable(patched)
        and patched is not _managed_jar_dir_impl
        and patched is not managed_jar_dir
    ):
        return cast(Path, patched())
    return _managed_jar_dir_impl()
