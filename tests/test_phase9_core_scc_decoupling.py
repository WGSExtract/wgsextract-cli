"""Phase 9 (#2606): runtime monkeypatch-preservation and cold-import regressions."""

from __future__ import annotations

import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG_PREFIX = "wgsextract_cli" + "."


def _run_cold_script(script: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_2606_p9_reload_settings_honors_live_and_wrapping_cache_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import config, dependencies, remote_input

    cfg = tmp_path / "config.toml"
    cfg.write_text("cpu_threads = 2\n", encoding="utf-8")

    deps_spy = MagicMock(wraps=dependencies.clear_tool_caches)
    monkeypatch.setattr(dependencies, "clear_tool_caches", deps_spy)
    with config.scoped_config(cfg):
        config.reload_settings()
    assert deps_spy.call_count == 1

    # When dependencies is absent from sys.modules, reload_settings falls back
    # to remote_input.clear_remote_input_cache without importing dependencies.
    deps_key = PKG_PREFIX + "core.dependencies"
    remote_key = PKG_PREFIX + "core.remote_input"
    monkeypatch.delitem(sys.modules, deps_key, raising=False)
    remote_spy = MagicMock(wraps=remote_input.clear_remote_input_cache)
    monkeypatch.setattr(remote_input, "clear_remote_input_cache", remote_spy)
    with config.scoped_config(cfg):
        config.reload_settings()
    assert remote_spy.call_count == 1
    assert deps_key not in sys.modules

    # When neither subsystem is loaded, reload_settings imports neither.
    monkeypatch.delitem(sys.modules, remote_key, raising=False)
    with config.scoped_config(cfg):
        config.reload_settings()
    assert deps_key not in sys.modules
    assert remote_key not in sys.modules


def test_2606_p9_config_args_honors_live_temp_directory_and_cold_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import config, temp_directory

    spy = MagicMock(wraps=temp_directory.configured_temp_directory)
    monkeypatch.setattr(temp_directory, "configured_temp_directory", spy)
    cfg = tmp_path / "config.toml"
    scratch = tmp_path / "scratch"
    cfg.write_text(f'temp_directory = "{scratch.as_posix()}"\n', encoding="utf-8")
    with config.scoped_config(cfg):
        args = config.config_args()
    assert spy.call_count == 1
    assert "--tmp-dir" in args
    assert args[args.index("--tmp-dir") + 1] == str(scratch.resolve())

    # Cold-import fallback in an isolated process must not import temp_directory.
    _run_cold_script(
        f"""
import sys
from pathlib import Path
from wgsextract_cli.core import config

tmp_key = {PKG_PREFIX + "core.temp_directory"!r}
assert tmp_key not in sys.modules

cfg = Path({str(cfg)!r})
expected = str(Path({str(scratch)!r}).resolve())
with config.scoped_config(cfg):
    args = config.config_args()
assert "--tmp-dir" in args, args
assert args[args.index("--tmp-dir") + 1] == expected, args
assert tmp_key not in sys.modules, "config_args unexpectedly imported temp_directory"
"""
    )


def test_2606_p9_atomic_write_honors_live_and_wrapping_atomic_output_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import (
        _atomic_write,
        atomic_output,
        config,
        users_workspace,
    )

    spy = MagicMock(wraps=atomic_output.atomic_write)
    monkeypatch.setattr(atomic_output, "atomic_write", spy)

    cfg = tmp_path / "config.toml"
    with config.scoped_config(cfg):
        config.save_config({"cpu_threads": 4})
    assert spy.call_count == 1
    assert "cpu_threads = 4" in cfg.read_text(encoding="utf-8")

    initial = tmp_path / "initial.toml"
    assert users_workspace.write_initial_config(initial, "cpu_threads = 2\n") is True
    assert spy.call_count == 2
    assert initial.read_text(encoding="utf-8") == "cpu_threads = 2\n"

    # Direct leaf call with before_replace failure cleans up staged partial file.
    target = tmp_path / "guarded.toml"
    target.write_text("original", encoding="utf-8")
    before_calls: list[str] = []

    def abort() -> None:
        before_calls.append("abort")
        raise RuntimeError("lock lost")

    with pytest.raises(RuntimeError, match="lock lost"):
        _atomic_write._atomic_write_impl(target, b"stale", before_replace=abort)
    assert before_calls == ["abort"]
    assert target.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob(".*.partial*"))


