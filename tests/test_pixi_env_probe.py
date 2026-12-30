"""Finding a tool in a Pixi environment: in this process when the CLI already
runs in that environment (`pixi run` takes seconds on Windows), else inside it
through pixi. Pixi is the fake from tests/fakes/pixi.py."""

import json
import os
import shlex
import subprocess
import sys
import threading
import zipfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes import pixi as fakes_pixi
from tests.fakes.pixi import FakePixi, ObservedCancelToken, gate_pixi_query
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.fakes.pixi_cli import run_pixi
from wgsextract_cli import api
from wgsextract_cli.core import (
    dependency_checks,
    execution_context,
    native_host,
    pixi_lock,
    pixi_tools,
    runtime,
    windows_arm64,
)
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import WGSExtractError

# The probe sent to another environment is a multi-line `python -c` argument,
# which a batch-file pixi stand-in can't pass on.
posix_pixi = pytest.mark.skipif(
    sys.platform == "win32", reason="a batch file can't take a multi-line argument"
)


@pytest.fixture(autouse=True)
def _x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows ARM64 hosts skip probing other environments, and Linux ARM64
    # ones refuse GATK.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    monkeypatch.setattr(native_host.platform, "machine", lambda: "x86_64")


def _run(command: str, *args: str) -> str:
    """Run a resolved command, split as the CLI splits it, returning its output."""
    argv = [*_tool_command_parts(command), *args]
    return subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout


def _broken_pixi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A PIXI_EXE that can't be started."""
    pixi = tmp_path / "broken" / "pixi"
    pixi.parent.mkdir()
    pixi.write_text("not a program", encoding="utf-8")
    monkeypatch.setenv("PIXI_EXE", str(pixi))


def _in_environment(monkeypatch, name: str, prefix: Path, *, windows: bool) -> None:
    """Run the CLI inside the Pixi environment `name` at prefix."""
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", name)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(runtime, "is_windows_host", lambda: windows)


@pytest.fixture
def real_fake_pixi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePixi:
    """Real subprocess FakePixi for end-to-end probe-script coverage."""
    root = runtime.source_checkout_root()
    pixi = FakePixi(tmp_path / "pixi", root / "pixi.toml" if root else None)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setenv("PATH", str(pixi.host_bin))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "host-python"))
    return pixi


