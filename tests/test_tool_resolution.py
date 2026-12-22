"""Where tools come from: PATH (the Pixi environment) first, then the tool's
own Pixi environment, the same on Windows as on macOS and Linux."""

import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tests.fake_tools import FakePixi, python_tool
from tests.fakes.pixi import fake_pixi as fake_pixi

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from wgsextract_cli import api  # noqa: E402
from wgsextract_cli.core import (  # noqa: E402
    config,
    dependencies,
    execution_context,
    install_record,
    pixi_tools,
    runtime,
    windows_arm64,
)
from wgsextract_cli.core.paths import expand_path  # noqa: E402
from wgsextract_cli.core.tool_catalog import JAVA_JAR  # noqa: E402
from wgsextract_cli.core.utils import (  # noqa: E402
    _normalize_subprocess_cmd,
)


@pytest.fixture(autouse=True)
def _outside_a_pixi_environment(monkeypatch, tmp_path):
    """These tests simulate the Pixi environment probe; under `pixi run` or a
    Pixi `sys.prefix` the CLI would look in its own environment first instead."""
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "host-python"))


PIXI_EXE = r"C:\Users\test\.pixi\bin\pixi.exe"


@pytest.mark.parametrize("tool", ["java17", "granite"])
def test_1713_scoped_config_resolves_its_own_executable(tmp_path, tool):
    configs = []
    for name in ("outer", "inner"):
        executable = tmp_path / f"{name}-{tool}.exe"
        executable.touch()
        path = tmp_path / f"{name}.toml"
        path.write_text(
            f"{tool}_executable = {json.dumps(str(executable))}\n", encoding="utf-8"
        )
        configs.append((path, str(executable)))

    (outer, outer_tool), (inner, inner_tool) = configs
    with config.scoped_config(outer):
        assert dependencies.get_tool_path(tool) == outer_tool
        with config.scoped_config(inner):
            assert dependencies.get_tool_path(tool) == inner_tool
        assert dependencies.get_tool_path(tool) == outer_tool


@pytest.mark.parametrize(
    "jar_setting", ["discvrseq_jar", "jar_directory", "reference_library"]
)
def test_1713_scoped_config_resolves_its_own_discvrseq(
    tmp_path, monkeypatch, jar_setting
):
    monkeypatch.setenv("PATH", str(tmp_path))
    configs = []
    for name in ("outer", "inner"):
        library = tmp_path / name
        jars = library / "jartools"
        jars.mkdir(parents=True)
        jar = jars / "DISCVRseq.jar"
        jar.touch()
        java = library / "java.exe"
        java.touch()
        setting_value = {
            "discvrseq_jar": jar,
            "jar_directory": jars,
            "reference_library": library,
        }[jar_setting]
        path = library / "config.toml"
        path.write_text(
            f"{jar_setting} = {json.dumps(str(setting_value))}\n"
            f"java17_executable = {json.dumps(str(java))}\n",
            encoding="utf-8",
        )
        configs.append((path, str(java), str(jar)))

    (outer, outer_java, outer_jar), (inner, inner_java, inner_jar) = configs
    with config.scoped_config(outer):
        outer_command = dependencies.get_tool_path("discvrseq")
        assert (
            outer_command and outer_java in outer_command and outer_jar in outer_command
        )
        with config.scoped_config(inner):
            command = dependencies.get_tool_path("discvrseq")
            assert command and inner_java in command and inner_jar in command
        assert dependencies.get_tool_path("discvrseq") == outer_command


def test_1713_scoped_config_resolves_its_own_managed_tool(tmp_path, monkeypatch):
    from wgsextract_cli.core import managed_binaries, managed_binary_catalog

    monkeypatch.setattr(managed_binaries, "host_platform", lambda: "linux-64")
    monkeypatch.setattr(managed_binary_catalog, "host_platform", lambda: "linux-64")
    monkeypatch.setenv("PATH", str(tmp_path))
    for name in ("first", "second"):
        jars = tmp_path / name
        executable = jars / "dorado" / "release" / "bin" / "dorado"
        executable.parent.mkdir(parents=True)
        executable.touch()
        path = tmp_path / f"{name}.toml"
        path.write_text(f"jar_directory = {json.dumps(str(jars))}\n", encoding="utf-8")
        with config.scoped_config(path):
            assert dependencies.get_tool_path("dorado") == str(executable)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script tool")
