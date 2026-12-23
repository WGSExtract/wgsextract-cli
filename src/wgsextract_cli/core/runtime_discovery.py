"""Bounded startup checks for Python and PowerShell PATH candidates."""

import os
import shutil
import subprocess
import time
from collections.abc import Iterator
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


def _powershell(name: str) -> bool:
    return name.lower().removesuffix(".exe") in {"powershell", "pwsh"}


def runtime_candidates(*names: str) -> Iterator[str]:
    """Enumerate PATH entries in launch order without executing a runtime."""
    seen: set[Path] = set()
    for name in names:
        shell = _powershell(name)
        for directory in os.get_exec_path():
            folder = Path(directory)
            if shell and (not folder.is_absolute() or folder == Path.cwd()):
                continue
            if shell and os.name == "nt":
                # which() can implicitly search cwd and accepts batch files via PATHEXT.
                candidate = folder / (
                    name if name.lower().endswith(".exe") else name + ".EXE"
                )
                if not candidate.is_file():
                    continue
            else:
                # Preserve explicitly relative Python PATH entries, not an implicit cwd.
                found = shutil.which(str(folder.absolute() / name))
                if found is None:
                    continue
                candidate = Path(found)
            if candidate not in seen:
                seen.add(candidate)
                yield str(candidate)


def find_runtime(*names: str) -> str | None:
    """Return the first candidate that starts; cache checks for at most a minute."""
    for candidate in runtime_candidates(*names):
        try:
            info = Path(candidate).stat()
        except OSError:
            continue
        if _starts(
            candidate,
            info.st_size,
            info.st_mtime_ns,
            int(time.monotonic() // 60),
            _powershell(Path(candidate).name),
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