def _install_fast_pixi_queries(
    monkeypatch: pytest.MonkeyPatch,
    *pixis: FakePixi,
    target_module: Any = pixi_tools,
) -> None:
    """Route FakePixi ``info``/``list`` queries in-process without wrapping twice."""
    existing_states: dict[str, Path] | None = getattr(
        target_module.run_captured, "_fast_fake_pixi_states", None
    )
    if existing_states is not None:
        for pixi in pixis:
            existing_states[os.path.normcase(os.path.abspath(pixi.exe))] = pixi._state
        return

    states = {os.path.normcase(os.path.abspath(p.exe)): p._state for p in pixis}
    capture = target_module.run_captured

    def query(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if len(command) >= 2 and command[1] in {"info", "list"}:
            cwd = Path(kwargs["cwd"]) if kwargs.get("cwd") else Path.cwd()
            exe_key = os.path.normcase(os.path.abspath(cwd / command[0]))
            state_file = states.get(exe_key)
            if state_file is not None:
                checkpoint = kwargs.get("checkpoint")
                if checkpoint is not None:
                    checkpoint()
                result = run_pixi(state_file, command[1:], cwd)
                if checkpoint is not None:
                    checkpoint()
                return subprocess.CompletedProcess(
                    command, result.returncode, result.stdout, result.stderr
                )
        return capture(command, **kwargs)

    query._fast_fake_pixi_states = states  # type: ignore[attr-defined]
    monkeypatch.setattr(target_module, "run_captured", query)


# Through pixi, in another environment.


def test_1766_cancelled_pixi_metadata_query_propagates_cancellation(fake_pixi):
    prefix = fake_pixi.env("default")
    cancel = api.CancelToken()
    cancel.cancel()

    with execution_context.bound(cancel=cancel), pytest.raises(api.Cancelled):
        pixi_tools.pixi_env_prefix("default")

    assert pixi_tools.pixi_env_prefix("default") == prefix


@posix_pixi
def test_a_tool_on_its_environments_path_runs_through_pixi(real_fake_pixi):
    prefix = real_fake_pixi.env("default")
    python_tool(prefix / "bin", "samtools", 'print("samtools 1.21")')

    command = pixi_tools.pixi_env_tool("samtools")

    assert command is not None
    assert _run(command, "--version") == "samtools 1.21\n"


@posix_pixi
def test_haplogrep3_runs_its_jar_with_the_environments_java(fake_pixi):
    prefix = fake_pixi.env("default")
    python_tool(prefix / "bin", "java", "import sys; print(sys.argv[1:])")
    jar = prefix / "bin" / "haplogrep3.jar"
    jar.write_bytes(b"PK")

    command = pixi_tools.pixi_env_tool("haplogrep3")

    assert command is not None
    args = eval(_run(command, "classify"))
    # contract: haplogrep3 ships as a jar, run by its environment's Java.
    assert args[args.index("-jar") + 1 :] == [str(jar.resolve()), "classify"]


@posix_pixi
def test_a_script_off_the_path_runs_with_the_environments_python(fake_pixi):
    """GATK's launcher is a Python script; run it with the environment's
    Python when it isn't an executable on PATH."""
    prefix = fake_pixi.env("gatk")
    (prefix / "bin" / "gatk").write_text(
        "import sys; print(sys.prefix)", encoding="utf-8"
    )

    command = pixi_tools.pixi_env_tool("gatk")

    assert command is not None
    assert _run(command) == f"{prefix}\n"


@posix_pixi
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize(
    ("tool", "env", "package"),
    [
        ("gatk", "gatk", "gatk4"),
        ("vep", "vep", "ensembl-vep"),
        ("freebayes", "freebayes", "freebayes"),
        ("pbmm2", "pacbio", None),  # not in this platform's lockfile
        ("cyrius", "cyrius", "cyrius"),  # licensed: installed only on request
        ("cyrius_python", "cyrius", "cyrius"),
        ("smn_caller.py", "smn", "smncopynumbercaller"),
        ("pharmcat_python", "pharmcat", "pandas"),
    ],
)
def test_an_uninstalled_environment_is_unavailable_and_stays_uninstalled(
    fake_pixi, monkeypatch, windows, tool, env, package
):
    """A probe never installs an environment. `pixi run --no-install` runs a
    missing environment's command with the host's programs: this host has the
    tool and Python, and they must not pass for the environment's."""
    monkeypatch.setattr(runtime, "is_windows_host", lambda: windows)
    fake_pixi.env(env, locked=(package,) if package else (), installed=False)
    if not tool.endswith("_python"):  # the host's Python is this one
        python_tool(fake_pixi.host_bin, tool, 'print("host copy")')

    assert pixi_tools.pixi_env_tool(tool) is None
    assert not fake_pixi.installed(env)


@posix_pixi
def test_an_installed_environment_without_the_tool_is_unavailable(fake_pixi):
    fake_pixi.env("gatk", locked=("gatk4",))
    assert pixi_tools.pixi_env_tool("gatk") is None


@posix_pixi
@pytest.mark.parametrize(
    ("tool", "env", "package"),
    [("cyrius_python", "cyrius", "cyrius"), ("pharmcat_python", "pharmcat", "pandas")],
)
@pytest.mark.parametrize("current", ["default", "dev"])
def test_interpreter_alias_runs_its_dedicated_environments_python(
    fake_pixi, monkeypatch, tool, env, package, current
):
    """cyrius_python needs the cyrius environment's packages, even from `dev`
    (which has every tool of `default`, and a Python of its own)."""
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", current)
    prefix = fake_pixi.env(env, locked=(package,))

    command = pixi_tools.pixi_env_tool(tool)

    assert command is not None
    assert _run(command, "-c", "import sys; print(sys.prefix)") == f"{prefix}\n"


@pytest.mark.parametrize("tool", ["cyrius_python", "pharmcat_python"])
def test_interpreter_alias_in_its_own_environment_is_this_python(
    tmp_path, monkeypatch, tool
):
    _broken_pixi(tmp_path, monkeypatch)
    python_tool(tmp_path / "bin", "python", "")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    env = tool.removesuffix("_python")
    _in_environment(monkeypatch, env, tmp_path, windows=sys.platform == "win32")

    command = pixi_tools.pixi_env_tool(tool)

    assert command is not None
    assert _run(command, "-c", "import sys; print(sys.executable)") == (
        f"{sys.executable}\n"
    )


@pytest.mark.parametrize("stdout", ["", "no separator", "script:"])
def test_probe_output_without_a_location_is_no_tool(fake_pixi, stdout):
    fake_pixi.env("default")
    fake_pixi.set(run_stdout=stdout)
    assert pixi_tools.pixi_env_tool("samtools") is None


def test_a_pixi_that_cannot_start_finds_nothing(tmp_path, monkeypatch):
    """Nor offers to install with it, or raises."""
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "host-python"))
    _broken_pixi(tmp_path, monkeypatch)
    assert pixi_tools.pixi_env_tool("samtools") is None
    assert pixi_tools.pixi_env_tool("not-a-pixi-tool") is None
    assert pixi_tools.pixi_env_prefix("gatk") is None
    assert pixi_tools.pixi_install_command("gatk") is None


# In the CLI's own environment: no pixi at all.


