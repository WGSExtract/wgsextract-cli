"""Cross-platform launchers for stand-in tool executables."""

import codecs
import ctypes
import os
import shutil
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core.windows_arm64 import windows_native_machine

HOST_IS_WINDOWS = os.name == "nt"
HOST_IS_WINDOWS_ARM64 = HOST_IS_WINDOWS and windows_native_machine() == 0xAA64


def require_bare_name_fakes() -> None:
    """Skip on Windows, where bare tool names cannot resolve .cmd fakes."""
    if HOST_IS_WINDOWS:
        pytest.skip("a .cmd fake can't stand in for a tool started by bare name")


def prepare_tool_launcher(bindir: Path, name: str) -> None:
    """Remove every old entry point before writing a replacement stand-in."""
    bindir.mkdir(parents=True, exist_ok=True)
    for suffix in ("", ".cmd", ".exe"):
        (bindir / f"{name}{suffix}").unlink(missing_ok=True)


def only_tools(
    request: pytest.FixtureRequest, *tools: str, copy_on_windows: bool = False
) -> Path:
    """Isolate PATH and Pixi; opt in to copying standalone Windows executables."""
    if HOST_IS_WINDOWS and not copy_on_windows:
        pytest.skip("links the real tools into a bin directory")
    paths = {tool: shutil.which(tool) for tool in tools}
    bindir: Path = request.getfixturevalue("fake_pixi").host_bin
    for tool, found in paths.items():
        if not found:
            pytest.skip(f"{tool} missing")
        path = str(found)
        prepare_tool_launcher(bindir, tool)
        if HOST_IS_WINDOWS:
            shutil.copy2(path, bindir)
            continue
        os.symlink(path, bindir / tool)
        # bwa-mem2's Linux build runs bwa-mem2.<SIMD level> from beside itself.
        for variant in Path(path).parent.glob(f"{tool}.*"):
            if variant.name not in paths and not (bindir / variant.name).exists():
                os.symlink(variant, bindir / variant.name)
    return bindir


def expose_tool_fakes(
    monkeypatch: pytest.MonkeyPatch, bindir: Path, *tools: str
) -> None:
    """Expose fakes for callers that resolve a filename before launching it."""
    if HOST_IS_WINDOWS:
        pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        if ".CMD" not in pathext.upper().split(os.pathsep):
            pathext += f"{os.pathsep}.CMD"
        monkeypatch.setenv("PATHEXT", pathext)
    monkeypatch.setenv("PATH", str(bindir), prepend=os.pathsep)
    for tool in tools:
        resolved = shutil.which(tool)
        assert resolved and Path(resolved).parent == bindir, (
            f"could not find fake {tool}"
        )


def python_tool(bindir: Path, name: str, source: str) -> Path:
    """Write a Python tool with a native ARM64 entry point or an x64 .cmd launcher."""
    prepare_tool_launcher(bindir, name)
    if not HOST_IS_WINDOWS:
        path = bindir / name
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o755)
        return path
    (bindir / f"{name}.py").write_text(source, encoding="utf-8")
    if HOST_IS_WINDOWS_ARM64:
        from tests.native_python_launcher import native_python_launcher

        launcher = bindir / f"{name}.exe"
        shutil.copyfile(native_python_launcher(), launcher)
        (bindir / f"{name}.python").write_text(sys.executable, encoding="utf-8")
        return launcher
    launcher = bindir / f"{name}.cmd"
    # These attributes exist only on Windows; HOST_IS_WINDOWS deliberately
    # remains fixed while tests simulate another platform.
    code_page_encode = getattr(codecs, "code_page_encode", None)
    windll = getattr(ctypes, "windll", None)
    assert code_page_encode is not None and windll is not None

    # cmd.exe reads batch files in its console code page (OEM without a console).
    code_page = windll.kernel32.GetConsoleCP() or 1  # CP_OEMCP
    command = f'@"{sys.executable}" "%~dp0{name}.py" %*\r\n'
    launcher.write_bytes(code_page_encode(code_page, command)[0])
    return launcher