def test_2606_p9_save_config_cold_import_does_not_load_atomic_output(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "cold-config.toml"
    cfg.write_text("cpu_threads = 1\n", encoding="utf-8")
    if sys.platform != "win32":
        cfg.chmod(0o640)
    expected_mode = stat.S_IMODE(cfg.stat().st_mode)

    _run_cold_script(
        f"""
import stat
import sys
from pathlib import Path
from wgsextract_cli.core import config, users_workspace

atomic_key = {PKG_PREFIX + "core.atomic_output"!r}
assert atomic_key not in sys.modules

cfg = Path({str(cfg)!r})
with config.scoped_config(cfg):
    config.save_config({{"cpu_threads": 3}})
assert "cpu_threads = 3" in cfg.read_text(encoding="utf-8")
assert stat.S_IMODE(cfg.stat().st_mode) == {expected_mode}

initial = cfg.parent / "boot.toml"
assert users_workspace.write_initial_config(initial, "cpu_threads = 2\\n") is True
assert initial.read_text(encoding="utf-8") == "cpu_threads = 2\\n"
assert atomic_key not in sys.modules, "save_config unexpectedly imported atomic_output"
"""
    )


def test_2606_p9_ref_library_lookup_honors_live_network_policy_and_cold_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.core import network_policy
    from wgsextract_cli.core.ref_library import lookup

    spy = MagicMock(wraps=network_policy.network_mode)
    monkeypatch.setattr(network_policy, "network_mode", spy)
    with network_policy.network_options("full", False):
        env_full = lookup.restricted_hts_env(
            ["samtools", "view", "https://example.org/sample.cram"], {}
        )
    assert spy.call_count == 1
    assert env_full is not None and "all_proxy" not in env_full

    # Local commands always stay offline even under network_mode="full".
    with network_policy.network_options("full", False):
        env_local = lookup.restricted_hts_env(["samtools", "view", "sample.cram"], {})
    assert env_local is not None and env_local.get("all_proxy") == "http://["

    monkeypatch.setattr(network_policy, "network_mode", lambda: "off")
    env_off = lookup.restricted_hts_env(
        ["samtools", "view", "https://example.org/sample.cram"], {}
    )
    assert env_off is not None and env_off.get("all_proxy") == "http://["

    # Cold-import check in an isolated process: no network_policy import needed.
    _run_cold_script(
        f"""
import sys
from wgsextract_cli.core import execution_context
from wgsextract_cli.core._context_state import ConfigState
from wgsextract_cli.core.ref_library import lookup

net_key = {PKG_PREFIX + "core.network_policy"!r}
assert net_key not in sys.modules

cmd = ["samtools", "view", "https://example.org/sample.cram"]

# Default offline mode blocks network via invalid proxy.
env_off = lookup.restricted_hts_env(cmd, {{}})
assert env_off is not None and env_off.get("all_proxy") == "http://["

# Context network_mode="full" allows explicit remote URL.
with execution_context.bound(network_mode="full"):
    env_full = lookup.restricted_hts_env(cmd, {{}})
assert env_full is not None and "all_proxy" not in env_full

# Context network_mode="low" requires allow_large_download=True.
with execution_context.bound(network_mode="low", allow_large_download=False):
    env_low_blocked = lookup.restricted_hts_env(cmd, {{}})
assert env_low_blocked is not None and env_low_blocked.get("all_proxy") == "http://["
with execution_context.bound(network_mode="low", allow_large_download=True):
    env_low_ok = lookup.restricted_hts_env(cmd, {{}})
assert env_low_ok is not None and "all_proxy" not in env_low_ok

# ConfigState network_mode="full" works even without core.config imported.
with execution_context.bound(config=ConfigState(values={{"network_mode": "full"}}, loaded=True)):
    env_state = lookup.restricted_hts_env(cmd, {{}})
assert env_state is not None and "all_proxy" not in env_state

# Loaded core.config settings["network_mode"] = "full" also works without network_policy.
from wgsextract_cli.core import config
with execution_context.bound(config=ConfigState(values={{"network_mode": "full"}}, loaded=True)):
    env_cfg = lookup.restricted_hts_env(cmd, {{}})
assert env_cfg is not None and "all_proxy" not in env_cfg

assert net_key not in sys.modules, "restricted_hts_env unexpectedly imported network_policy"
"""
    )


def test_2606_p9_reexported_identities_preserved() -> None:
    from wgsextract_cli.core import errors, file_lock, result_files, results

    assert file_lock.__dict__["WGSExtractError"] is errors.WGSExtractError
    assert results.SCHEMA_ID == result_files.SCHEMA_ID
    assert results.MANIFEST_SUFFIX == result_files.MANIFEST_SUFFIX
    assert results.MANIFESTS_DIR == result_files.MANIFESTS_DIR
    assert results.manifest_dir_for is result_files.manifest_dir_for
    assert results.manifest_base_dir is result_files.manifest_base_dir
    assert results.manifest_path_for is result_files.manifest_path_for
    assert results.FileRecord is result_files.FileRecord
    assert results.file_kind is result_files.file_kind