def test_1713_java17_fallback_does_not_reuse_the_generic_java_path(
    tmp_path, monkeypatch
):
    java = {}
    for version in (11, 17):
        executable = tmp_path / str(version) / "java"
        executable.parent.mkdir()
        executable.write_text(
            f"#!/bin/sh\nprintf 'openjdk version \"{version}.0\"\\n'\n",
            encoding="utf-8",
        )
        executable.chmod(0o755)
        java[version] = executable

    pixi = tmp_path / "pixi"
    pixi.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    pixi.chmod(0o755)
    monkeypatch.setenv("PIXI_EXE", str(pixi))
    monkeypatch.setenv("PATH", str(java[11].parent))
    assert dependencies.get_tool_path("java") == str(java[11])
    monkeypatch.setenv("PATH", str(java[17].parent))
    assert dependencies.get_tool_path("java17") == str(java[17])


def test_1766_cancelled_java_probe_does_not_cache_java_as_missing(
    fake_pixi: FakePixi, tmp_path: Path
) -> None:
    started = tmp_path / "java-started"
    banner = "import sys\nprint('openjdk version \"17.0.10\"', file=sys.stderr)"
    java = python_tool(
        fake_pixi.host_bin,
        "java",
        f"from pathlib import Path\nimport time\nPath({str(started)!r}).touch()\n"
        f"time.sleep(30)\n{banner}\n",
    )
    cancel = api.CancelToken()

    def lookup() -> str | None:
        with execution_context.bound(cancel=cancel):
            return dependencies.get_tool_path("java17")

    with ThreadPoolExecutor(max_workers=1) as executor:
        query = executor.submit(lookup)
        try:
            deadline = time.monotonic() + 20
            while not started.exists() and not query.done():
                assert time.monotonic() < deadline, "Java probe did not start"
                time.sleep(0.05)
        finally:
            cancel.cancel()
        assert started.exists()
        with pytest.raises(api.Cancelled):
            query.result(timeout=10)

    python_tool(fake_pixi.host_bin, "java", banner)
    found = dependencies.get_tool_path("java17")
    assert found is not None and Path(found) == java


@pytest.mark.parametrize("windows", [True, False])
def test_gatk_direct_java_preserves_launcher_heap_and_worker_options(
    monkeypatch, tmp_path, windows
):
    monkeypatch.setattr(
        windows_arm64, "windows_native_machine", lambda: 0x8664 if windows else None
    )
    monkeypatch.setattr(runtime, "is_windows_host", lambda: windows)
    command = [
        tmp_path / "gatk env" / "java.exe",
        "-Dsamjdk.compression_level=2",
        "-cp", r"C:\gatk env\sidecar.jar;C:\gatk env\gatk.jar",
        "org.broadinstitute.hellbender.Main",
        "--java-options",
        "-Xmx4g -XX:ActiveProcessorCount=1 -XX:ParallelGCThreads=1",
        "HaplotypeCaller", "-I", r"C:\sample folder\sample.bam",
    ]  # fmt: skip
    actual = _normalize_subprocess_cmd(command)
    if windows:
        main_at = actual.index("org.broadinstitute.hellbender.Main")
        assert "--java-options" not in actual
        assert actual[main_at - 3 : main_at] == [
            "-Xmx4g",
            "-XX:ActiveProcessorCount=1",
            "-XX:ParallelGCThreads=1",
        ]
        assert actual[-1] == r"C:\sample folder\sample.bam"
        assert actual[actual.index("-cp") + 1] == command[command.index("-cp") + 1]
    else:
        assert actual == [str(argument) for argument in command]