@pytest.mark.parametrize("windows", [True, False])
def test_in_its_own_environment_the_cli_runs_tools_without_pixi(
    tmp_path, monkeypatch, windows
):
    """FastQC is a noarch script in opt/<package>/; Windows gets no usable
    link to it in bin/, so it runs the script with Python."""
    script = tmp_path / "env" / "opt" / "fastqc-0.13.0" / "fastqc"
    script.parent.mkdir(parents=True)
    script.write_text('print("FastQC v0.13.0")', encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    _broken_pixi(tmp_path, monkeypatch)
    _in_environment(monkeypatch, "default", tmp_path / "env", windows=windows)

    command = pixi_tools.pixi_env_tool("fastqc")

    if windows:
        assert command is not None
        assert _run(command) == "FastQC v0.13.0\n"
    else:
        assert command is None  # Unix links the script into bin/; nothing here


# Finding pixi, and the repair command it offers.


@posix_pixi
def test_the_pixi_running_the_cli_is_preferred(fake_pixi, tmp_path):
    """Over a system pixi on PATH, which may be another version with other
    global config: here it doesn't know this workspace."""
    system = FakePixi(tmp_path / "system", Path("/elsewhere/pixi.toml"))
    (fake_pixi.host_bin / "pixi").symlink_to(system.exe)
    prefix = fake_pixi.env("default")
    python_tool(prefix / "bin", "samtools", 'print("samtools 1.21")')

    assert pixi_tools.pixi_env_tool("samtools") is not None


@posix_pixi
@pytest.mark.parametrize("installed", [True, False])
def test_embedded_pixi_is_used_only_in_an_install_layout(
    tmp_path, monkeypatch, installed
):
    """install.sh puts pixi in <install>/.pixi beside app/; next to a plain
    checkout (~/wgsextract-cli) that path is the user's own ~/.pixi."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "pixi.toml").write_text("", encoding="utf-8")
    if installed:
        (tmp_path / "install-manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)
    embedded = FakePixi(tmp_path / "e", app / "pixi.toml", tmp_path / ".pixi" / "bin")
    on_path = FakePixi(tmp_path / "p", app / "pixi.toml")
    _install_fast_pixi_queries(monkeypatch, embedded, on_path)
    for pixi in (embedded, on_path):
        pixi.env("gatk", locked=("gatk4",), installed=False)
    monkeypatch.setenv("PATH", str(on_path.exe.parent))

    command = pixi_tools.pixi_install_command("gatk")

    assert command is not None
    expected = embedded if installed else on_path
    assert shlex.split(command)[0] == str(expected.exe)


@posix_pixi
def test_without_another_pixi_the_users_own_is_used(tmp_path, monkeypatch):
    if any(Path(p).exists() for p in ("/opt/homebrew/bin/pixi", "/usr/local/bin/pixi")):
        pytest.skip("a system pixi is installed")
    monkeypatch.delenv("PIXI_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: None)
    assert pixi_tools.pixi_env_prefix("gatk") is None

    own = FakePixi(tmp_path / "own", None, Path.home() / ".pixi" / "bin")
    _install_fast_pixi_queries(monkeypatch, own)
    own.env("gatk", locked=("gatk4",), installed=False)
    command = pixi_tools.pixi_install_command("gatk")
    assert command is not None and shlex.split(command)[0] == str(own.exe)


@posix_pixi
def test_pixi_installed_in_its_own_home_folder_is_found(tmp_path, monkeypatch):
    """Pixi installed with PIXI_HOME (another drive or folder, not ~/.pixi)
    and not on PATH: the repair command used to fall back to a bare `pixi`."""
    if any(Path(p).exists() for p in ("/opt/homebrew/bin/pixi", "/usr/local/bin/pixi")):
        pytest.skip("a system pixi is installed")
    home = tmp_path / "WGSE Tools" / "pixi"
    monkeypatch.setenv("PIXI_HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: None)

    own = FakePixi(tmp_path / "own", None, home / "bin")
    _install_fast_pixi_queries(monkeypatch, own)
    own.env("gatk", locked=("gatk4",), installed=False)
    command = pixi_tools.pixi_install_command("gatk")
    assert command is not None and shlex.split(command)[0] == str(own.exe)


@posix_pixi
def test_pixi_in_its_default_home_is_found_when_pixi_home_names_another(
    tmp_path, monkeypatch
):
    """PIXI_HOME naming a folder without Pixi doesn't hide the one in ~/.pixi."""
    if any(Path(p).exists() for p in ("/opt/homebrew/bin/pixi", "/usr/local/bin/pixi")):
        pytest.skip("a system pixi is installed")
    monkeypatch.setenv("PIXI_HOME", str(tmp_path / "WGSE Tools" / "pixi"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: None)

    own = FakePixi(tmp_path / "own", None, Path.home() / ".pixi" / "bin")
    _install_fast_pixi_queries(monkeypatch, own)
    own.env("gatk", locked=("gatk4",), installed=False)
    command = pixi_tools.pixi_install_command("gatk")
    assert command is not None and shlex.split(command)[0] == str(own.exe)


def test_the_repair_command_installs_from_any_directory(tmp_path, monkeypatch):
    """It names the app's manifest when the app runs from a checkout."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "pixi.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)
    pixi = FakePixi(tmp_path / "pixi", app / "pixi.toml")
    _install_fast_pixi_queries(monkeypatch, pixi)
    pixi.env("gatk", locked=("gatk4",), installed=False)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))

    command = pixi_tools.pixi_install_command("gatk")
    assert command is not None
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    subprocess.run(_tool_command_parts(command), cwd=elsewhere, check=True)

    assert pixi.installed("gatk")


def test_the_repair_command_is_offered_from_a_large_working_directory(
    tmp_path, monkeypatch
):
    """Issue #549: `tools check` took ~9 s per missing tool on an M1 when run
    from the checkout, as `pixi list` walked its .pixi to size the app."""
    app = tmp_path / "app"
    (app / ".pixi").mkdir(parents=True)
    (app / "pixi.toml").write_text("", encoding="utf-8")
    for i in range(20):
        (app / ".pixi" / f"file{i}").write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)
    pixi = FakePixi(tmp_path / "pixi", app / "pixi.toml")
    _install_fast_pixi_queries(monkeypatch, pixi)
    pixi.env("gatk", locked=("gatk4",), installed=False)
    pixi.set(list_walk_limit=10)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.chdir(app)

    assert pixi_tools.pixi_install_command("gatk") is not None


def test_the_repair_command_is_offered_with_a_relative_pixi_path(tmp_path, monkeypatch):
    """Issue #549 review: the lockfile query runs from an empty directory, so
    a relative PIXI_EXE must not be resolved from there."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "pixi.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)
    pixi = FakePixi(tmp_path / "pixi", app / "pixi.toml")
    _install_fast_pixi_queries(monkeypatch, pixi)
    pixi.env("gatk", locked=("gatk4",), installed=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PIXI_EXE", os.path.relpath(pixi.exe, tmp_path))

    assert pixi_tools.pixi_install_command("gatk") is not None


def test_without_a_checkout_the_repair_command_installs_into_this_workspace(
    tmp_path, monkeypatch
):
    """An installed wheel has no manifest of its own, so pixi finds the
    workspace from the current directory, as it does for the CLI itself."""
    workspace = tmp_path / "workspace"
    (workspace / "sub").mkdir(parents=True)
    (workspace / "pixi.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: tmp_path / "app")
    pixi = FakePixi(tmp_path / "pixi", workspace / "pixi.toml")
    _install_fast_pixi_queries(monkeypatch, pixi)
    pixi.env("gatk", locked=("gatk4",), installed=False)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.chdir(workspace)

    command = pixi_tools.pixi_install_command("gatk")
    assert command is not None
    subprocess.run(_tool_command_parts(command), cwd=workspace / "sub", check=True)

    assert pixi.installed("gatk")


@pytest.mark.parametrize(
    ("returncode", "stdout"), [(1, '[{"name": "gatk4"}]'), (0, "not json")]
)
def test_without_a_readable_lockfile_no_install_command_is_offered(
    fake_pixi, returncode, stdout
):
    fake_pixi.env("gatk", locked=("gatk4",), installed=False)
    fake_pixi.set(list_stdout=stdout, list_returncode=returncode)
    assert pixi_tools.pixi_install_command("gatk") is None


@pytest.mark.parametrize(
    "stdout",
    ["", "not json", '{"version": "0.40"}', '{"environments_info": [{"name": "vep"}]}'],
)
def test_pixi_env_prefix_without_a_usable_answer(fake_pixi, stdout):
    fake_pixi.env("gatk")
    assert pixi_tools.pixi_env_prefix("gatk") == fake_pixi.root / "envs" / "gatk"

    fake_pixi.set(info_stdout=stdout)
    pixi_tools.clear_pixi_caches()
    assert pixi_tools.pixi_env_prefix("gatk") is None


def test_1723_pixi_prefixes_are_reused_until_workspace_changes(tmp_path, monkeypatch):
    app = tmp_path / "workspace"
    app.mkdir()
    manifest = app / "pixi.toml"
    manifest.write_text("", encoding="utf-8")
    pixi = FakePixi(tmp_path / "pixi", manifest)
    _install_fast_pixi_queries(monkeypatch, pixi)
    gatk = pixi.env("gatk")
    java = pixi.env("java17")
    pixi_home = tmp_path / "pixi-home"
    pixi_home.mkdir()
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setenv("PIXI_HOME", str(pixi_home))
    monkeypatch.delenv("PIXI_CONFIG_FILE", raising=False)
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)

    assert pixi_tools.pixi_env_prefix("gatk") == gatk
    pixi.set(info_stdout='{"environments_info": []}')
    assert pixi_tools.pixi_env_prefix("java17") == java

    manifest.write_text("# workspace changed", encoding="utf-8")
    assert pixi_tools.pixi_env_prefix("gatk") is None

    pixi.set(info_stdout="Pixi is unavailable")
    (pixi_home / "config.toml").write_text(
        "detached-environments = true\n", encoding="utf-8"
    )
    assert pixi_tools.pixi_env_prefix("gatk") is None

    pixi.set(info_stdout=None)
    assert pixi_tools.pixi_env_prefix("gatk") == gatk


def test_1723_lock_changes_and_unknown_formats_fall_back(tmp_path, monkeypatch):
    app = tmp_path / "workspace"
    app.mkdir()
    manifest = app / "pixi.toml"
    manifest.write_text("", encoding="utf-8")
    pixi = FakePixi(tmp_path / "pixi", manifest)
    _install_fast_pixi_queries(monkeypatch, pixi)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)
    pixi.env("gatk", locked=("gatk4",), installed=False)
    pixi.env("granite", installed=False)
    pixi.set(
        list_returncode=1,
        list_stdout="unavailable",
        info_stdout=json.dumps(
            {
                "platform": "linux-64",
                "environments_info": [
                    {
                        "name": env,
                        "platforms": [{"name": "linux-64", "subdir": "linux-64"}],
                    }
                    for env in ["gatk", "granite"]
                ],
            }
        ),
    )
    lock = app / "pixi.lock"
    document = """\
version: 7
environments:
  gatk:
    packages:
      linux-64:
      - conda: https://example.invalid/noarch/gatk4-4.6.2.0-0.conda
      win-64: []
  granite:
    packages:
      linux-64:
      - pypi: https://example.invalid/granite_suite-1.0-py3-none-any.whl
packages:
- pypi: https://example.invalid/granite_suite-1.0-py3-none-any.whl
  name: granite-suite
"""
    lock.write_text(document, encoding="utf-8")
    assert pixi_tools.locked_for_platform("gatk") is True
    assert pixi_tools.locked_for_platform("granite") is True

    lock.write_text(document.replace("gatk4", "other"), encoding="utf-8")
    assert pixi_tools.locked_for_platform("gatk") is False
    lock.write_text(
        document.replace(
            "linux-64:\n      - conda: https://example.invalid/noarch/gatk4-4.6.2.0-0.conda",
            "linux-64: []",
        ),
        encoding="utf-8",
    )
    assert pixi_tools.locked_for_platform("gatk") is None

    pixi.set(list_returncode=0, list_stdout=None)
    lock.write_text(document.replace("version: 7", "version: 8"), encoding="utf-8")
    assert pixi_tools.locked_for_platform("gatk") is True
    assert pixi_tools.locked_for_platform("granite") is False


@pytest.mark.parametrize("collision", ["membership", "unknown-format"])
def test_3239_same_stamp_lock_changes_and_unknown_formats_fall_back(
    tmp_path, monkeypatch, collision
):
    """Model stamp aliasing on every host; native Windows evidence uses real utime."""
    original_stamp = pixi_tools.file_stamp
    reused_stamp = None

    def lock_stamp(path):
        nonlocal reused_stamp
        stamp = original_stamp(path)
        if path == tmp_path / "workspace" / "pixi.lock" and stamp is not None:
            document = path.read_text(encoding="utf-8")
            if collision == "membership":
                if reused_stamp is None:
                    reused_stamp = stamp
                return reused_stamp
            if "other" in document:
                reused_stamp = stamp
            if "version: 8" in document:
                assert reused_stamp is not None
                return reused_stamp
        return stamp

    monkeypatch.setattr(pixi_tools, "file_stamp", lock_stamp)
    test_1723_lock_changes_and_unknown_formats_fall_back(tmp_path, monkeypatch)


def test_1723_platform_change_and_recovered_pixi_query_are_visible(
    fake_pixi, monkeypatch
):
    fake_pixi.env("deepvariant", installed=False)
    monkeypatch.setenv("CONDA_OVERRIDE_CUDA", "0")
    assert pixi_tools.locked_for_platform("wgse-deepvariant") is False

    fake_pixi.set(list_returncode=1, list_stdout="unavailable")
    monkeypatch.setenv("CONDA_OVERRIDE_CUDA", "12.9")
    assert pixi_tools.locked_for_platform("wgse-deepvariant") is None

    fake_pixi.set(list_returncode=0, list_stdout='[{"name": "wgse-deepvariant"}]')
    assert pixi_tools.locked_for_platform("wgse-deepvariant") is True


def test_1723_parallel_lock_fallback_runs_once_per_environment(tmp_path, monkeypatch):
    starts: list[str] = []
    starts_lock = threading.Lock()
    first_in_list = threading.Event()
    second_waiting = threading.Event()
    pixi = tmp_path / "bin" / "pixi"
    pixi.parent.mkdir(parents=True)
    pixi.write_text("", encoding="utf-8")
    pixi_key = os.path.normcase(os.path.abspath(pixi))
    real_run_captured = pixi_tools.run_captured
    real_wait = pixi_lock.wait

    def observed_wait(fs: Any, *args: Any, **kwargs: Any) -> Any:
        # Second caller has entered coalesced_package_query's in-flight wait.
        second_waiting.set()
        return real_wait(fs, *args, **kwargs)

    def stub_query(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if (
            len(command) >= 2
            and os.path.normcase(os.path.abspath(command[0])) == pixi_key
        ):
            if command[1] == "info":
                return subprocess.CompletedProcess(
                    command, 0, '{"environments_info": []}\n', ""
                )
            if command[1] == "list":
                with starts_lock:
                    starts.append("started")
                first_in_list.set()
                assert second_waiting.wait(timeout=15), (
                    "second caller did not enter coalescing wait"
                )
                return subprocess.CompletedProcess(
                    command, 0, '[{"name": "t1k"}]\n', ""
                )
        return real_run_captured(command, **kwargs)

    monkeypatch.setattr(pixi_lock, "wait", observed_wait)
    monkeypatch.setattr(pixi_tools, "run_captured", stub_query)
    monkeypatch.setenv("PIXI_EXE", str(pixi))

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(pixi_tools.locked_for_platform, "fastq-extractor")
        try:
            assert first_in_list.wait(timeout=15), "first query did not start"
            second = executor.submit(pixi_tools.locked_for_platform, "genotyper")
            assert [first.result(timeout=15), second.result(timeout=15)] == [
                True,
                True,
            ]
        finally:
            second_waiting.set()
    assert second_waiting.is_set()
    assert starts == ["started"]


@pytest.mark.parametrize("blocked_command", ["info", "list"])
@pytest.mark.parametrize(
    "output_ready", [False, True], ids=["query-pending", "output-ready"]
)
def test_1938_cancelling_pixi_queries_is_local_to_each_caller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_command: str,
    output_ready: bool,
) -> None:
    app = tmp_path / "app"
    app.mkdir()
    manifest = app / "pixi.toml"
    manifest.touch()
    (app / "pixi.lock").touch()
    pixi = FakePixi(tmp_path / "pixi", manifest)
    prefix = pixi.env("t1k", locked=("t1k",))
    _install_fast_pixi_queries(monkeypatch, pixi, target_module=fakes_pixi)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: app)

    owner = api.CancelToken()
    waiter, active = ObservedCancelToken(), ObservedCancelToken()
    owner_at_boundary, release_owner = gate_pixi_query(
        monkeypatch, owner, blocked_command, output_ready=output_ready
    )

    def probe(cancel: api.CancelToken) -> bool | Path | None:
        with execution_context.bound(cancel=cancel):
            if blocked_command == "info":
                return pixi_tools.pixi_env_prefix("t1k")
            return pixi_tools.locked_for_platform("fastq-extractor")

    with ThreadPoolExecutor(max_workers=3) as executor:
        first = executor.submit(probe, owner)
        try:
            assert owner_at_boundary.wait(timeout=20), "Pixi query did not start"
            if output_ready:
                # Only the completed query can provide a usable answer now.
                pixi.set(**{f"{blocked_command}_stdout": "unavailable"})
            waiting = executor.submit(probe, waiter)
            remaining = executor.submit(probe, active)
            assert waiter.checking.wait(timeout=10)
            assert active.checking.wait(timeout=10)
            waiter.cancel()
            with pytest.raises(api.Cancelled):
                waiting.result(timeout=10)
            owner.cancel()
            release_owner.set()
            with pytest.raises(api.Cancelled):
                first.result(timeout=10)
            assert remaining.result(timeout=20) == (
                prefix if blocked_command == "info" else True
            )
        finally:
            owner.cancel()
            waiter.cancel()
            active.cancel()
            release_owner.set()


