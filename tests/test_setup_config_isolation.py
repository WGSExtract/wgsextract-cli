"""Setup must not borrow the user's configuration, even across a process kill."""

import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from queue import Queue
from threading import Thread

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "gui/examples/WGSExtract/scripts/windows/setup-wgsextract-pixi.ps1"
SHELLS = [path for name in ("powershell", "pwsh") if (path := shutil.which(name))]
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Setup process tree")
ORIGINAL = '# Keep this comment\r\nunknown_key = "échantillon"\r\n'.encode()

WRITER = """import os
from pathlib import Path
from platformdirs import user_config_dir

def checkpoint(name):
    if os.environ.get("STOP_AT") == name:
        print("checkpoint:" + name, flush=True)
        input()

path = Path(user_config_dir("wgsextract", "theontho")) / "config.toml"
Path(os.environ["WRITER_CONFIG"]).write_text(str(path))
checkpoint("before")
path.parent.mkdir(parents=True, exist_ok=True)
with path.open("wb") as stream:
    stream.write(b"# partial installer write")
    stream.flush()
    checkpoint("during")
    stream.write(b'\\ntool_runtime = "windows"\\n')
checkpoint("after")
raise SystemExit(int(os.environ.get("INSTALL_EXIT", "0")))
"""

# Activation happens after the installer returns (where the old restore ran).
ACTIVATION = """import json, os
from pathlib import Path
from platformdirs import user_config_dir
path = Path(user_config_dir("wgsextract", "theontho")) / "config.toml"
Path(os.environ["OBSERVED_CONFIG"]).write_text(json.dumps(str(path)))
raise SystemExit(1)
"""


def prepare(tmp_path: Path, shell: str) -> tuple[list[str], dict[str, str], Path]:
    home = tmp_path / "home"
    local = home / "local"
    config = local / "theontho/wgsextract/config.toml"
    config.parent.mkdir(parents=True)
    config.write_bytes(ORIGINAL)
    writer = tmp_path / "writer.py"
    writer.write_text(WRITER)
    activation = tmp_path / "activation.py"
    activation.write_text(ACTIVATION)
    pixi = tmp_path / "pixi.cmd"
    pixi.write_text(f'@"{sys.executable}" "{activation}"\n@exit /b %errorlevel%\n')
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("source/pixi.toml", '[workspace]\nversion = "0.0.0"\n')
        bundle.writestr(
            "source/install_windows.bat",
            # On ARM64, Setup first asks the installer whether it can install there.
            '@if "%~1"=="--dry-run" exit /b 0\r\n'
            f'@"{sys.executable}" "{writer}"\r\n@exit /b %errorlevel%\r\n',
        )
    env = {
        **os.environ,
        "LOCALAPPDATA": str(local),
        "WIN_PD_OVERRIDE_LOCAL_APPDATA": str(local),
        "APPDATA": str(home / "roaming"),
        "USERPROFILE": str(home),
        "HOME": str(home),
        "PIXI_HOME": str(home / "pixi"),
        "PIXI": str(pixi),
        "WGSEXTRACT_INSTALL_DIR": str(tmp_path / "runtime"),
        "WGSEXTRACT_GUI_BUNDLE_WORKSPACE": str(tmp_path / "bundle"),
        "WGSEXTRACT_PIXI_BASE_DIR": str(tmp_path / "pixi-state"),
        "WGSEXTRACT_ARCHIVE_URL": str(archive),
        "WGSEXTRACT_REF": "custom",
        "OBSERVED_CONFIG": str(tmp_path / "observed.json"),
        "WRITER_CONFIG": str(tmp_path / "writer-config.txt"),
        "STOP_AT": "",
        "INSTALL_EXIT": "0",
        "WGSEXTRACT_SETUP_LOCK_TIMEOUT_SECONDS": "0",
    }
    scripts = tmp_path / "scripts"
    shutil.copytree(SETUP.parent, scripts)
    setup = scripts / SETUP.name
    source = setup.read_text(encoding="utf-8")
    # Pause inside finally, just before the old byte restoration. No production
    # fault-injection setting is needed, and both versions use the same seam.
    source = source.replace(
        "        Pop-Location\n",
        '        if ($env:STOP_AT -eq "post-installer") {\n'
        '            Write-Host "checkpoint:post-installer"\n'
        "            Read-Host | Out-Null\n"
        "        }\n        Pop-Location\n",
        1,
    )
    setup.write_text(source, encoding="utf-8")
    return (
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(setup)],
        env,
        config,
    )


