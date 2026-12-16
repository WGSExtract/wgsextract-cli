"""Phase 10 (#2606): runtime monkeypatch-preservation and cold-import regressions."""

from __future__ import annotations

import json
import shutil
import stat
import struct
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


def _write_pe(path: Path, machine: int) -> None:
    header = bytearray(64)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 64)
    path.write_bytes(header + b"PE\0\0" + struct.pack("<H", machine) + bytes(18))


def _write_dummy_executable(path: Path, host: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".exe":
        _write_pe(path, 0xAA64 if host == "win-arm64" else 0x8664)
    else:
        path.touch()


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
        runtime,
    )

    assert (
        managed_binary_catalog.host_platform
        is _managed_binary_paths._host_platform_impl
    )

    spy_host = MagicMock(return_value="win-64")
    monkeypatch.setattr(managed_binary_catalog, "host_platform", spy_host)
    assert _managed_binary_paths.current_host_platform() == "win-64"
    assert (
        pixi_tools.pixi_install_command("plink2") == "wgsextract tools install plink2"
    )
    assert spy_host.call_count >= 2

    # When managed_binary_catalog is loaded, pixi_install_command also honors live
    # patches to managed_binary_catalog.managed_binary and MANAGED_BINARIES.
    from tests.fake_tool_launchers import python_tool

    fake_pixi = python_tool(
        tmp_path / "fake-pixi",
        "pixi",
        "import sys\n"
        'if len(sys.argv) > 1 and sys.argv[1] == "list":\n'
        '    print(\'[{"name":"samtools"}]\')\n'
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n",
    )
    monkeypatch.setenv("PIXI_EXE", str(fake_pixi))
    monkeypatch.setattr(managed_binary_catalog, "managed_binary", lambda _tool: None)
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    assert "samtools" not in managed_binary_catalog.MANAGED_BINARIES
    baseline_install = pixi_tools.pixi_install_command("samtools")
    assert baseline_install is not None and "install" in baseline_install
    monkeypatch.setattr(
        managed_binary_catalog, "MANAGED_BINARIES", {"samtools": {}}, raising=True
    )
    assert pixi_tools.pixi_install_command("samtools") is None

    fake_spec = SimpleNamespace(version="test")
    monkeypatch.setattr(
        managed_binary_catalog,
        "managed_binary",
        lambda tool: fake_spec if tool == "samtools" else None,
    )
    assert (
        pixi_tools.pixi_install_command("samtools")
        == "wgsextract tools install samtools"
    )

    fake_exe = str(tmp_path / "patched-dorado")
    monkeypatch.setattr(
        managed_binary_catalog, "managed_executable", lambda tool: fake_exe
    )
    monkeypatch.setattr(
        managed_binary_catalog, "MANAGED_BINARIES", {"dorado": {}}, raising=True
    )
    assert dependencies.managed_executable("dorado") == fake_exe

    # Cold import: dependencies.managed_executable resolves unpacked release without
    # loading core.managed_binary_catalog or wgsextract_cli.policy.
    jar_dir = tmp_path / "jars"
    host = _managed_binary_paths._host_platform_impl()
    if host and host in _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"]:
        rel = _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"][host]
        exe_path = jar_dir / "rgatk" / rel
        _write_dummy_executable(exe_path, host)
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


