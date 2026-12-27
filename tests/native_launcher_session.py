"""Capture host and PATH before tests simulate other platforms or hide Go."""

import os
import shutil
from pathlib import Path

from wgsextract_cli.core.windows_arm64 import windows_native_machine

HOST_IS_WINDOWS = os.name == "nt"
HOST_IS_WINDOWS_ARM64 = HOST_IS_WINDOWS and windows_native_machine() == 0xAA64

_cache: Path | None = None
_go: str | None = None


def configure_native_python_launcher(cache: Path) -> None:
    global _cache, _go
    _cache = cache
    _go = shutil.which("go")


def launcher_build_inputs() -> tuple[Path, str]:
    if _cache is None:
        raise RuntimeError(
            "Native Python tool launcher needs the pytest session cache."
        )
    if _go is None:
        raise RuntimeError(
            "Native Windows ARM64 stand-in tools require the locked native Go compiler."
        )
    return _cache, _go