# GATK on Windows: java with the native GKL sidecar on its classpath.

GKL = ("gkl_utils", "gkl_pairhmm", "gkl_pairhmm_omp", "gkl_smithwaterman")


def _gatk_prefix(tmp_path: Path, natives: tuple[str, ...] = GKL) -> Path:
    prefix = tmp_path / "profile with spaces"
    package = prefix / "share" / "gatk4-4.6.2.0-1"
    package.mkdir(parents=True)
    (package / "gatk-package-4.6.2.0-local.jar").write_bytes(b"PK")
    sidecar = prefix / "Library" / "share" / "gkl"
    sidecar.mkdir(parents=True)
    with zipfile.ZipFile(sidecar / "gkl-native-wgse.jar", "w") as native:
        for name in natives:
            native.writestr(f"com/intel/gkl/native/{name}.dll", b"MZ")
    java = prefix / "Library" / "bin"
    java.mkdir(parents=True)
    (java / "java.exe").write_bytes(b"MZ")
    return prefix


def _windows_gatk(tmp_path, monkeypatch, prefix: Path) -> str | None:
    """pixi_env_tool("gatk") on Windows, in the gatk environment at prefix,
    with an unrelated gatk on PATH."""
    python_tool(tmp_path / "host", "gatk", "")
    monkeypatch.setenv("PATH", str(tmp_path / "host"))
    _broken_pixi(tmp_path, monkeypatch)
    _in_environment(monkeypatch, "gatk", prefix, windows=True)
    return pixi_tools.pixi_env_tool("gatk")


