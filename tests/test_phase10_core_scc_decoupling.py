"""Phase 10 (#2606): runtime monkeypatch-preservation and cold-import regressions."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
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


def test_2606_p10_managed_binary_executables_match_catalog_exactly() -> None:
    from wgsextract_cli.core import _managed_binary_paths, managed_binary_catalog

    expected = {
        tool: {host: spec.executable for host, spec in specs.items()}
        for tool, specs in managed_binary_catalog.MANAGED_BINARIES.items()
    }
    actual = {
        tool: dict(hosts)
        for tool, hosts in _managed_binary_paths.MANAGED_BINARY_EXECUTABLES.items()
    }
    assert actual == expected


def test_2606_p10_managed_jar_dir_honors_live_dependencies_patches_and_cold_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import (
        _managed_jar_dir,
        dependencies,
        managed_binary_catalog,
    )

    assert dependencies.managed_jar_dir is _managed_jar_dir._managed_jar_dir_impl

    spy = MagicMock(wraps=dependencies.managed_jar_dir)
    monkeypatch.setattr(dependencies, "managed_jar_dir", spy)
    assert managed_binary_catalog.managed_binary_dir("dorado").name == "dorado"
    assert spy.call_count == 1

    custom_root = tmp_path / "patched-jars"
    monkeypatch.setattr(dependencies, "managed_jar_dir", lambda: custom_root)
    assert managed_binary_catalog.managed_binary_dir("dorado") == custom_root / "dorado"

    cfg = tmp_path / "config.toml"
    jar_dir = tmp_path / "cold-jars"
    cfg.write_text(f"jar_directory = {json.dumps(str(jar_dir))}\n", encoding="utf-8")
    _run_cold_script(
        f"""
import sys
from pathlib import Path
from wgsextract_cli.core import config, managed_binary_catalog

deps_key = {PKG_PREFIX + "core.dependencies"!r}
assert deps_key not in sys.modules
with config.scoped_config(Path({str(cfg)!r})):
    resolved = managed_binary_catalog.managed_binary_dir("dorado")
assert resolved == Path({str(jar_dir)!r}) / "dorado", resolved
assert deps_key not in sys.modules, "managed_binary_dir unexpectedly imported dependencies"
"""
    )


def test_2606_p10_managed_binary_paths_honors_live_catalog_patches_and_cold_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import (
        _managed_binary_paths,
        dependencies,
        managed_binary_catalog,
        pixi_tools,
    )

    assert (
        managed_binary_catalog.host_platform
        is _managed_binary_paths._host_platform_impl
    )

    spy_host = MagicMock(return_value="win-64")
    monkeypatch.setattr(managed_binary_catalog, "host_platform", spy_host)
    assert _managed_binary_paths.current_host_platform() == "win-64"
    assert pixi_tools.pixi_install_command("plink2") == "wgsextract deps install plink2"
    assert spy_host.call_count >= 2

    fake_exe = str(tmp_path / "patched-dorado")
    monkeypatch.setattr(
        managed_binary_catalog, "managed_executable", lambda tool: fake_exe
    )
    assert dependencies.managed_executable("dorado") == fake_exe

    # Cold import: dependencies.managed_executable resolves unpacked release without
    # loading core.managed_binary_catalog or wgsextract_cli.policy.
    jar_dir = tmp_path / "jars"
    host = _managed_binary_paths._host_platform_impl()
    if host and host in _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"]:
        rel = _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"][host]
        exe_path = jar_dir / "rgatk" / rel
        exe_path.parent.mkdir(parents=True)
        exe_path.touch()
        cfg = tmp_path / "rgatk.toml"
        cfg.write_text(
            f"jar_directory = {json.dumps(str(jar_dir))}\n", encoding="utf-8"
        )
        _run_cold_script(
            f"""
import sys
from pathlib import Path
from wgsextract_cli.core import config, dependencies

catalog_key = {PKG_PREFIX + "core.managed_binary_catalog"!r}
assert catalog_key not in sys.modules
with config.scoped_config(Path({str(cfg)!r})):
    found = dependencies.managed_executable("rgatk")
assert found == {str(exe_path)!r}, found
assert catalog_key not in sys.modules, "dependencies unexpectedly imported managed_binary_catalog"
"""
        )


def test_2606_p10_progress_warn_stalled_honors_live_result_context_and_cold_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.core import progress, result_context

    seen: list[tuple[str, str, dict[str, object]]] = []

    def fake_warn(code: str, message: str, **details: object) -> None:
        seen.append((code, message, details))

    monkeypatch.setattr(result_context, "warn", fake_warn)
    progress._warn_stalled("stalled msg", tool="bwa", minutes=15)
    assert seen == [("aligner_stalled", "stalled msg", {"tool": "bwa", "minutes": 15})]

    _run_cold_script(
        f"""