def _which_only_pixi(tool: str) -> str | None:
    return PIXI_EXE if tool == "pixi" else None


class TestToolResolution(unittest.TestCase):
    def setUp(self):
        native_machine = patch(
            "wgsextract_cli.core.windows_arm64.windows_native_machine",
            return_value=0x8664,
        )
        native_machine.start()
        self.addCleanup(native_machine.stop)
        dependencies.clear_tool_caches()
        self.addCleanup(dependencies.clear_tool_caches)
        # These tests compare where a tool resolves; the manifest is incidental.
        manifest_patch = patch(
            "wgsextract_cli.core.pixi_tools._pixi_manifest_args", return_value=[]
        )
        manifest_patch.start()
        self.addCleanup(manifest_patch.stop)

    def test_windows_tool_in_pixi_library_bin_resolves_from_path(self):
        # Inside `pixi run` on Windows, the env's Library\bin is on PATH.
        samtools = r"C:\app\.pixi\envs\default\Library\bin\samtools.exe"
        with (
            patch("wgsextract_cli.core.runtime.is_windows_host", return_value=True),
            patch(
                "wgsextract_cli.core.dependencies.shutil.which",
                side_effect=lambda tool: samtools if tool == "samtools" else None,
            ),
            patch("wgsextract_cli.core.pixi_tools.run_captured") as probe,
        ):
            self.assertEqual(dependencies.get_tool_path("samtools"), samtools)
        probe.assert_not_called()

    def test_tool_off_path_resolves_through_its_pixi_environment(self):
        completed = MagicMock(returncode=0, stdout="direct-name:samtools\n")
        with (
            patch(
                "wgsextract_cli.core.dependencies.shutil.which",
                side_effect=lambda tool: (
                    "/usr/local/bin/pixi" if tool == "pixi" else None
                ),
            ),
            patch(
                "wgsextract_cli.core.pixi_tools.run_captured",
                return_value=completed,
            ),
        ):
            self.assertEqual(
                dependencies.get_tool_path("samtools"),
                "/usr/local/bin/pixi run --no-install --frozen -e default samtools",
            )

    def test_windows_alt_env_tool_resolves_through_pixi(self):
        completed = MagicMock(returncode=0, stdout="direct-name:gatk\n")
        with (
            patch("wgsextract_cli.core.runtime.is_windows_host", return_value=True),
            patch(
                "wgsextract_cli.core.dependencies.shutil.which",
                side_effect=_which_only_pixi,
            ),
            patch(
                "wgsextract_cli.core.pixi_tools.shutil.which",
                side_effect=_which_only_pixi,
            ),
            patch.dict(os.environ, {"PIXI_EXE": ""}),
            patch(
                "wgsextract_cli.core.pixi_tools.run_captured",
                return_value=completed,
            ),
        ):
            self.assertEqual(
                dependencies.get_tool_path("gatk"),
                rf"{PIXI_EXE} run --no-install --frozen -e gatk gatk",
            )

    def test_windows_launches_pixi_noarch_script(self):
        completed = MagicMock(
            returncode=0,
            stdout=r"script:C:\repo\.pixi\envs\default\opt\fastqc-0.13.0\fastqc" + "\n",
        )
        with (
            patch("wgsextract_cli.core.runtime.is_windows_host", return_value=True),
            patch(
                "wgsextract_cli.core.dependencies.shutil.which",
                side_effect=_which_only_pixi,
            ),
            patch(
                "wgsextract_cli.core.pixi_tools.run_captured",
                return_value=completed,
            ),
        ):
            self.assertEqual(
                dependencies.get_tool_path("fastqc"),
                rf"{PIXI_EXE} run --no-install --frozen -e default python C:\repo\.pixi\envs\default\opt\fastqc-0.13.0\fastqc",
            )

    def test_windows_launches_haplogrep3_jar(self):
        completed = MagicMock(
            returncode=0,
            stdout=r"jar:C:\repo\.pixi\envs\default\bin\haplogrep3.jar" + "\n",
        )
        with (
            patch("wgsextract_cli.core.runtime.is_windows_host", return_value=True),
            patch(
                "wgsextract_cli.core.dependencies.shutil.which",
                side_effect=_which_only_pixi,
            ),
            patch(
                "wgsextract_cli.core.pixi_tools.run_captured",
                return_value=completed,
            ),
        ):
            self.assertEqual(
                dependencies.get_tool_path("haplogrep3"),
                f"{PIXI_EXE} run --no-install --frozen -e default {' '.join(JAVA_JAR)} "
                r"C:\repo\.pixi\envs\default\bin\haplogrep3.jar",
            )

    def test_resolve_pixi_command_checks_windows_exe_fallback(self):
        own = expand_path("~/.pixi/bin/pixi.exe")

        def exists(path):
            return Path(path) == Path(own)

        with (
            patch.dict(os.environ, {"PIXI_EXE": ""}),
            patch("wgsextract_cli.core.pixi_tools.shutil.which", return_value=None),
            patch(
                "wgsextract_cli.core.pixi_tools.Path.exists",
                autospec=True,
                side_effect=exists,
            ),
        ):
            self.assertEqual(pixi_tools._resolve_pixi_command(), own)

    def test_get_tool_runtime_detects_pixi_env_path(self):
        with tempfile.TemporaryDirectory() as tempdir:
            prefix = Path(tempdir) / "envs" / "default"
            tool = prefix / "Library" / "bin" / "samtools.exe"
            tool.parent.mkdir(parents=True)
            tool.write_bytes(b"")

            with patch.dict(
                os.environ,
                {"CONDA_PREFIX": str(prefix), "PIXI_PROJECT_ROOT": str(Path(tempdir))},
                clear=True,
            ):
                self.assertEqual(dependencies.get_tool_runtime(str(tool)), "pixi")

    def test_get_tool_runtime_does_not_treat_plain_conda_env_as_pixi(self):
        with tempfile.TemporaryDirectory() as tempdir:
            prefix = Path(tempdir) / "envs" / "default"
            tool = prefix / "bin" / "python"
            tool.parent.mkdir(parents=True)
            tool.write_bytes(b"")

            with patch.dict(os.environ, {"CONDA_PREFIX": str(prefix)}, clear=True):
                self.assertEqual(dependencies.get_tool_runtime(str(tool)), "native")

    def test_get_tool_runtime_detects_pixi_run_command(self):
        self.assertEqual(
            dependencies.get_tool_runtime("/usr/local/bin/pixi run -e default java"),
            "pixi",
        )
        self.assertEqual(dependencies.get_tool_runtime(None), "missing")

    def test_normalize_subprocess_cmd_keeps_existing_executable_with_spaces(self):
        executable = r"C:\Program Files\Tool Suite\tool.exe"
        with patch("wgsextract_cli.core.utils.Path.exists", return_value=True):
            normalized = _normalize_subprocess_cmd([executable, "--version"])

        self.assertEqual(normalized, [executable, "--version"])


