"""Per-session cross-worker probe cache for tool versions and ``pixi info --json``.

Shares read-only, binary- and manifest-fingerprinted probe results across tests
and xdist workers within a single pytest session using immutable per-key JSON
files under ``build_lock`` (Windows-safe: an existing published file is never
overwritten). Only public seams (``dependency_checks.get_tool_version`` and
``pixi_tools.run_captured``) are hooked — never ``ProcessRegistry.spawn`` — so
every cache miss runs production's own bounded, cancellable execution path.
Caching is bypassed whenever runtime boundaries are monkeypatched,
``sys.platform`` is mocked, a custom child ``env`` is passed, or an executable
does not match the pinned real binary from the initial host ``PATH``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.prepared_data import cacheable_tool
from wgsextract_cli.core import (
    dependency_checks,
    operation_signals,
    pixi_tools,
    process_registry,
    utils,
)
from wgsextract_cli.core.dependencies import tool_versions
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.tool_commands import _tool_command_parts

_REAL_PLATFORM = sys.platform
_REAL_SPAWN = process_registry.ProcessRegistry.spawn
_REAL_RUN_COMMAND = utils.run_command
_REAL_RUN_CAPTURED = process_registry.run_captured
_REAL_RUN_CAPTURED_PIPES = process_registry.run_captured_pipes
_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SUBPROCESS_POPEN = subprocess.Popen
_REAL_WHICH = shutil.which
_INITIAL_PATH = os.environ.get("PATH")

_TRUSTED_SPAWN_MODULES = frozenset(
    {
        "wgsextract_cli.core.process_registry",
        "tests.fakes.fast_collate",
        "tests.fakes.in_process_cli",
        "tests.fast_htslib_queries",
    }
)

_MEM_LOCK = threading.Lock()
_INITIAL_TOOL_PATHS: dict[str, Path | None] = {}
_VERSION_MEM: dict[str, str] = {}
_PIXI_INFO_MEM: dict[str, tuple[str, str]] = {}


def _resolve_initial_tool(name: str) -> Path | None:
    """Resolve ``name`` once against the initial host PATH before test overrides."""
    with _MEM_LOCK:
        if name in _INITIAL_TOOL_PATHS:
            return _INITIAL_TOOL_PATHS[name]
    found = _REAL_WHICH(name, path=_INITIAL_PATH)
    resolved: Path | None = None
    if found and cacheable_tool(found):
        try:
            resolved = Path(found).resolve()
        except OSError:
            resolved = None
    with _MEM_LOCK:
        _INITIAL_TOOL_PATHS[name] = resolved
    return resolved


_REAL_PIXI = _resolve_initial_tool("pixi")


def _session_cache_dir(tmp_path_factory: pytest.TempPathFactory, subdir: str) -> Path:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    return base / "wgse-session-probes" / subdir


def _entry_path(cache_dir: Path, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return cache_dir / f"{digest}.json"


def _read_immutable_entry(cache_dir: Path, key: str) -> Any | None:
    path = _entry_path(cache_dir, key)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict) and payload.get("key") == key:
        return payload.get("value")
    return None


def _write_immutable_entry(cache_dir: Path, key: str, value: Any) -> None:
    """Publish an immutable per-key JSON entry once; never overwrite an existing file."""
    target = _entry_path(cache_dir, key)
    if target.is_file():
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(target) + ".lock"):
        if target.is_file():
            return
        tmp = target.with_name(
            f".{target.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(
                json.dumps({"key": key, "value": value}),
                encoding="utf-8",
            )
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)


def _runtime_unmodified(trusted_spawns: Collection[Any]) -> bool:
    """Return True only when probe execution seams and platform are unmocked."""
    if (
        sys.platform != _REAL_PLATFORM
        or dependency_checks.sys.platform != _REAL_PLATFORM
    ):
        return False
    if (
        utils.run_command is not _REAL_RUN_COMMAND
        or process_registry.run_captured is not _REAL_RUN_CAPTURED
        or process_registry.run_captured_pipes is not _REAL_RUN_CAPTURED_PIPES
        or subprocess.run is not _REAL_SUBPROCESS_RUN
        or subprocess.Popen is not _REAL_SUBPROCESS_POPEN
        or shutil.which is not _REAL_WHICH
    ):
        return False
    if "spawn" in process_registry.proc_registry.__dict__:
        instance_spawn = process_registry.proc_registry.__dict__["spawn"]
        if (
            instance_spawn not in trusted_spawns
            and getattr(instance_spawn, "__module__", None)
            not in _TRUSTED_SPAWN_MODULES
        ):
            return False
    current_spawn = process_registry.ProcessRegistry.spawn
    if current_spawn is _REAL_SPAWN or current_spawn in trusted_spawns:
        return True
    return getattr(current_spawn, "__module__", None) in _TRUSTED_SPAWN_MODULES


def _match_pinned_binary(tool: str, exe: str) -> Path | None:
    """Return resolved Path only if ``exe`` is the real pinned host binary for ``tool``."""
    pinned = _resolve_initial_tool(tool)
    if pinned is None:
        return None
    candidate = shutil.which(exe) if os.sep not in exe and "/" not in exe else exe
    if not candidate or not cacheable_tool(candidate):
        return None
    try:
        resolved = Path(candidate).resolve()
    except OSError:
        return None
    return resolved if resolved == pinned else None


def _pixi_info_cache_key(
    cmd: list[str],
    *,
    cwd: str | os.PathLike[str] | None,
) -> str | None:
    """Return a fingerprint key for exact real-Pixi ``pixi info --json`` queries."""
    if _REAL_PIXI is None or len(cmd) not in (3, 5) or cmd[1:3] != ["info", "--json"]:
        return None
    manifest: Path | None = None
    if len(cmd) == 5:
        if cmd[3] != "--manifest-path":
            return None
        raw_manifest = Path(cmd[4])
        manifest = (
            (Path(cwd) / raw_manifest).absolute()
            if cwd is not None and not raw_manifest.is_absolute()
            else raw_manifest.absolute()
        )
    exe = cmd[0]
    resolved_exe_str = (
        shutil.which(exe) if os.sep not in exe and "/" not in exe else exe
    )
    if not resolved_exe_str:
        return None
    try:
        resolved_exe = Path(resolved_exe_str).resolve()
    except OSError:
        return None
    if resolved_exe != _REAL_PIXI:
        return None

    roots: list[Path] = []
    files: list[Path] = [resolved_exe]
    cwd_key: str | None = None
    if manifest is not None:
        roots.append(manifest.parent)
        files.append(manifest)
    else:
        cwd_path = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        cwd_key = str(cwd_path)
        roots.extend([cwd_path, *cwd_path.parents])
        if inherited := os.environ.get("PIXI_PROJECT_MANIFEST"):
            inherited_manifest = Path(inherited).absolute()
            files.append(inherited_manifest)
            roots.append(inherited_manifest.parent)
    for root in roots:
        files.extend(
            root / name
            for name in (
                "pixi.toml",
                "pyproject.toml",
                "pixi.lock",
                ".pixi/config.toml",
            )
        )
    files.extend(pixi_tools._pixi_config_paths())
    existing_stamps = [
        [str(path), list(stamp)]
        for path in dict.fromkeys(files)
        if (stamp := file_stamp(path)) is not None
    ]
    overrides = sorted(
        [key, value]
        for key, value in os.environ.items()
        if key == "PIXI_NO_CONFIG" or key.startswith("CONDA_OVERRIDE_")
    )
    return json.dumps(
        [
            str(resolved_exe),
            str(manifest) if manifest is not None else None,
            cwd_key,
            existing_stamps,
            overrides,
        ]
    )


def install_session_probe_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    extra_version_modules: Sequence[Any] = (),
    trusted_spawns: Collection[Any] = (),
) -> None:
    """Install per-session cross-worker caches for tool versions and ``pixi info``."""
    version_dir = _session_cache_dir(tmp_path_factory, "tool-versions")
    pixi_dir = _session_cache_dir(tmp_path_factory, "pixi-info")
    prev_get_version = dependency_checks.get_tool_version

    def fast_get_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
        if not _runtime_unmodified(trusted_spawns):
            return prev_get_version(tool, full_banner=full_banner)
        if reason := (
            dependency_checks.unsupported_windows_arm64_tool(tool)
            or dependency_checks.tool_unsupported_reason(tool)
        ):
            return f"Error: {reason}"
        cmd_base = dependency_checks.get_tool_path(tool)
        if not cmd_base:
            return prev_get_version(tool, full_banner=full_banner)
        full_cmd = _tool_command_parts(cmd_base)
        try:
            checked = dependency_checks.assert_native_windows_command(full_cmd)
        except (OSError, ValueError) as error:
            return f"Error: {error}"
        # Only cache direct single-binary invocations of the real pinned host tool.
        if len(full_cmd) != 1 or dependency_checks._optional_pixi_env(full_cmd):
            return prev_get_version(tool, full_banner=full_banner)
        resolved = _match_pinned_binary(tool, checked or full_cmd[0])
        if resolved is None:
            return prev_get_version(tool, full_banner=full_banner)
        stamp = file_stamp(resolved)
        if stamp is None:
            return prev_get_version(tool, full_banner=full_banner)
        key = json.dumps([tool, str(resolved), list(stamp)])
        with _MEM_LOCK:
            version = _VERSION_MEM.get(key)
        if version is None:
            disk_val = _read_immutable_entry(version_dir, key)
            if isinstance(disk_val, str):
                with _MEM_LOCK:
                    _VERSION_MEM[key] = disk_val
                version = disk_val
        if version is not None:
            operation_signals.checkpoint()
            cmd_key = (tool, *full_cmd)
            fingerprint: tuple[object, ...] = (resolved, stamp, None)
            tool_versions[cmd_key] = fingerprint, version
            return version if full_banner else version.partition("\n")[0]
        version = prev_get_version(tool, full_banner=True)
        if version is None or version.startswith("Error:"):
            return version
        if _runtime_unmodified(trusted_spawns):
            with _MEM_LOCK:
                _VERSION_MEM[key] = version
            _write_immutable_entry(version_dir, key, version)
        return version if full_banner else version.partition("\n")[0]

    monkeypatch.setattr(dependency_checks, "get_tool_version", fast_get_tool_version)
    for mod in extra_version_modules:
        monkeypatch.setattr(mod, "get_tool_version", fast_get_tool_version)

    prev_run_captured = pixi_tools.run_captured

    def cached_pixi_run_captured(
        command: Sequence[str],
        *,
        timeout: float,
        stdin: Any = subprocess.DEVNULL,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        check: bool = False,
        checkpoint: Callable[[], None] = operation_signals.checkpoint,
        during_cleanup: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = [str(part) for part in command]
        cache_key = (
            _pixi_info_cache_key(cmd_list, cwd=cwd)
            if (
                env is None
                and not during_cleanup
                and stdin in (None, subprocess.DEVNULL)
                and _runtime_unmodified(trusted_spawns)
            )
            else None
        )
        if cache_key is not None:
            with _MEM_LOCK:
                cached = _PIXI_INFO_MEM.get(cache_key)
            if cached is None:
                disk_val = _read_immutable_entry(pixi_dir, cache_key)
                if isinstance(disk_val, list) and len(disk_val) == 2:
                    cached = (str(disk_val[0]), str(disk_val[1]))
                    with _MEM_LOCK:
                        _PIXI_INFO_MEM[cache_key] = cached
            if cached is not None:
                checkpoint()
                return subprocess.CompletedProcess(command, 0, cached[0], cached[1])

        result = prev_run_captured(
            command,
            timeout=timeout,
            stdin=stdin,
            cwd=cwd,
            env=env,
            check=check,
            checkpoint=checkpoint,
            during_cleanup=during_cleanup,
        )
        if (
            cache_key is not None
            and result.returncode == 0
            and isinstance(result.stdout, str)
            and isinstance(result.stderr, str)
            and _runtime_unmodified(trusted_spawns)
        ):
            entry = (result.stdout, result.stderr)
            with _MEM_LOCK:
                _PIXI_INFO_MEM[cache_key] = entry
            _write_immutable_entry(pixi_dir, cache_key, [entry[0], entry[1]])
        return result

    monkeypatch.setattr(pixi_tools, "run_captured", cached_pixi_run_captured)
