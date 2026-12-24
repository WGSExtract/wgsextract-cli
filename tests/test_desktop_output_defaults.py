"""Guard the desktop-to-CLI output-directory boundary."""

import json
import re
import shutil
import subprocess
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
    # Windows collects text again after killing the process; POSIX attaches bytes.
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    lines = (stderr or "").splitlines()
    if BOOTSTRAP_RETURNED in lines:
        return "after the bootstrap returned (process exit or output capture)"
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
            "process exit or output capture",
        ),
        ("WGSE test: Windows bootstrap started\n", "inside the bootstrap script"),
        (
            "WGSE test: Windows bootstrap started\n"
            "WGSE test: Windows bootstrap returned\n",
            "process exit or output capture",
        ),
    ],
)
def test_2801_bootstrap_timeout_reports_last_completed_stage(
    stderr: bytes | str | None, stage: str
) -> None:
    assert stage in _windows_bootstrap_stage(stderr)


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
    try:
        bootstrap = subprocess.run(
            command,
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=90 if platform == "windows" else 30,
        )
    except subprocess.TimeoutExpired as exc:
        if platform == "windows":
            exc.add_note(f"Windows bootstrap: {_windows_bootstrap_stage(exc.stderr)}.")
            exc.add_note(f"stdout: {exc.stdout!r}\nstderr: {exc.stderr!r}")
        raise
    if platform == "windows":
        lines = bootstrap.stderr.splitlines()
        assert BOOTSTRAP_STARTED in lines
        assert BOOTSTRAP_RETURNED in lines
    generated = json.loads(bootstrap.stdout)
    assert Path(generated["path"]) == config
    config.write_text(generated["contents"], encoding="utf-8")
    assert tomllib.loads(config.read_text(encoding="utf-8"))["output_directory"] == ""
