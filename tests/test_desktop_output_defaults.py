"""Guard the desktop-to-CLI output-directory boundary."""

import json
import re
import shutil
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from wgsextract_cli.core.runtime_discovery import runtime_on_path

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]
# Direct workspace-derived assignments are never defaults. A workspace location
# the user explicitly picks is passed as a picker result, not constructed here.
WORKSPACE_OUTPUT = re.compile(
    r"(?:\boutdir\b|\boutput_directory\b)[\"']?\s*[:=]\s*"
    r"[^;\n]*(?:workspace|mygenomes)",
    re.IGNORECASE,
)
BOOTSTRAP_STARTED = "WGSE test: Windows bootstrap started"
BOOTSTRAP_RETURNED = "WGSE test: Windows bootstrap returned"


def _windows_bootstrap_stage(stderr: bytes | str | None) -> str:
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    lines = (stderr or "").splitlines()
    if BOOTSTRAP_RETURNED in lines:
        return "after the bootstrap returned (PowerShell exit)"
    if BOOTSTRAP_STARTED in lines:
        return "inside the bootstrap script"
    return "before the bootstrap was entered (PowerShell startup)"


@pytest.mark.parametrize(
    ("stderr", "stage"),
    [
        (None, "PowerShell startup"),
        (b"WGSE test: Windows bootstrap started\r\n", "inside the bootstrap script"),
        (
            b"WGSE test: Windows bootstrap started\r\n"
            b"WGSE test: Windows bootstrap returned\r\n",
            "PowerShell exit",
        ),
        ("WGSE test: Windows bootstrap started\n", "inside the bootstrap script"),
        (
            "WGSE test: Windows bootstrap started\n"
            "WGSE test: Windows bootstrap returned\n",
            "PowerShell exit",
        ),
    ],
)
def test_2801_bootstrap_timeout_reports_last_completed_stage(
    stderr: bytes | str | None, stage: str
) -> None:
    assert stage in _windows_bootstrap_stage(stderr)


def _run_windows_bootstrap(
    command: list[str], tmp_path: Path, *, timeout: float = 90
) -> subprocess.CompletedProcess[str]:
    out_path = tmp_path / "bootstrap.stdout"
    err_path = tmp_path / "bootstrap.stderr"
    try:
        # Wait for PowerShell itself, not for EOF from every inherited handle.
        with out_path.open("wb") as stdout, err_path.open("wb") as stderr:
            result = subprocess.run(
                command, stdout=stdout, stderr=stderr, timeout=timeout, check=False
            )
    except subprocess.TimeoutExpired as exc:
        exc.output = out_path.read_bytes()
        exc.stderr = err_path.read_bytes()
        exc.add_note(f"Windows bootstrap: {_windows_bootstrap_stage(exc.stderr)}.")
        exc.add_note(f"stdout: {exc.stdout!r}\nstderr: {exc.stderr!r}")
        raise
    bootstrap = subprocess.CompletedProcess(
        command,
        result.returncode,
        out_path.read_text(encoding="utf-8"),
        err_path.read_text(encoding="utf-8"),
    )
    bootstrap.check_returncode()
    return bootstrap


def test_2801_bootstrap_does_not_wait_for_inherited_output_handles(
    tmp_path: Path,
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as gate:
        gate.settimeout(30)
        hold = (
            "import socket\n"
            f"with socket.create_connection({gate.getsockname()!r}, timeout=30) as gate:\n"
            "    gate.recv(1)\n"
        )
        launcher = (
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-S', '-c', {hold!r}], "
            "stdout=sys.stdout, stderr=sys.stderr)\n"
            "print('bootstrap output')\n"
        )
        bootstrap = _run_windows_bootstrap(
            [sys.executable, "-S", "-c", launcher], tmp_path, timeout=15
        )
        with gate.accept()[0]:
            assert bootstrap.stdout == "bootstrap output\n"


def test_desktop_does_not_inject_workspace_output_defaults():
    gui = ROOT / "gui"
    sources = (
        gui / "app/web/src",
        gui / "app/shared",
        gui / "next/src",
        gui / "examples/WGSExtract/pages",
    )
    overrides = [
        str(path.relative_to(ROOT))
        for folder in sources
        for path in folder.rglob("*")
        if path.suffix in {".ts", ".svelte", ".json"}
        and WORKSPACE_OUTPUT.search(path.read_text(encoding="utf-8"))
    ]
    assert not overrides, overrides


def test_classic_settings_author_never_prefills_output_directory():
    settings = ROOT / "gui/examples/WGSExtract/pages/settings.json"
    document = json.loads(settings.read_text(encoding="utf-8"))

    def setting_nodes(value):
        if isinstance(value, dict):
            if value.get("key") == "output_directory":
                yield value
            for child in value.values():
                yield from setting_nodes(child)
        elif isinstance(value, list):
            for child in value:
                yield from setting_nodes(child)

    (output,) = setting_nodes(document)
    assert not any(output.get(key) for key in ("value", "default", "defaultValue")), (
        output
    )


@pytest.mark.parametrize("platform", ["posix", "windows"])
def test_first_run_output_settings_keep_the_unset_sentinel(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = ROOT / "gui/examples/WGSExtract/scripts"
    shell = (
        shutil.which("sh")
        if platform == "posix"
        else runtime_on_path("powershell.exe", "pwsh")
    )
    if shell is None:
        pytest.skip(f"{platform} bootstrap interpreter unavailable")
    if platform == "posix":
        command = [shell, str(scripts / "posix/bootstrap-wgsextract-config.sh")]
    else:
        driver = tmp_path / "trace-bootstrap.ps1"
        driver.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            f"[Console]::Error.WriteLine('{BOOTSTRAP_STARTED}')\n"
            "& $args[0]\n"
            f"[Console]::Error.WriteLine('{BOOTSTRAP_RETURNED}')\n",
            encoding="ascii",
        )
        command = [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(driver),
            str(scripts / "windows/bootstrap-wgsextract-config.ps1"),
        ]
    config = tmp_path / "config.toml"
    monkeypatch.setenv("WGSEXTRACT_GUI_CONFIG_PATH", str(config))
    monkeypatch.setenv("WGSEXTRACT_GUI_USERS_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("WGSEXTRACT_GUI_BUNDLE_WORKSPACE", str(tmp_path / "app"))
    if platform == "posix":
        bootstrap = subprocess.run(
            command,
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
    else:
        bootstrap = _run_windows_bootstrap(command, tmp_path)
        lines = bootstrap.stderr.splitlines()
        assert BOOTSTRAP_STARTED in lines
        assert BOOTSTRAP_RETURNED in lines
    generated = json.loads(bootstrap.stdout)
    assert Path(generated["path"]) == config
    config.write_text(generated["contents"], encoding="utf-8")
    assert tomllib.loads(config.read_text(encoding="utf-8"))["output_directory"] == ""