def test_windows_gatk_runs_java_with_the_native_sidecar(tmp_path, monkeypatch):
    prefix = _gatk_prefix(tmp_path)

    command = _windows_gatk(tmp_path, monkeypatch, prefix)

    assert command is not None
    # The path has spaces: the command line must split back into these args.
    args = _tool_command_parts(command)
    # contract: the upstream launcher's `-jar` ignores an added classpath, so
    # the environment's Java runs GATK's Main with the GKL sidecar first.
    assert args[0] == str(prefix / "Library/bin/java.exe")
    assert "-jar" not in args
    assert args[-1] == "org.broadinstitute.hellbender.Main"
    assert args[args.index("-cp") + 1].split(";") == [
        str(prefix / "Library/share/gkl/gkl-native-wgse.jar"),
        str(prefix / "share/gatk4-4.6.2.0-1/gatk-package-4.6.2.0-local.jar"),
    ]
    # contract: GATK's packaged JVM options, and Java's default heap sizing.
    assert "-Dsamjdk.use_async_io_write_samtools=true" in args
    assert not any(arg.startswith("-Xmx") for arg in args)


@pytest.mark.parametrize(
    "missing_jar",
    [
        "Library/share/gkl/gkl-native-wgse.jar",
        "share/gatk4-4.6.2.0-1/gatk-package-4.6.2.0-local.jar",
    ],
)
def test_windows_gatk_missing_a_jar_has_repair_advice(
    tmp_path, monkeypatch, fake_pixi, missing_jar
):
    prefix = _gatk_prefix(tmp_path)
    (prefix / missing_jar).unlink()
    assert _windows_gatk(tmp_path, monkeypatch, prefix) is None

    # Elsewhere the gatk on PATH would do.
    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    assert pixi_tools.pixi_env_tool("gatk") is not None

    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setenv("PIXI_EXE", str(fake_pixi.exe))
    monkeypatch.setenv("PATH", str(fake_pixi.host_bin))
    fake_pixi.env("gatk", locked=("gatk4",))
    monkeypatch.setattr(dependency_checks, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(WGSExtractError) as exc:
        dependency_checks.verify_dependencies(["gatk"])
    assert "install_windows.bat" in str(exc.value)
    assert "pixi install --locked -e gatk" in str(exc.value)


def test_windows_gatk_rejects_an_unqualified_jar_abi(tmp_path, monkeypatch):
    prefix = _gatk_prefix(tmp_path)
    jar = prefix / "share/gatk4-4.6.2.0-1/gatk-package-4.6.2.0-local.jar"
    jar.rename(jar.with_name("gatk-package-4.7.0-local.jar"))
    assert _windows_gatk(tmp_path, monkeypatch, prefix) is None


@pytest.mark.parametrize("missing", ["gkl_pairhmm_omp", "gkl_smithwaterman"])
def test_windows_gatk_rejects_incomplete_older_sidecar(tmp_path, monkeypatch, missing):
    prefix = _gatk_prefix(tmp_path, tuple(n for n in GKL if n != missing))
    assert _windows_gatk(tmp_path, monkeypatch, prefix) is None


@posix_pixi
def test_default_env_probe_does_not_leak_system_path_multiqc(
    tmp_path, monkeypatch, fake_pixi
):
    """A stale system multiqc on PATH must not fool default-env probing into
    skipping the installed Pixi multiqc environment."""
    from wgsextract_cli.core import dependencies

    default_prefix = tmp_path / "envs" / "default"
    (default_prefix / "bin").mkdir(parents=True)
    host_bin = tmp_path / "system-bin"
    python_tool(host_bin, "multiqc", 'print("multiqc, version 1.15")')
    mqc_prefix = fake_pixi.env("multiqc")
    python_tool(mqc_prefix / "bin", "multiqc", 'print("multiqc, version 1.35")')

    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    monkeypatch.setenv("PIXI_EXE", str(fake_pixi.exe))
    monkeypatch.setenv("PATH", str(host_bin))
    _in_environment(monkeypatch, "default", default_prefix, windows=False)
    dependencies.clear_tool_caches()

    resolved = dependencies.get_tool_path("multiqc")
    assert resolved is not None
    assert "-e multiqc" in resolved
    assert str(host_bin) not in resolved
    dependencies.clear_tool_caches()


@posix_pixi
def test_probe_environment_with_pixi_uses_conda_prefix_for_pythonless_envs(
    tmp_path, monkeypatch, real_fake_pixi
):
    """PR #1463: no-default-feature Pixi envs (verifybamid2, somalier, imputation)
    run the host Python where sys.prefix != CONDA_PREFIX; probing must search
    CONDA_PREFIX, not sys.prefix."""
    vb_prefix = real_fake_pixi.env("verifybamid2")
    python_tool(vb_prefix / "bin", "verifybamid2", 'print("verifybamid2")')
    # Ensure the fake env does not ship its own python so fake_pixi uses host python
    # (whose sys.prefix differs from CONDA_PREFIX == vb_prefix).
    fake_python = vb_prefix / "bin" / "python"
    if fake_python.exists():
        fake_python.unlink()

    default_prefix = tmp_path / "envs" / "default"
    (default_prefix / "bin").mkdir(parents=True)
    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    monkeypatch.setenv("PIXI_EXE", str(real_fake_pixi.exe))
    _in_environment(monkeypatch, "default", default_prefix, windows=False)

    command = pixi_tools.pixi_env_tool("verifybamid2")
    assert command is not None
    assert "-e verifybamid2" in command
    assert command.endswith("verifybamid2")


@posix_pixi
def test_probe_environment_tolerates_one_arg_shutil_which_monkeypatch(
    tmp_path, monkeypatch
):
    """PR #1463: tests like test_keep_awake monkeypatch shutil.which with a
    1-arg callable; probing the current Pixi env must not raise TypeError."""
    import shutil

    prefix = tmp_path / "env"
    python_tool(prefix / "bin", "samtools", 'print("samtools")')
    original_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: original_which(name))

    assert pixi_tools._probe_environment(str(prefix), ["samtools"], False) == (
        "direct-name:samtools"
    )


