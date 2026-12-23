"""Bounded startup checks for Python and PowerShell PATH candidates."""

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.process_registry import managed_process, wait_for_process


@lru_cache(maxsize=128)
def _starts(
    path: str,
    size: int,
    modified: int,
    minute: int,
    powershell: bool,
    timeout: float,
) -> bool:
    args = (
        ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"]
        if powershell
        else ["-I", "-S", "-c", "pass"]
    )
    startup = None
    if sys.platform == "win32":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
    # Leave timeouts and launch errors out of the cache. The managed process
    # owns the entire group/job even if a wrapper launches another interpreter.
    with managed_process(
        [path, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        startupinfo=startup,
    ) as process:
        return wait_for_process(process, timeout, checkpoint=checkpoint) == 0


def _powershell(name: str) -> bool:
    return name.lower().removesuffix(".exe") in {"powershell", "pwsh"}


def _runtime_candidates(*names: str) -> Iterator[str]:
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


def runtime_on_path(*names: str) -> str | None:
    """Find a runtime without launching it, for availability checks only."""
    return next(_runtime_candidates(*names), None)


def find_runtime(*names: str) -> str | None:
    """Return the first candidate that starts; cache checks for at most a minute."""
    checkpoint()
    deadline = time.monotonic() + 4
    inconclusive = None
    for candidate in _runtime_candidates(*names):
        checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return inconclusive or candidate
        try:
            info = Path(candidate).stat()
            if _starts(
                candidate,
                info.st_size,
                info.st_mtime_ns,
                time.monotonic_ns() // 60_000_000_000,
                _powershell(Path(candidate).name),
                min(2.0, remaining),
            ):
                return candidate
        except subprocess.TimeoutExpired:
            inconclusive = inconclusive or candidate
        except OSError:
            continue
    return inconclusive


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
