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
    platform, tmp_path, monkeypatch
):
    scripts = ROOT / "gui/examples/WGSExtract/scripts"
    shell = (
        shutil.which("sh")
        if platform == "posix"
        else runtime_on_path("powershell.exe", "pwsh")
    )
    if shell is None:
        pytest.skip(f"{platform} bootstrap interpreter unavailable")
    command = (
        [shell, str(scripts / "posix/bootstrap-wgsextract-config.sh")]
        if platform == "posix"
        else [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(scripts / "windows/bootstrap-wgsextract-config.ps1"),
        ]
    )
    config = tmp_path / "config.toml"
    monkeypatch.setenv("WGSEXTRACT_GUI_CONFIG_PATH", str(config))
    monkeypatch.setenv("WGSEXTRACT_GUI_USERS_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("WGSEXTRACT_GUI_BUNDLE_WORKSPACE", str(tmp_path / "app"))
    bootstrap = subprocess.run(
        command,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=90 if platform == "windows" else 30,
    )
    generated = json.loads(bootstrap.stdout)
    assert Path(generated["path"]) == config
    config.write_text(generated["contents"], encoding="utf-8")
    assert tomllib.loads(config.read_text(encoding="utf-8"))["output_directory"] == ""