@posix_pixi
def test_cli8_sys_prefix_conda_meta_pixi_resolves_directly_and_preserves_env(
    tmp_path, monkeypatch
):
    """Outside an activated Pixi shell (no PIXI_ENVIRONMENT_NAME and prefix/bin
    not on PATH), a Python whose sys.prefix has conda-meta/pixi resolves tools
    directly without spawning `pixi run`, and child launches see prefix/bin and
    JAVA_HOME while preserving caller overrides."""
    from wgsextract_cli.core.utils import run_command

    prefix = tmp_path / "pixi-env"
    (prefix / "conda-meta").mkdir(parents=True)
    (prefix / "conda-meta" / "pixi").write_text(
        json.dumps(
            {
                "environment_name": "dev",
                "environment_lock_file_hash": "deadbeef01234567",
            }
        ),
        encoding="utf-8",
    )
    (prefix / "lib" / "jvm" / "lib" / "server").mkdir(parents=True)
    python_tool(
        prefix / "bin",
        "samtools",
        "import json, os\n"
        "print(json.dumps({\n"
        "    'PATH': os.environ.get('PATH', ''),\n"
        "    'CONDA_PREFIX': os.environ.get('CONDA_PREFIX', ''),\n"
        "    'JAVA_HOME': os.environ.get('JAVA_HOME', ''),\n"
        "    'JAVA_LD_LIBRARY_PATH': os.environ.get('JAVA_LD_LIBRARY_PATH', ''),\n"
        "    'CUSTOM': os.environ.get('CUSTOM', ''),\n"
        "}))\n",
    )
    for var in [k for k in os.environ if k.startswith("PIXI_")] + [
        "CONDA_PREFIX",
        "JAVA_HOME",
        "JAVA_LD_LIBRARY_PATH",
    ]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    _broken_pixi(tmp_path, monkeypatch)

    command = pixi_tools.pixi_env_tool("samtools")
    assert command is not None
    assert not pixi_tools.is_pixi_tool_command(command)
    assert Path(command).resolve() == (prefix / "bin" / "samtools").resolve()
    assert pixi_tools.is_pixi_tool_path(command)

    result = run_command([command], capture_output=True)
    observed = json.loads(result.stdout)
    assert observed["PATH"].split(os.pathsep)[0] == str(prefix / "bin")
    assert observed["CONDA_PREFIX"] == str(prefix)
    assert observed["JAVA_HOME"] == str(prefix / "lib" / "jvm")
    assert observed["JAVA_LD_LIBRARY_PATH"] == str(
        prefix / "lib" / "jvm" / "lib" / "server"
    )

    override_env = {
        "PATH": "/custom/bin",
        "JAVA_HOME": "/custom/jdk",
        "CUSTOM": "kept",
    }
    override_result = run_command([command], capture_output=True, env=override_env)
    override_obs = json.loads(override_result.stdout)
    assert override_obs["PATH"].split(os.pathsep) == [
        str(prefix / "bin"),
        "/custom/bin",
    ]
    assert override_obs["JAVA_HOME"] == "/custom/jdk"
    assert override_obs["CUSTOM"] == "kept"


