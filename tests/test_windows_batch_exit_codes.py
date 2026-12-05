"""install_windows.bat and uninstall_windows.bat report failures as exit code 1
however they are started.

Started as "cmd /c script.bat" (as PowerShell and CI start it), an "exit /b 1"
inside a ( ) block ends with exit code 0 when more commands follow it in that
block, so failures inside blocks go to a top-level :fail label instead."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("install_windows.bat", "uninstall_windows.bat")


def _nonzero_exits_in_blocks(text: str) -> list[str]:
    found, depth = [], 0
    for number, line in enumerate(text.splitlines(), 1):
        code = line.strip()
        if code.lower().startswith("rem ") or code.startswith("::"):
            continue
        # install_windows.bat carries a PowerShell payload after this label.
        if code.lower() == ":bootstrap_powershell":
            break
        if code.startswith(")"):
            depth -= 1
        if depth > 0 and re.search(r"\bexit /b [1-9%!]", code, re.IGNORECASE):
            found.append(f"{number}: {code}")
        if code.endswith("("):
            depth += 1
    return found


@pytest.mark.parametrize("script", SCRIPTS)
def test_no_nonzero_exit_inside_a_block(script):
    text = (ROOT / script).read_text(encoding="ascii")
    assert _nonzero_exits_in_blocks(text) == []
    assert re.search(
        r"^:fail\r?\nrem .*\r?\nrem .*\r?\nrem .*\r?\nexit /b 1$", text, re.M
    )


def test_the_check_finds_an_exit_inside_a_block():
    text = "if 1==1 (\n    cmd /c exit 1\n    if errorlevel 1 exit /b 1\n    echo next\n)\n"
    assert _nonzero_exits_in_blocks(text) == ["3: if errorlevel 1 exit /b 1"]


@pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")
def test_uninstall_started_directly_reports_a_failure_inside_a_block(tmp_path):
    install = tmp_path / "install"
    (install / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "uninstall_windows.bat", install)
    shutil.copy2(ROOT / "scripts/windows_install_layout.ps1", install / "scripts")
    home = tmp_path / "lab user"
    home.mkdir()
    # Not an MSYS2 (no usr\bin\pacman.exe): refused inside the --remove-msys2
    # block, before the commands that follow in it.
    not_msys2 = tmp_path / "not-msys2"
    (not_msys2 / "keep.txt").parent.mkdir()
    (not_msys2 / "keep.txt").write_text("x", encoding="utf-8")
    result = subprocess.run(
        [
            "cmd.exe",
            "/d",
            "/c",
            str(install / "uninstall_windows.bat"),
            "--yes",
            "--keep-config",
            "--remove-msys2",
            "--msys2-root",
            str(not_msys2),
        ],
        env={
            **os.environ,
            "USERPROFILE": str(home),
            "HOME": str(home),
            "LOCALAPPDATA": str(home / "Local"),
            "APPDATA": str(home / "Roaming"),
            "PIXI_HOME": str(home / ".pixi"),
        },
        capture_output=True,
        text=True,
        encoding="oem",
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    assert "Refusing to remove MSYS2 root" in output
    assert result.returncode == 1, output
    assert "Uninstall complete." not in output
    assert (not_msys2 / "keep.txt").is_file()
