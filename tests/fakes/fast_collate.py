"""Avoid htslib's per-bucket thread-pool churn on tiny `samtools collate` test inputs.

In htslib, `samtools collate -u -O --no-PG -@ N -n 64` opens 64 temporary BGZF
buckets and tears down a thread pool per bucket (~1.3 s on a 10 KB test BAM
versus ~9 ms with `-@ 0`), while producing byte-for-byte identical uncompressed
BAM output. Because `utils.popen` records the production command line before
calling `ProcessRegistry.spawn`, rewriting `-@ N` to `-@ 0` at spawn preserves
every recorded-command, provenance, fingerprint, and resource-plan assertion.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core import process_registry

_REAL_SAMTOOLS = (
    Path(p).resolve() if (p := shutil.which("samtools")) is not None else None
)


def _is_real_samtools(exe: str, env: Mapping[str, str] | None) -> bool:
    if _REAL_SAMTOOLS is None:
        return False
    path_env = env.get("PATH") if env is not None else None
    resolved = shutil.which(exe, path=path_env) if Path(exe).name == exe else exe
    if not resolved:
        return False
    try:
        return Path(resolved).resolve() == _REAL_SAMTOOLS
    except OSError:
        return False


def _rewrite_collate_threads(
    command: Sequence[str], env: Mapping[str, str] | None
) -> list[str] | None:
    cmd = [str(part) for part in command]
    if len(cmd) < 6 or cmd[1] != "collate":
        return None
    if "--no-PG" not in cmd or "-u" not in cmd or "-O" not in cmd:
        return None
    if not _is_real_samtools(cmd[0], env):
        return None
    for i in range(2, len(cmd) - 1):
        if cmd[i] == "-@" and cmd[i + 1] != "0":
            rewritten = list(cmd)
            rewritten[i + 1] = "0"
            return rewritten
    return None


def install_fast_samtools_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rewrite real `samtools collate -u -O --no-PG -@ N` to `-@ 0` at spawn."""
    current_spawn = process_registry.ProcessRegistry.spawn

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        env = kwargs.get("env")
        rewritten = _rewrite_collate_threads(
            command, env if isinstance(env, Mapping) else None
        )
        return current_spawn(
            self, key, rewritten if rewritten is not None else command, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)
