"""Staged files and live processes left by interrupted workflow steps."""

import contextlib
import glob
import logging
import os
from pathlib import Path

from wgsextract_cli.core.paths import PathInput

RUN_TAG = "WGSEXTRACT_STEP_RUN"


def remove_partials(path: PathInput) -> None:
    """Delete the staged ``.<name>.<id>.partial<suffix>`` copies of ``path``
    that core.atomic_output left behind when a run was killed."""
    final = Path(path)
    suffix = "".join(final.suffixes)
    base = final.name[: -len(suffix)] if suffix else final.name
    if not final.parent.is_dir():
        return
    pattern = f".{glob.escape(base)}.*.partial{glob.escape(suffix)}*"
    for stale in final.parent.glob(pattern):
        logging.info(f"Removing {stale.name}, left by an interrupted run.")
        with contextlib.suppress(OSError):
            stale.unlink()


def tagged_processes(tags: set[str]) -> list[str]:
    """Live processes started by a step run tagged with one of ``tags``."""
    import psutil

    found = []
    for process in psutil.process_iter(["name"]):
        if process.pid == os.getpid():
            continue
        try:
            tag = process.environ().get(RUN_TAG)
        except (psutil.Error, OSError, SystemError):
            continue
        if tag in tags:
            found.append(f"{process.info['name']} (pid {process.pid})")
    return found