def run_setup(
    command: list[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=128)


def assert_clean(tmp_path: Path, config: Path) -> None:
    written = Path((tmp_path / "writer-config.txt").read_text())
    assert written.is_relative_to(tmp_path / "runtime/tmp")
    assert written.match("installer-config/theontho/wgsextract/config.toml")
    assert json.loads((tmp_path / "observed.json").read_text()) == str(config)
    assert not list((tmp_path / "runtime/tmp").glob("install.*"))
    assert not (tmp_path / "runtime/.setup-transaction.json").exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("state", ["existing", "missing", "readonly", "failure"])
def test_setup_config_normal_end(tmp_path: Path, shell: str, state: str) -> None:
    command, env, config = prepare(tmp_path, shell)
    before = config.stat()
    if state == "missing":
        config.unlink()
    elif state == "readonly":
        config.chmod(stat.S_IREAD)
    elif state == "failure":
        env["INSTALL_EXIT"] = "37"
    try:
        result = run_setup(command, env)
        assert result.returncode == (37 if state == "failure" else 0), (
            result.stdout + result.stderr
        )
        if state == "missing":
            assert not config.exists()
        else:
            assert config.read_bytes() == ORIGINAL
            assert config.stat().st_mtime_ns == before.st_mtime_ns
        if state != "failure":
            assert_clean(tmp_path, config)
    finally:
        if config.exists():
            config.chmod(stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.parametrize("shell", SHELLS)
def test_2951_refused_arm64_setup_leaves_no_shared_folders(
    tmp_path: Path, shell: str
) -> None:
    command, env, config = prepare(tmp_path, shell)
    with zipfile.ZipFile(tmp_path / "source.zip", "w") as bundle:
        bundle.writestr("source/pixi.toml", '[workspace]\nversion = "0.0.0"\n')
        bundle.write(ROOT / "install_windows.bat", "source/install_windows.bat")
    env["PROCESSOR_ARCHITECTURE"] = "ARM64"
    del env["PIXI"]
    # No Pixi here, but install_windows.bat needs Windows PowerShell.
    system = Path(env["SYSTEMROOT"]) / "System32"
    env["PATH"] = os.pathsep.join((str(system), str(system / "WindowsPowerShell/v1.0")))
    result = run_setup(command, env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Native Windows ARM64 (win-arm64) is not yet qualified." in result.stdout
    assert not Path(env["PIXI_HOME"]).exists()
    assert not Path(env["WGSEXTRACT_PIXI_BASE_DIR"]).exists()
    assert not (tmp_path / "runtime/app").exists()
    assert config.read_bytes() == ORIGINAL


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("point", ["before", "during", "after", "post-installer"])
@pytest.mark.parametrize("edit", [False, True], ids=["unchanged", "user-edit"])
def test_setup_config_kill_and_retry(
    tmp_path: Path, shell: str, point: str, edit: bool
) -> None:
    command, env, config = prepare(tmp_path, shell)
    env["STOP_AT"] = point
    with subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        assert process.stdout is not None
        output: Queue[str] = Queue()

        def read_output() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                output.put(line)
            output.put("EOF")

        reader = Thread(target=read_output, daemon=True)
        reader.start()
        try:
            lines = []
            while True:
                line = output.get(timeout=128)
                lines.append(line)
                assert line != "EOF", "".join(lines)
                if line.strip() == f"checkpoint:{point}":
                    break
            # The existing setup lock must reject a second concurrent Setup.
            concurrent = run_setup(command, {**env, "STOP_AT": ""})
            assert concurrent.returncode != 0
            assert "is still using" in concurrent.stdout + concurrent.stderr
        finally:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
                timeout=30,
            )
            process.wait(timeout=30)
            reader.join(timeout=30)
    assert config.read_bytes() == ORIGINAL
    expected = ORIGINAL + b"# User edit after cancellation\r\n" if edit else ORIGINAL
    config.write_bytes(expected)
    env["STOP_AT"] = ""
    result = run_setup(command, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_bytes() == expected
    assert_clean(tmp_path, config)