def test_2606_p10_utils_normalize_cmd_honors_live_patches_and_import_order_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import (
        _managed_binary_paths,
        dependencies,
        pixi_tools,
        utils,
    )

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

    # Live patch to pixi_tools.windows_gatk_java_options is honored by core.utils.
    # Use neutral non-GATK argv so native Windows ARM64 never rejects it before the spy runs.
    gatk_calls: list[list[str]] = []

    def fake_gatk_options(command: list[str]) -> list[str]:
        gatk_calls.append(list(command))
        return [*command, "--patched"]

    monkeypatch.setattr(pixi_tools, "windows_gatk_java_options", fake_gatk_options)
    patched = utils._normalize_subprocess_cmd(
        [
            "/opt/fake/bin/tool",
            "Main",
            "--java-options",
            "-Xmx2g",
        ]
    )
    assert gatk_calls == [
        [
            "/opt/fake/bin/tool",
            "Main",
            "--java-options",
            "-Xmx2g",
        ]
    ]
    assert patched[-1] == "--patched"

    # Cold standalone import of core.utils resolves unpacked managed binary (with valid
    # PE header on Windows ARM64/x64) without importing core.config or policy.
    host = _managed_binary_paths._host_platform_impl()
    if host and host in _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"]:
        rel = _managed_binary_paths.MANAGED_BINARY_EXECUTABLES["rgatk"][host]
        fake_root = tmp_path / "appdata"
        exe_path = fake_root / "jartools" / "rgatk" / rel
        _write_dummy_executable(exe_path, host)
        _run_cold_script(
            f"""
import shutil
import sys
from pathlib import Path
from wgsextract_cli.core import runtime, utils

cfg_key = {PKG_PREFIX + "core.config"!r}
policy_key = {PKG_PREFIX + "policy"!r}
assert cfg_key not in sys.modules
assert policy_key not in sys.modules

shutil.which = lambda _name: None
runtime.machine_install = lambda: None
runtime.app_data_root = lambda: Path({str(fake_root)!r})

normalized = utils._normalize_subprocess_cmd(["rgatk", "--version"])
assert normalized == [{str(exe_path)!r}, "--version"], normalized
assert cfg_key not in sys.modules, "core.utils unexpectedly imported core.config"
assert policy_key not in sys.modules, "core.utils unexpectedly imported policy"
"""
        )

    # Identical argv before and after `import wgsextract_cli.core.dependencies` for
    # discvrseq (configured JAR + Java 17 on PATH) and java17 (on PATH).
    if sys.platform != "win32":
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        fake_java = fake_bin / "java"
        fake_java.write_text(
            "#!/bin/sh\necho 'openjdk version \"17.0.9\"' >&2\n", encoding="utf-8"
        )
        fake_java.chmod(stat.S_IRWXU)
        fake_pixi = tmp_path / "disabled-pixi"
        fake_pixi.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        fake_pixi.chmod(stat.S_IRWXU)
        fake_jar = tmp_path / "DISCVRseq-test.jar"
        fake_jar.write_bytes(b"PK\x03\x04")
        _run_cold_script(
            f"""
import os
import sys
from wgsextract_cli.core import _context_state, utils

deps_key = {PKG_PREFIX + "core.dependencies"!r}
cfg_key = {PKG_PREFIX + "core.config"!r}
policy_key = {PKG_PREFIX + "policy"!r}
assert deps_key not in sys.modules
assert cfg_key not in sys.modules
assert policy_key not in sys.modules

# Point PIXI_EXE at a failing stub so hosts with Pixi + java17 installed still
# exercise the PATH Java 17 fallback deterministically.
os.environ["PIXI_EXE"] = {str(fake_pixi)!r}
os.environ["PATH"] = {str(fake_bin)!r}
_context_state.PROCESS_CONFIG.values["discvrseq_jar"] = {str(fake_jar)!r}

before_discvr = utils._normalize_subprocess_cmd(["discvrseq", "PrintReads"])
before_java17 = utils._normalize_subprocess_cmd(["java17", "-version"])

from wgsextract_cli.core import dependencies

dependencies.clear_tool_caches()
after_discvr = utils._normalize_subprocess_cmd(["discvrseq", "PrintReads"])
after_java17 = utils._normalize_subprocess_cmd(["java17", "-version"])

assert before_discvr == after_discvr == [{str(fake_java)!r}, "-jar", {str(fake_jar.resolve())!r}, "PrintReads"], (before_discvr, after_discvr)
assert before_java17 == after_java17 == [{str(fake_java)!r}, "-version"], (before_java17, after_java17)
assert cfg_key not in sys.modules, "tool resolution unexpectedly imported core.config"
assert policy_key not in sys.modules, "tool resolution unexpectedly imported policy"
"""
        )


def test_2606_p10_resource_budget_reexports_live_patch_chain_and_cold_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import (
        _resource_budget,
        errors,
        managed_binary_catalog,
        pixi_tools,
        resource_policy,
        runtime,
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
    assert resource_policy.WGSExtractError is errors.WGSExtractError
    assert resource_policy.ThreadTuningProfile is runtime.ThreadTuningProfile
    assert (
        resource_policy.default_thread_tuning_profile
        is runtime.default_thread_tuning_profile
    )
    assert managed_binary_catalog.WGSExtractError is errors.WGSExtractError

    # Live monkeypatch chain: resource_policy.stage_thread_plan -> get_resource_threads.
    plan_spy = MagicMock(
        wraps=resource_policy.stage_thread_plan,
        return_value=resource_policy.StageThreadPlan(9, 7, 5, 3, 2),
    )
    monkeypatch.setattr(
        resource_policy,
        "stage_thread_plan",
        lambda *a, **kw: (
            plan_spy(*a, **kw),
            resource_policy.StageThreadPlan(9, 7, 5, 3, 2),
        )[1],
    )
    assert resource_policy.get_resource_threads("4", stage="sort") == "7"
    assert utils.get_resource_threads("4", stage="calling") == "2"
    assert plan_spy.call_count == 2

    # Live monkeypatch chain: resource_policy.get_resource_threads -> get_resource_defaults.
    threads_spy = MagicMock(return_value="6")
    monkeypatch.setattr(resource_policy, "get_resource_threads", threads_spy)
    assert resource_policy.get_resource_defaults("4", "2G", stage="sort") == ("6", "2G")
    assert utils.get_resource_defaults("4", "2G", stage="compression") == ("6", "2G")
    assert threads_spy.call_count == 2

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
