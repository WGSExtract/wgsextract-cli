"""Per-session cross-worker probe cache for tool versions and ``pixi info --json``.

Shares read-only, binary- and manifest-fingerprinted probe results across tests
and xdist workers within a single pytest session using atomic JSON publication
under ``build_lock``. Only public seams (``dependency_checks.get_tool_version``
and ``ProcessRegistry.spawn``) are hooked, and every platform, missing-tool,
and error path falls through to production unchanged.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import _CompletedProcess, _deliver_stream
from wgsextract_cli.core import (
    dependency_checks,
    operation_signals,
    pixi_tools,
    process_registry,
)
from wgsextract_cli.core.dependencies import tool_versions
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.tool_commands import _tool_command_parts

_MEM_LOCK = threading.Lock()
_VERSION_MEM: dict[str, str] = {}
_PIXI_INFO_MEM: dict[str, tuple[str, str]] = {}


def _session_store(tmp_path_factory: pytest.TempPathFactory, filename: str) -> Path:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    return base / "wgse-session-probes" / filename


def _load_json(store: Path) -> dict[str, Any]:
    try:
        data = json.loads(store.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json_entry(store: Path, key: str, value: Any) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(store) + ".lock"):
        data = _load_json(store)
        if data.get(key) == value:
            return
        data[key] = value
        tmp = store.with_name(f".{store.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, store)
        finally:
            tmp.unlink(missing_ok=True)


def _pixi_info_cache_key(
    cmd: list[str],
    *,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
) -> str | None:
    """Return a fingerprint key for exact ``pixi info --json`` queries, or None."""
    if len(cmd) not in (3, 5) or cmd[1:3] != ["info", "--json"]:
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
    path_env = env.get("PATH") if env is not None else None
    real_pixi = shutil.which("pixi", path=path_env)
    if not real_pixi:
        return None
    exe = cmd[0]
    resolved_exe_str = (
        shutil.which(exe, path=path_env)
        if os.sep not in exe and "/" not in exe
        else exe
    )
    if not resolved_exe_str:
        return None
    try:
        resolved_exe = Path(resolved_exe_str).resolve()
        if resolved_exe != Path(real_pixi).resolve():
            return None
    except OSError:
        return None

    active_env = env if env is not None else os.environ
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
        if inherited := active_env.get("PIXI_PROJECT_MANIFEST"):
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
        for key, value in active_env.items()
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
) -> None:
    """Install per-session cross-worker caches for tool versions and ``pixi info``."""
    version_store = _session_store(tmp_path_factory, "tool-versions.json")
    pixi_store = _session_store(tmp_path_factory, "pixi-info.json")
    prev_get_version = dependency_checks.get_tool_version

    def fast_get_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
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
            dependency_checks.assert_native_windows_command(full_cmd)
        except (OSError, ValueError) as error:
            return f"Error: {error}"
        optional_env = dependency_checks._optional_pixi_env(full_cmd)
        install_stamp = None
        if optional_env:
            install_stamp = dependency_checks.pixi_run_install_stamp(
                full_cmd, optional_env
            )
            if install_stamp is None:
                return prev_get_version(tool, full_banner=full_banner)
        resolved = Path(shutil.which(full_cmd[0]) or full_cmd[0])
        try:
            resolved = resolved.resolve()
        except OSError:
            pass
        arg_stamps = [
            [arg, list(file_stamp(Path(arg)) or ())]
            for arg in full_cmd[1:]
            if Path(arg).is_absolute()
        ]
        key = json.dumps(
            [
                tool,
                str(resolved),
                list(file_stamp(resolved) or ()),
                full_cmd[1:],
                arg_stamps,
                repr(install_stamp),
            ]
        )
        with _MEM_LOCK:
            version = _VERSION_MEM.get(key)
        if version is None:
            disk = _load_json(version_store)
            with _MEM_LOCK:
                for k, v in disk.items():
                    if isinstance(v, str):
                        _VERSION_MEM[k] = v
                version = _VERSION_MEM.get(key)
        if version is not None:
            operation_signals.checkpoint()
            cmd_key = (tool, *full_cmd)
            fingerprint: tuple[object, ...] = (
                resolved,
                file_stamp(resolved),
                install_stamp,
                *(
                    (arg, file_stamp(Path(arg)))
                    for arg in full_cmd[1:]
                    if Path(arg).is_absolute()
                ),
            )
            tool_versions[cmd_key] = fingerprint, version
            return version if full_banner else version.partition("\n")[0]
        version = prev_get_version(tool, full_banner=True)
        if version is None or version.startswith("Error:"):
            return version
        with _MEM_LOCK:
            _VERSION_MEM[key] = version
        _save_json_entry(version_store, key, version)
        return version if full_banner else version.partition("\n")[0]

    monkeypatch.setattr(dependency_checks, "get_tool_version", fast_get_tool_version)
    for mod in extra_version_modules:
        monkeypatch.setattr(mod, "get_tool_version", fast_get_tool_version)

    prev_spawn = process_registry.ProcessRegistry.spawn

    def cached_pixi_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        stdin = kwargs.get("stdin")
        if factory is None and stdin in (None, subprocess.DEVNULL):
            cwd = kwargs.get("cwd")
            env = kwargs.get("env")
            cache_key = _pixi_info_cache_key(
                cmd_list,
                cwd=cwd,
                env=env if isinstance(env, Mapping) else None,
            )
            if cache_key is not None:
                with _MEM_LOCK:
                    cached = _PIXI_INFO_MEM.get(cache_key)
                if cached is None:
                    disk = _load_json(pixi_store)
                    with _MEM_LOCK:
                        for k, v in disk.items():
                            if isinstance(v, list) and len(v) == 2:
                                _PIXI_INFO_MEM[k] = (str(v[0]), str(v[1]))
                        cached = _PIXI_INFO_MEM.get(cache_key)
                if cached is None:
                    proc = subprocess.run(
                        cmd_list,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        cwd=cwd,
                        env=env,
                        check=False,
                    )
                    if proc.returncode != 0:
                        return prev_spawn(self, name, cmd, factory=factory, **kwargs)
                    cached = (proc.stdout, proc.stderr)
                    with _MEM_LOCK:
                        _PIXI_INFO_MEM[cache_key] = cached
                    _save_json_entry(pixi_store, cache_key, [cached[0], cached[1]])
                stdout_text, stderr_text = cached
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target,
                    stdout_text,
                    text=text,
                    fallback_stream=None,
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target,
                    stderr_text,
                    text=text,
                    fallback_stream=None,
                )
                return _CompletedProcess(
                    cmd_list,
                    0,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", cached_pixi_spawn)