import logging
import sys
from wgsextract_cli.core import execution_context, progress

rc_key = {PKG_PREFIX + "core.result_context"!r}
assert rc_key not in sys.modules

recorded = []
class FakeResult:
    def warn(self, code, message, **details):
        recorded.append((code, message, details))
        return True

with execution_context.bound(result=FakeResult()):
    progress._warn_stalled("cold stall", tool="minimap2", minutes=20)
assert recorded == [("aligner_stalled", "cold stall", {{"tool": "minimap2", "minutes": 20}})]
assert rc_key not in sys.modules, "progress._warn_stalled unexpectedly imported result_context"
"""
    )


def test_2606_p10_utils_normalize_cmd_honors_live_dependencies_patch_and_cold_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import _managed_binary_paths, dependencies, utils

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda tool: "/opt/fake/bin/" + tool if tool == "mytool" else None,
    )
    assert utils._normalize_subprocess_cmd(["mytool", "--flag"]) == [
        "/opt/fake/bin/mytool",
        "--flag",
    ]

    # Partial-import window: dependencies present without get_tool_path bound yet.
    deps_key = PKG_PREFIX + "core.dependencies"
    monkeypatch.setitem(sys.modules, deps_key, SimpleNamespace())
    assert utils._normalize_subprocess_cmd(["nonexistent_tool_xyz", "--flag"]) == [
        "nonexistent_tool_xyz",
        "--flag",
    ]

    # Cold standalone import of core.utils resolves unpacked managed binary without
    # importing core.dependencies or wgsextract_cli.policy.
    host = _managed_binary_paths._host_platform_impl()
    if host and host in _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"]:
        rel = _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"][host]
        fake_root = tmp_path / "appdata"
        exe_path = fake_root / "jartools" / "rgatk" / rel
        exe_path.parent.mkdir(parents=True)
        exe_path.touch()
        _run_cold_script(
            f"""
import sys
from pathlib import Path
from wgsextract_cli.core import runtime, utils

deps_key = {PKG_PREFIX + "core.dependencies"!r}
policy_key = {PKG_PREFIX + "policy"!r}
assert deps_key not in sys.modules
assert policy_key not in sys.modules

utils.shutil.which = lambda _name: None
runtime.machine_install = lambda: None
runtime.app_data_root = lambda: Path({str(fake_root)!r})

normalized = utils._normalize_subprocess_cmd(["rgatk", "--version"])
assert normalized == [{str(exe_path)!r}, "--version"], normalized
assert deps_key not in sys.modules, "core.utils unexpectedly imported core.dependencies"
assert policy_key not in sys.modules, "core.utils unexpectedly imported policy"
"""
        )


def test_2606_p10_resource_budget_reexports_and_cold_record(tmp_path: Path) -> None:
    from wgsextract_cli.core import (
        _resource_budget,
        pixi_tools,
        resource_policy,
        tool_commands,
        utils,
    )

    assert resource_policy.StageThreadPlan is _resource_budget.StageThreadPlan
    assert (
        resource_policy.get_resource_defaults is _resource_budget.get_resource_defaults
    )
    assert resource_policy.get_resource_threads is _resource_budget.get_resource_threads
    assert utils.get_resource_threads is _resource_budget.get_resource_threads
    assert (
        pixi_tools.windows_gatk_java_options is tool_commands.windows_gatk_java_options
    )

    cfg = tmp_path / "threads.toml"
    cfg.write_text("cpu_threads = 3\n", encoding="utf-8")
    _run_cold_script(
        f"""
import sys
from pathlib import Path
from types import SimpleNamespace
from wgsextract_cli.core import _resource_budget, config, execution_context, resource_policy

rc_key = {PKG_PREFIX + "core.result_context"!r}
assert rc_key not in sys.modules

fake_result = SimpleNamespace(provenance=SimpleNamespace(params={{}}))
with execution_context.bound(result=fake_result):
    plan = _resource_budget.StageThreadPlan(2, 2, 2, 2, 2)
    plan.record()
assert fake_result.provenance.params["thread_plan"]["sort"] == 2
assert rc_key not in sys.modules, "StageThreadPlan.record unexpectedly imported result_context"

with config.scoped_config(Path({str(cfg)!r})):
    assert resource_policy.configured_compression_threads() == "3"
"""
    )