@posix_pixi
def test_cli8_env_only_tool_still_uses_dedicated_pixi_env(
    fake_pixi, tmp_path, monkeypatch
):
    """ENV_ONLY_TOOLS (e.g. cyrius_python) still route to their dedicated Pixi
    env even when sys.prefix is a Pixi `dev` environment without PIXI_ENVIRONMENT_NAME."""
    dev_prefix = tmp_path / "dev-env"
    (dev_prefix / "conda-meta").mkdir(parents=True)
    (dev_prefix / "conda-meta" / "pixi").write_text(
        json.dumps({"environment_name": "dev"}), encoding="utf-8"
    )
    python_tool(dev_prefix / "bin", "python", "")
    monkeypatch.setattr(sys, "prefix", str(dev_prefix))
    cyrius_prefix = fake_pixi.env("cyrius", locked=("cyrius",))

    command = pixi_tools.pixi_env_tool("cyrius_python")
    assert command is not None
    assert pixi_tools.is_pixi_tool_command(command)
    assert _run(command, "-c", "import sys; print(sys.prefix)") == f"{cyrius_prefix}\n"


@pytest.mark.parametrize(
    ("host", "expected"), [("osx-arm64", False), ("linux-64", None)]
)
def test_2968_pixi_distinguishes_incompatible_host_from_unknown_virtual_packages(
    fake_pixi, monkeypatch, host, expected
):
    from wgsextract_cli.core import optional_tools, tool_catalog

    monkeypatch.setitem(tool_catalog.HOST_ONLY_TOOLS, "wgse-deepvariant", lambda: True)

    prefix = fake_pixi.env("deepvariant", installed=False)
    fake_pixi.set(
        info_stdout=json.dumps(
            {
                "platform": host,
                "environments_info": [
                    {
                        "name": "deepvariant",
                        "prefix": str(prefix),
                        "platforms": [
                            {
                                "name": "linux-64-cuda",
                                "subdir": "linux-64",
                                "virtual_packages": ["cuda=12"],
                            }
                        ],
                    }
                ],
            }
        ),
        list_returncode=1,
        list_stdout="unsupported-platform",
    )
    assert pixi_tools.locked_for_platform("wgse-deepvariant") is expected
    if expected is False:
        assert optional_tools.installable("wgse-deepvariant") is False
        assert pixi_tools.pixi_install_command("wgse-deepvariant") is None
        from wgsextract_cli.core.tool_catalog import INSTALL_HINTS, host_label

        with pytest.raises(api.CommandFailed) as error:
            api.tools.get(api.ToolsGetParams(tool="wgse-deepvariant"))
        assert str(error.value) == (
            f"No Pixi package for wgse-deepvariant is available for {host_label()}. "
            f"{INSTALL_HINTS['wgse-deepvariant']}"
        )
        assert not fake_pixi.installed("deepvariant")


