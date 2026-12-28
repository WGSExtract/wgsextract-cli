"""Tools installed under paths Windows can't parse from a command line (#3004)."""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core import process_registry, windows_arm64
from wgsextract_cli.core.alignment import bam_digest
from wgsextract_cli.core.process_registry import (
    ProcessRegistry,
    run_captured,
    run_captured_pipes,
)
from wgsextract_cli.core.utils import (
    ToolLaunchError,
    popen,
    run_command,
    run_pipeline,
)

_TOO_LONG = 206

windows_only = pytest.mark.skipif(os.name != "nt", reason="CreateProcess")


@pytest.fixture
def _x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in tools here aren't ARM64 programs, so skip that check."""
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)


def _launch_error(code: int) -> OSError:
    error = OSError(2, "The filename or extension is too long")
    error.winerror = code  # type: ignore[attr-defined,unused-ignore]
    return error


def _long_folder(root: Path) -> Path:
    folder = root
    while len(str(folder)) < 1100:
        folder /= "d" * 100
    folder.mkdir(parents=True)
    return folder


class _CreateProcess:
    """Refuse a long name in the command line, as Windows does; else run Python."""

    def __init__(self, code: int = _TOO_LONG) -> None:
        self.code = code
        self.applications: list[str | None] = []

    def __call__(
        self, command: list[str], *, executable: str | None = None, **kwargs: Any
    ) -> subprocess.Popen[Any]:
        self.applications.append(executable)
        if executable is None:
            raise _launch_error(self.code)
        return subprocess.Popen(command, executable=sys.executable, **kwargs)


def _spawn(factory: _CreateProcess, command: list[str]) -> int:
    registry = ProcessRegistry()
    process = registry.spawn("tool", command, factory=factory)
    try:
        return process.wait(timeout=60)
    finally:
        registry.unregister_process("tool", process)


@pytest.mark.usefixtures("_x64_host")
def test_long_program_is_named_separately_from_its_arguments(tmp_path: Path) -> None:
    program = str(tmp_path / ("d" * 200) / ("e" * 200) / "tool.exe")
    windows = _CreateProcess()
    try:
        code = _spawn(windows, [program, "-c", "raise SystemExit(7)"])
    except OSError as error:
        pytest.fail(f"a long program path could not start: {error}")
    assert code == 7
    assert windows.applications == [None, program]


@pytest.mark.usefixtures("_x64_host")
def test_long_program_found_on_path_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / ("d" * 200) / ("e" * 200) / "tool.exe"
    program.parent.mkdir(parents=True)
    program.write_bytes(b"")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(program.parent))
    windows = _CreateProcess()
    try:
        code = _spawn(windows, ["tool", "-c", "raise SystemExit(7)"])
    except OSError as error:
        pytest.fail(f"a long program path on PATH could not start: {error}")
    assert code == 7
    assert windows.applications == [None, str(program)]


@pytest.mark.usefixtures("_x64_host")
@pytest.mark.parametrize(
    ("name", "folder", "code"),
    [
        ("tool.cmd", "d" * 200 + "/" + "e" * 200, _TOO_LONG),
        ("tool.bat", "d" * 200 + "/" + "e" * 200, _TOO_LONG),
        ("tool.exe", "short", _TOO_LONG),  # the arguments were too long instead
        ("tool.exe", "d" * 200 + "/" + "e" * 200, 5),
        ("tool.exe", "d" * 200 + "/" + "e" * 200, 2),
    ],
)
def test_other_launch_failures_are_reported_unchanged(
    tmp_path: Path, name: str, folder: str, code: int
) -> None:
    windows = _CreateProcess(code)
    with pytest.raises(OSError) as raised:
        _spawn(windows, [str(tmp_path / folder / name)])
    assert getattr(raised.value, "winerror", None) == code
    assert windows.applications == [None]


@pytest.mark.usefixtures("_x64_host")
def test_samtools_probe_starts_from_a_long_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    samtools = str(tmp_path / ("d" * 200) / ("e" * 200) / "samtools.exe")

    def run(
        command: list[str], *, executable: str | None = None, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if executable != samtools:
            raise _launch_error(_TOO_LONG)
        return subprocess.CompletedProcess(
            command, 0, "Usage: samtools checksum -O", ""
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert bam_digest.samtools_checksum_supported(samtools)


@windows_only
@pytest.mark.parametrize("by_name", [False, True], ids=["full-path", "PATH"])
def test_every_launch_path_starts_a_long_windows_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_name: bool
) -> None:
    folder = _long_folder(tmp_path)
    program = folder / "wgse-long-tool.exe"
    shutil.copy2(os.environ["COMSPEC"], program)
    monkeypatch.setenv("PATH", str(folder), prepend=os.pathsep)
    command = [
        "wgse-long-tool" if by_name else str(program),
        "/d",
        "/c",
        "echo two words",
    ]

    def through_popen() -> str:
        process = popen(command, stdout=subprocess.PIPE, text=True)
        return process.communicate(timeout=60)[0]

    def through_pipeline() -> str:
        output = tmp_path / "pipeline.txt"
        with output.open("wb") as stream:
            run_pipeline([command, command], stdout=stream)
        return output.read_text(encoding="utf-8")

    launches: dict[str, Callable[[], str]] = {
        "run_command": lambda: run_command(command, capture_output=True).stdout,
        "popen": through_popen,
        "run_pipeline": through_pipeline,
        "run_captured": lambda: run_captured(command, timeout=60).stdout,
        "run_captured_pipes": lambda: (
            run_captured_pipes(command, timeout=60, checkpoint=lambda: None).stdout
        ),
    }
    results = {}
    for name, launch in launches.items():
        try:
            results[name] = launch().strip()
        except (OSError, ToolLaunchError) as error:
            results[name] = str(error)
    # cmd echoes the quotes that Python's list2cmdline puts around the argument.
    assert {text.strip('"') for text in results.values()} == {"two words"}, results


@windows_only
def test_windows_batch_wrappers_still_start(tmp_path: Path) -> None:
    wrapper = tmp_path / "tool.cmd"
    wrapper.write_text("@echo wrapper %1\r\n@exit /b 3\r\n", encoding="ascii")
    result = run_command([str(wrapper), "two words"], capture_output=True, check=False)
    assert (result.returncode, result.stdout.strip()) == (3, 'wrapper "two words"')


@windows_only
def test_missing_long_windows_program_keeps_its_message(tmp_path: Path) -> None:
    program = _long_folder(tmp_path) / "missing.exe"
    with pytest.raises(ToolLaunchError, match=r"Could not start missing\.exe: ") as e:
        run_command([str(program)])
    original = e.value.__cause__
    assert isinstance(original, OSError)
    assert str(original.strerror or original) in str(e.value)
    assert process_registry.proc_registry.processes == {}