class TestLegacyRuntimeSettings(unittest.TestCase):
    """Older Windows installers and the app wrote these; they must not break."""

    LEGACY = (
        'tool_runtime = "windows"\n'
        'pacman_ucrt64_bin = "C:/msys64/ucrt64/bin"\n'
        'runtime_directory = "C:/wgse/runtime"\n'
        'runtime = "wsl"\n'
        'pacman_bin = "C:/msys64/ucrt64/bin"\n'
        'yleaf_path = "C:/tools/Yleaf.py"\n'
        'yleaf_executable = "C:/tools/Yleaf.exe"\n'
    )

    def test_legacy_runtime_settings_are_ignored_on_load(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "config.toml"
            path.write_text(self.LEGACY + 'cpu_threads = "4"\n', encoding="utf-8")
            config.set_config_path(path)
            try:
                with self.assertNoLogs(level="WARNING"):
                    loaded = config.load_config()
            finally:
                config.set_config_path(None)
        self.assertEqual(loaded, {"cpu_threads": "4"})

    def test_saving_config_drops_legacy_runtime_settings(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "config.toml"
            path.write_text(self.LEGACY, encoding="utf-8")
            config.set_config_path(path)
            try:
                config.save_config({"cpu_threads": "4"})
                text = path.read_text(encoding="utf-8")
            finally:
                config.set_config_path(None)
                config.reload_settings()
        self.assertEqual(text.strip(), 'cpu_threads = "4"')


class TestSourceCheckout(unittest.TestCase):
    def _checkout_root_for(self, module_file: Path) -> Path | None:
        runtime.source_checkout_root.cache_clear()
        try:
            # source_checkout_root lives in install_record; runtime re-exports it.
            with patch.object(install_record, "__file__", str(module_file)):
                return runtime.source_checkout_root()
        finally:
            runtime.source_checkout_root.cache_clear()

    def test_source_checkout_root_finds_this_project(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir).resolve()
            module = root / "src" / "wgsextract_cli" / "core" / "runtime.py"
            module.parent.mkdir(parents=True)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "wgsextract-cli"\n', encoding="utf-8"
            )
            self.assertEqual(self._checkout_root_for(module), root)

    def test_source_checkout_root_ignores_enclosing_foreign_project(self):
        with tempfile.TemporaryDirectory() as tempdir:
            other_repo = Path(tempdir).resolve()
            (other_repo / ".git").mkdir()
            (other_repo / "pyproject.toml").write_text(
                '[project]\nname = "other"\n', encoding="utf-8"
            )
            module = (
                other_repo
                / ".venv/lib/python3.12/site-packages/wgsextract_cli/core/runtime.py"
            )
            module.parent.mkdir(parents=True)
            self.assertIsNone(self._checkout_root_for(module))


class TestThreadPolicy(unittest.TestCase):
    def test_default_thread_policy_uses_apple_silicon_performance_cores(self):
        completed = MagicMock(
            returncode=0,
            stdout=(
                'hw.perflevel0.name: "Efficiency"\n'
                "hw.perflevel0.physicalcpu: 4\n"
                'hw.perflevel1.name: "Performance"\n'
                "hw.perflevel1.physicalcpu: 8\n"
                'hw.perflevel2.name: "Super"\n'
                "hw.perflevel2.physicalcpu: 2\n"
            ),
            stderr="",
        )
        with (
            patch.object(runtime.platform, "system", return_value="Darwin"),
            patch.object(runtime.platform, "machine", return_value="arm64"),
            patch.object(runtime.subprocess, "run", return_value=completed),
        ):
            profile = runtime.default_thread_tuning_profile()

        self.assertEqual(profile.threads, 10)
        self.assertEqual(profile.reason, "Apple Silicon performance-core count")

    def test_macos_performance_core_count_falls_back_to_perflevel0_count(self):
        missing_names = MagicMock(returncode=0, stdout="", stderr="")
        perflevel0_count = MagicMock(returncode=0, stdout="8\n", stderr="")
        with (
            patch.object(runtime.platform, "system", return_value="Darwin"),
            patch.object(runtime.platform, "machine", return_value="arm64"),
            patch.object(
                runtime.subprocess,
                "run",
                side_effect=[missing_names, perflevel0_count],
            ),
        ):
            core_count = runtime.macos_performance_core_count()

        self.assertEqual(core_count, 8)

    def test_default_thread_policy_uses_all_cores_elsewhere(self):
        with (
            patch.object(runtime.platform, "system", return_value="Linux"),
            patch.object(runtime.os, "cpu_count", return_value=16),
        ):
            profile = runtime.default_thread_tuning_profile()

        self.assertEqual(profile.threads, 16)
        self.assertEqual(profile.reason, "all available cores")


@pytest.mark.parametrize(
    ("levels", "big", "total"),
    [
        ([("Performance", 4), ("Efficiency", 4)], 4, 8),  # M1
        ([("Performance", 8), ("Efficiency", 2)], 8, 10),  # M1 Pro
        ([("Performance", 6), ("Efficiency", 6)], 6, 12),  # M3 Pro
        ([("Super", 4), ("Efficiency", 6)], 4, 10),  # M5
        ([("Super", 5), ("Performance", 10)], 15, 15),  # M5 Pro
        ([("Super", 5), ("Performance", 10), ("Efficiency", 0)], 15, 15),
        ([("", 5), ("", 10), ("", 0)], 15, 15),
        ([("Super", 12), ("Performance", 24)], 36, 36),  # M5 Ultra
        ([("Super", 2), ("Performance", 4), ("Efficiency", 6)], 6, 12),  # M6
        ([("Super", 2), ("Performance", 3), ("Efficiency", 5)], 5, 10),
        ([("Prime", 2), ("Performance", 4), ("Efficiency", 6)], 6, 12),
        ([("", 2), ("", 4), ("", 6)], 6, 12),
        ([("Performance", 8)], 8, 8),
    ],
)
def test_968_core_levels_keep_super_and_performance_workers(levels, big, total):
    from wgsextract_cli.core.resource_policy import stage_thread_plan

    output = "\n".join(
        f"hw.perflevel{index}.name: {name}\nhw.perflevel{index}.physicalcpu: {count}"
        for index, (name, count) in enumerate(levels)
    )
    with (
        patch.object(runtime.platform, "system", return_value="Darwin"),
        patch.object(runtime.platform, "machine", return_value="arm64"),
        patch.object(
            runtime.subprocess,
            "run",
            return_value=MagicMock(returncode=0, stdout=output),
        ),
    ):
        plan = stage_thread_plan()
        assert plan.alignment == total
        assert (plan.sort, plan.markdup) == (big, big)
        assert (plan.compression, plan.calling) == (total, total)
        assert stage_thread_plan(metal=True).alignment == big
        for explicit in (3, "3"):
            override = stage_thread_plan(explicit, metal=True)
            assert (
                override.alignment,
                override.sort,
                override.markdup,
                override.compression,
                override.calling,
            ) == (3,) * 5


def test_2642_split_pipeline_threads_respects_budget_and_caps():
    from wgsextract_cli.core.resource_policy import (
        bcftools_thread_args,
        samtools_thread_args,
        split_pipeline_threads,
    )

    assert split_pipeline_threads(1, (1, 3)) == (1, 1)
    assert split_pipeline_threads(2, (1, 3)) == (1, 1)
    assert split_pipeline_threads(4, (1, 3)) == (1, 3)
    assert split_pipeline_threads(8, (1, 3)) == (2, 6)
    assert split_pipeline_threads(16, (2, 1, 3), caps=(None, 2, None)) == (6, 2, 8)
    assert split_pipeline_threads(12, (1, 2, 3), caps=(2, None, None)) == (2, 4, 6)
    assert split_pipeline_threads(8, (2, 1, 1), caps=(None, 1, 1)) == (6, 1, 1)
    assert split_pipeline_threads(16, (1, 1), caps=(2, 2)) == (2, 2)
    # Upper-capped stages redistribute surplus before lower-bound stages drop.
    assert split_pipeline_threads(8, (100, 1), caps=(2, None)) == (2, 6)
    assert split_pipeline_threads(10, (100, 100, 1), caps=(2, 3, None)) == (2, 3, 5)
    # Both bcftools --threads and samtools -@ request additional worker threads.
    assert bcftools_thread_args(1) == []
    assert bcftools_thread_args(2) == ["--threads", "1"]
    assert bcftools_thread_args("4") == ["--threads", "3"]
    assert samtools_thread_args(1) == []
    assert samtools_thread_args(2) == ["-@", "1"]
    assert samtools_thread_args("4") == ["-@", "3"]


if __name__ == "__main__":
    unittest.main()