def test_2968_same_os_other_architecture_defers_to_pixi(fake_pixi):
    prefix = fake_pixi.env("deepvariant", installed=False)
    fake_pixi.set(
        info_stdout=json.dumps(
            {
                "platform": "osx-arm64",
                "environments_info": [
                    {
                        "name": "deepvariant",
                        "prefix": str(prefix),
                        "platforms": [{"name": "osx-64", "subdir": "osx-64"}],
                    }
                ],
            }
        ),
        list_stdout='[{"name": "wgse-deepvariant"}]',
    )
    assert pixi_tools.locked_for_platform("wgse-deepvariant") is True


@pytest.mark.parametrize(
    ("host", "platforms", "expected"),
    [
        ("linux-aarch64", [{"name": "linux-64", "subdir": "linux-64"}], False),
        ("osx-arm64", [{"name": "osx-64", "subdir": "osx-64"}], None),
        ("win-arm64", [{"name": "win-64", "subdir": "win-64"}], None),
        ("linux-aarch64", [], None),
        ("linux-aarch64", None, None),
        ("linux-aarch64", [{}], None),
        (
            "linux-aarch64",
            [
                {
                    "name": "linux-aarch64-custom",
                    "subdir": "linux-aarch64",
                    "virtual_packages": {"__cuda": "12"},
                }
            ],
            None,
        ),
    ],
)
def test_2964_platform_exclusion_is_distinct_from_unknown_or_virtual_selection(
    fake_pixi, host, platforms, expected
):
    fake_pixi.env("pharmcat", installed=False)
    fake_pixi.set(
        info_stdout=json.dumps(
            {
                "platform": host,
                "environments_info": [{"name": "pharmcat", "platforms": platforms}],
            }
        ),
        list_stdout="unavailable",
        list_returncode=1,
    )
    assert pixi_tools.locked_for_platform("pharmcat_python") is expected
