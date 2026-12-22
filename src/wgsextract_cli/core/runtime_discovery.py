"""Bounded startup checks for Python and PowerShell PATH candidates."""

import os
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=128)
def _starts(
    path: str,
    size: int,
    modified: int,
    minute: int,
    powershell: bool,
) -> bool:
    args = (
        ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"]
        if powershell
        else ["-I", "-S", "-c", "pass"]
    )
    try:
        result = subprocess.run(
            [path, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def find_runtime(*names: str) -> str | None:
    """Return the first candidate that starts; cache checks for at most a minute."""
    for name in names:
        candidates = [shutil.which(name)]
        candidates.extend(
            shutil.which(str(Path(directory).absolute() / name))
            for directory in os.get_exec_path()
        )
        for found in candidates:
            if found is None:
                continue
            candidate = str(Path(found).absolute())
            try:
                info = Path(candidate).stat()
            except OSError:
                continue
            if _starts(
                candidate,
                info.st_size,
                info.st_mtime_ns,
                int(time.monotonic() // 60),
                "powershell" in name.lower() or "pwsh" in name.lower(),
            ):
                return candidate
    return None


def require_runtime(*names: str) -> str:
    """Resolve a required runtime or explain why an installed alias is insufficient."""
    found = find_runtime(*names)
    if found is None:
        raise FileNotFoundError(
            f"No working runtime found ({', '.join(names)}). Install a working "
            "runtime or select its executable path; a Store alias may be present "
            "but unable to start."
        )
    return found
