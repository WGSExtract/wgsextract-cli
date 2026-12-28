"""The Conda package that installed a tool, from its environment's records.

A leaf module: aligner selection uses it without the readiness checks.
"""

from __future__ import annotations

import json
import os
import shlex
from functools import lru_cache
from pathlib import Path
from typing import Any

from wgsextract_cli.core import runtime
from wgsextract_cli.core.pixi_tools import is_pixi_tool_command, pixi_env_prefix


def _tool_file(path: str, tool: str) -> Path | None:
    """The file a resolved tool runs: ``path``, or for a ``pixi run -e ENV``
    launcher the tool's file in that environment."""
    if not is_pixi_tool_command(path):
        return Path(path)
    try:
        argv = shlex.split(path, posix=not runtime.is_windows_host())
    except ValueError:
        return None
    env = next(
        (b for a, b in zip(argv, argv[1:], strict=False) if a == "-e"), "default"
    )
    prefix = pixi_env_prefix(env)
    if prefix is None:
        return None
    for folder in ("bin", "Scripts", "Library/bin"):
        candidate = prefix / folder / Path(argv[-1]).name
        if candidate.exists():
            return candidate
    return prefix / "bin" / Path(argv[-1] or tool).name


def package_build(path: str, tool: str) -> str | None:
    """The Conda build string of the package that installed ``tool``, if any."""
    record = package_record(path, tool)
    build = record.get("build") if record else None
    return str(build) if build else None


def package_record(path: str, tool: str) -> dict[str, Any] | None:
    """The Conda record (name, version, build, ...) of the package that
    installed ``tool`` at ``path``, if any."""
    file = _tool_file(path, tool)
    if file is None:
        return None
    for candidate in dict.fromkeys((file, file.resolve())):
        prefix = next(
            (p for p in candidate.parents if (p / "conda-meta").is_dir()), None
        )
        if prefix is None:
            continue
        # On Windows, shutil.which can say tool.EXE for a packaged tool.exe.
        relative = os.path.normcase(candidate.relative_to(prefix))
        record = _owners(str(prefix)).get(relative)
        if record:
            return record
    return None


@lru_cache(maxsize=16)
def _owners(prefix: str) -> dict[str, dict[str, Any]]:
    """Each file of the Conda environment at ``prefix``, by its relative
    path, mapped to the package record that installed it."""
    owners: dict[str, dict[str, Any]] = {}
    for meta in sorted(Path(prefix, "conda-meta").glob("*.json")):
        try:
            record = json.loads(meta.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or "name" not in record:
            continue
        files = record.get("files")
        if not isinstance(files, list) or not all(
            isinstance(name, str) for name in files
        ):
            continue
        summary = {
            key: record.get(key)
            for key in ("name", "version", "build", "channel", "sha256", "license")
        }
        for name in files:
            owners.setdefault(os.path.normcase(str(name).replace("\\", "/")), summary)
    return owners
