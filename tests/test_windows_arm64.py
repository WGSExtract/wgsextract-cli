import argparse
import importlib.util
import os
import platform
import shutil
import struct
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fake_pixi as fake_pixi
from wgsextract_cli.cli.platform_support import verify_platform_support
from wgsextract_cli.commands.dev.benchmark import environment
from wgsextract_cli.commands.qc import commands as qc_commands
from wgsextract_cli.core import (
    dependency_checks,
    drive_speed,
    pixi_tools,
    process_registry,
    utils,
    windows_arm64,
)
from wgsextract_cli.core.alignment import bam_digest, profiles
from wgsextract_cli.core.conda_packages import package_build
from wgsextract_cli.core.runtime_discovery import require_runtime
from wgsextract_cli.core.utils import ToolLaunchError, WGSExtractError
from wgsextract_cli.server import preflight, preflight_readiness

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in environment needs POSIX shebangs"
)


@pytest.mark.skipif(
    windows_arm64.windows_native_machine() != 0xAA64
    or windows_arm64.pe_machine(Path(sys.executable)) != 0xAA64,
    reason="requires a native Windows ARM64 process",
)
def test_native_process_audit_drains_both_full_output_pipes(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts"
    script /= "qualify_windows_arm64_process.ps1"
    shutil.copyfile(sys.executable, tmp_path / "native-python.exe")
    report = tmp_path / "audit.json"
    code = (
        "import sys; sys.stdin.read(); "
        "sys.stdout.write('x'*65536); sys.stderr.write('y'*65536)"
    )

    def quote(value: str | Path) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    command = (
        f"& {quote(script)} -Executable {quote(sys.executable)} "
        f"-Arguments @('-u', '-c', {quote(code)}) "
        f"-Prefix {quote(tmp_path)} -Report {quote(report)}"
    )
    subprocess.run(
        [require_runtime("pwsh"), "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    assert Path(str(report) + ".stdout.log").read_bytes() == b"x" * 65536
    assert Path(str(report) + ".stderr.log").read_bytes() == b"y" * 65536


@pytest.mark.parametrize("tool", ["gatk", "deepvariant"])
def test_arm64_callers_fail_before_input_or_tool_resolution(
    tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    # Looking the tool up on a simulated Windows fails some other way.
    with pytest.raises(WGSExtractError, match="native Windows ARM64"):
        verify_platform_support(
            argparse.Namespace(command="call", call_cmd="small", caller=tool)
        )
    with pytest.raises(WGSExtractError, match="native Windows ARM64"):
        dependency_checks.verify_dependencies([tool])
    assert "native Windows ARM64" in str(dependency_checks.get_tool_version(tool))


def test_arm64_rejects_gatk_java_dispatch_before_process_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    # Even when native Rust rgatk is installed and preferred, direct Java GATK
    # launches must remain unconditionally blocked on Windows ARM64 (#2689).
    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path",
        lambda name, **_: "C:\\rgatk.exe" if name == "rgatk" else None,
    )
    with pytest.raises(WGSExtractError, match="pinned GKL"):
        utils.run_command(
            [
                Path(sys.executable),
                "-cp",
                "gatk.jar",
                "org.broadinstitute.hellbender.Main",
            ]
        )


@pytest.mark.parametrize("category", ["mandatory", "optional"])
def test_arm64_dependency_report_explains_unsupported_tools_without_install_hint(
    category: str, monkeypatch: pytest.MonkeyPatch, fake_pixi: FakePixi
) -> None:
    """Neither tool is installed, and installing an x64 environment is no fix."""
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    arguments: dict[str, list[str]] = {"mandatory": [], "optional": []}
    arguments[category] = ["gatk", "run_deepvariant"]
    results = dependency_checks.check_all_dependencies(**arguments)
    reports = [
        row for row in results[category] if row["name"] in {"gatk", "run_deepvariant"}
    ]
    assert len(reports) == 2
    assert all("native Windows ARM64" in row["version"] for row in reports)
    assert all(row["path"] is None for row in reports)
    assert not any("Run:" in row["version"] for row in reports)


@pytest.mark.parametrize("machine", [0x8664, None])
def test_x64_windows_gatk_remains_available(
    machine: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: machine)
    verify_platform_support(
        argparse.Namespace(command="call", call_cmd="small", caller="gatk")
    )
    assert windows_arm64.unsupported_windows_arm64_tool("gatk") is None


def test_os_architecture_is_queried_instead_of_emulated_python_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    query = Mock()

    def set_native(_handle: object, _process: object, native: object) -> int:
        native._obj.value = 0xAA64  # type: ignore[attr-defined]
        return 1

    query.side_effect = set_native
    kernel = Mock(IsWow64Process2=query)
    monkeypatch.setattr(
        windows_arm64.ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False
    )
    assert windows_arm64.windows_native_machine() == 0xAA64
    assert kernel.GetCurrentProcess.argtypes == ()
    assert kernel.GetCurrentProcess.restype is windows_arm64.ctypes.c_void_p
    assert query.argtypes == [
        windows_arm64.ctypes.c_void_p,
        windows_arm64.ctypes.POINTER(windows_arm64.ctypes.c_ushort),
        windows_arm64.ctypes.POINTER(windows_arm64.ctypes.c_ushort),
    ]
    assert query.restype is windows_arm64.ctypes.c_int
    assert windows_arm64.unsupported_windows_arm64_tool("gatk") is not None


def test_simulated_windows_does_not_infer_os_architecture_from_an_arm_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.setattr(windows_arm64.ctypes, "WinDLL", None, raising=False)
    host = Mock()
    host.name = "posix"
    monkeypatch.setattr(windows_arm64, "os", host)
    assert windows_arm64.windows_native_machine() is None
    host.name = "nt"
    with pytest.raises(OSError, match="architecture query is unavailable"):
        windows_arm64.windows_native_machine()


def _launches(command: list[object]) -> None:
    """``command`` passes the ARM64 checks: the OS is asked to start it (and
    can't, as the stand-in executables are only PE headers)."""
    with pytest.raises(ToolLaunchError, match="Could not start"):
        utils.run_command(command)


def _write_pe(path: Path, machine: int) -> None:
    header = bytearray(64)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 64)
    path.write_bytes(header + b"PE\0\0" + struct.pack("<H", machine) + bytes(18))


@pytest.fixture
def _native_arm64_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    python = tmp_path / "native-python.exe"
    _write_pe(python, 0xAA64)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(python))


@pytest.mark.parametrize("machine", [0x8664, 0x014C, 0xA641, 0xA64E])
def test_native_audit_rejects_emulated_and_hybrid_pe(
    machine: int, tmp_path: Path
) -> None:
    binary = tmp_path / "tool.dll"
    _write_pe(binary, machine)
    with pytest.raises(ValueError, match="native ARM64 requires"):
        windows_arm64.assert_arm64_pe(binary)


def test_native_audit_accepts_only_arm64_and_rejects_truncation(tmp_path: Path) -> None:
    binary = tmp_path / "tool.exe"
    _write_pe(binary, 0xAA64)
    windows_arm64.assert_arm64_pe(binary)
    binary.write_bytes(binary.read_bytes()[:-1])
    with pytest.raises(ValueError, match="missing PE/COFF"):
        windows_arm64.assert_arm64_pe(binary)


@pytest.mark.parametrize("content", [b"", b"not a PE", b"MZ" + bytes(62)])
def test_native_audit_rejects_invalid_headers(content: bytes, tmp_path: Path) -> None:
    binary = tmp_path / "tool.exe"
    binary.write_bytes(content)
    with pytest.raises(ValueError):
        windows_arm64.assert_arm64_pe(binary)


def test_arm64_runtime_rejects_configured_x64_binary_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _native_arm64_python: None
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    binary = tmp_path / "bwa.exe"
    _write_pe(binary, 0x8664)
    with pytest.raises(WGSExtractError, match="native ARM64 requires"):
        utils.run_command([binary, "mem"])
    _write_pe(binary, 0xAA64)
    _launches([binary, "mem"])


@pytest.mark.parametrize("name", ["tool.cmd", "TOOL.BAT", "test.Ps1", "tool.VBS"])
def test_3004_arm64_runtime_starts_batch_wrappers(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    wrapper = tmp_path / name
    wrapper.write_text("@exit /b 3\r\n", encoding="ascii")
    command = [str(wrapper), "two words"]
    assert windows_arm64.assert_native_windows_command(command) is None
    assert command[0] == str(wrapper)


@pytest.fixture
def _script_before_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _native_arm64_python: None
) -> Path:
    """PATH with tool.cmd in its first folder; return tool.exe in its second."""
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "tool.cmd").write_text("@exit /b 3\r\n", encoding="ascii")
    (first / "tool.cmd").chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(first), str(second)]))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    # What PATHEXT lookup answers on Windows; other systems don't have PATHEXT.
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *_args, **_kwargs: (
            str(first / "tool.cmd") if name in ("tool", "tool.cmd") else None
        ),
    )
    return second / "tool.exe"


@pytest.mark.parametrize("folder", ["", "second/"], ids=["PATH", "folder"])
def test_3004_arm64_checks_the_program_windows_starts_not_an_earlier_script(
    _script_before_program: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: str,
) -> None:
    program = _script_before_program
    if folder:
        program.with_name("tool.cmd").write_text("@exit /b 3\r\n", encoding="ascii")
        monkeypatch.setattr(
            shutil, "which", lambda *_a, **_k: str(program.with_name("tool.cmd"))
        )
    command = [f"{tmp_path}/{folder}tool" if folder else "tool", "view"]
    _write_pe(program, 0x8664)
    try:
        utils._normalize_subprocess_cmd(command)
    except WGSExtractError as error:
        assert "native ARM64 requires" in str(error)
    else:
        pytest.fail("an x64 tool.exe passed because of tool.cmd")
    _write_pe(program, 0xAA64)
    original = command.copy()
    assert windows_arm64.assert_native_windows_command(command) == str(program)
    assert command == original


@pytest.mark.parametrize("launch", ["run_command", "pipeline", "probe"])
def test_3004_arm64_names_only_the_checked_program_to_createprocess(
    _script_before_program: Path, monkeypatch: pytest.MonkeyPatch, launch: str
) -> None:
    program = _script_before_program
    _write_pe(program, 0xAA64)
    started: list[tuple[str, object]] = []

    def capture(command: list[str], **kwargs: object) -> None:
        started.append((command[0], kwargs.get("executable")))
        raise OSError("stopped before launch")

    monkeypatch.setattr(subprocess, "Popen", capture)
    if launch == "probe":
        assert dependency_checks._tool_version_at("tool", "tool").startswith("Error:")
    else:
        with pytest.raises(ToolLaunchError):
            if launch == "pipeline":
                utils.run_pipeline([["tool", "view"]], heartbeat=True)
            else:
                utils.run_command(["tool", "view"])
    assert started == [("tool", str(program))]


@pytest.mark.skipif(
    windows_arm64.windows_native_machine() != 0xAA64,
    reason="requires native Windows ARM64 Python",
)
def test_3004_arm64_child_sees_bare_argv_zero() -> None:
    code = "import sys; print(sys.orig_argv[0]); print(sys.executable)"
    result = utils.run_command(["python", "-c", code], capture_output=True)
    name, executable = result.stdout.splitlines()
    assert name == "python"
    assert Path(executable).samefile(sys.executable)


VIEWER_SCRIPTS = Path(__file__).resolve().parents[1] / "gui/examples/WGSExtract/scripts"


def _managed(program: str) -> None:
    with process_registry.managed_process([program, "view"]):
        pytest.fail("the stand-in program started")


def _viewer(program: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(VIEWER_SCRIPTS))
        import viewer_region

    viewer_region._first_variant_record("s.vcf.gz", program)


DIRECT_LAUNCHES: dict[str, Callable[[str], object]] = {
    "managed": _managed,
    "checksum": bam_digest.samtools_checksum_supported,
    "cram-profile": lambda _: profiles.probe_cram_output_version(["version=3.0"]),
    "multiqc": qc_commands._supported_multiqc_flags,
    "quickcheck": lambda _: preflight_readiness._quickcheck(Path("s.bam")),
    "gpu": lambda _: preflight._gpu(),
    "drive": drive_speed.command_bytes,
    "benchmark": lambda program: environment._command_output([program]),
    "viewer": _viewer,
}


@pytest.mark.parametrize("site", DIRECT_LAUNCHES)
@pytest.mark.parametrize(
    ("host", "image", "starts"),
    [(0xAA64, 0x8664, False), (0xAA64, 0xAA64, True), (0x8664, 0x8664, True)],
    ids=["arm64-x64-tool", "arm64-native-tool", "x64-host"],
)
def test_3066_direct_launches_are_checked_only_on_arm64(
    site: str,
    host: int,
    image: int,
    starts: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    program = tmp_path / "samtools.exe"
    _write_pe(program, image)
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: host)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: str(program))
    for module in (profiles, preflight_readiness):
        monkeypatch.setattr(module, "get_tool_path", lambda _: str(program))
    started: list[tuple[str, object]] = []

    def capture(command: list[str], **kwargs: object) -> None:
        started.append((str(command[0]), kwargs.get("executable")))
        raise OSError("stopped before launch")

    monkeypatch.setattr(subprocess, "Popen", capture)
    try:
        DIRECT_LAUNCHES[site](str(program))
    except OSError as error:
        refused = "native ARM64 requires" in str(error)
        assert refused is not starts
    checked = str(program) if host == 0xAA64 else None
    assert started == ([(str(program), checked)] if starts else [])


@pytest.mark.parametrize("host", [0xAA64, 0x8664])
def test_3066_direct_launch_keeps_a_bare_argv_zero(
    _script_before_program: Path, monkeypatch: pytest.MonkeyPatch, host: int
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: host)
    _write_pe(_script_before_program, 0xAA64)
    launch = Mock()
    command = ("tool", "view", Path("s.bam"))
    process_registry.launch_program(launch, command, timeout=5)
    checked = {"executable": str(_script_before_program)} if host == 0xAA64 else {}
    launch.assert_called_once_with(command, timeout=5, **checked)


def test_3066_direct_launch_dispatches_a_script_by_its_path(
    _script_before_program: Path, tmp_path: Path
) -> None:
    launch = Mock()
    process_registry.launch_program(launch, ["tool.cmd", "view"])
    launch.assert_called_once_with([str(tmp_path / "first" / "tool.cmd"), "view"])


def test_3066_direct_launch_refuses_gatk_and_reports_a_missing_tool(
    _script_before_program: Path, tmp_path: Path
) -> None:
    launch = Mock()
    with pytest.raises(ToolLaunchError, match="Java GATK is not supported"):
        process_registry.launch_program(launch, [str(tmp_path / "gatk.cmd")])
    with pytest.raises(FileNotFoundError, match="absent.exe"):
        process_registry.launch_program(launch, ["absent"])
    launch.assert_not_called()


@pytest.mark.parametrize(
    ("command", "starts"),
    [
        ("ssh-keygen.exe -Y sign -f key -n wgsextract -- SHA256SUMS", True),
        ("ssh-keygen.exe -Y verify -f signers -I me -n wgsextract -s sig", True),
        ("ssh-keygen.exe -Y check-novalidate -n wgsextract -s sig", True),
        ("ssh.exe -V", True),
        ("ssh-keygen.exe", False),
        ("ssh-keygen.exe -Y find-principals", False),
        ("ssh-keygen.exe -t ed25519 -f key", False),
        ("ssh-keygen.exe -f key -Y sign", False),
        ("ssh-keygen.exe -Y sign -f key -n wgsextract -- a b", False),
        ("ssh-keygen.exe -Y sign -f key -n wgsextract SHA256SUMS", False),
        ("ssh-keygen.exe -Y verify -Y find-principals", False),
        ("ssh-keygen.exe -Y verify -f signers -I me -n x -s sig -Y sign", False),
        ("ssh-keygen.exe -Y verify -f signers -I me -n x -s sig -s sig", False),
        ("ssh-keygen.exe -Y verify -f signers -I me -n x -Y sign", False),
        ("ssh-keygen.exe -Y check-novalidate -n wgsextract", False),
        ("ssh-keygen.exe -Y check-novalidate -n x -s sig -O verify-time=1", False),
        ("ssh.exe host samtools", False),
        ("ssh.exe -V host", False),
        ("ssh.exe -V -V", False),
        ("samtools.exe -Y sign", False),
    ],
)
def test_3066_arm64_emulates_openssh_only_for_signatures(
    command: str,
    starts: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    name, *arguments = command.split()
    program = tmp_path / name
    _write_pe(program, 0x8664)
    launch = Mock()
    try:
        process_registry.launch_program(launch, [program, *arguments])
    except ToolLaunchError as error:
        assert "native ARM64 requires" in str(error)
    assert launch.called is starts
    if starts:
        launch.assert_called_once_with([program, *arguments])


@pytest.mark.parametrize("image", [0x8664, 0xAA64])
@pytest.mark.parametrize("launcher", ["launch_program", "managed_process"])
def test_3066_arm64_checks_the_executable_a_caller_supplies(
    launcher: str,
    image: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    native, supplied = tmp_path / "samtools.exe", tmp_path / "other.exe"
    _write_pe(native, 0xAA64)
    _write_pe(supplied, image)
    started: list[tuple[str, object]] = []

    def capture(command: list[str], **kwargs: object) -> None:
        started.append((command[0], kwargs.get("executable")))
        raise OSError("stopped before launch")

    monkeypatch.setattr(subprocess, "Popen", capture)
    command = [str(native), "view"]
    with pytest.raises(OSError) as raised:
        if launcher == "launch_program":
            process_registry.launch_program(
                subprocess.Popen, command, executable=str(supplied)
            )
        else:
            with process_registry.managed_process(command, executable=str(supplied)):
                pytest.fail("the stand-in program started")
    if image == 0xAA64:
        assert started == [(str(native), str(supplied))]
    else:
        assert "native ARM64 requires" in str(raised.value)
        assert started == []


@pytest.mark.parametrize("supplied", ["tool", "tool.exe", "./tool.exe"])
def test_3066_arm64_starts_the_file_it_checked_for_a_relative_executable(
    supplied: str, _script_before_program: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _script_before_program
    _write_pe(program, 0xAA64)
    monkeypatch.chdir(program.parent)
    launch = Mock()
    process_registry.launch_program(launch, ["samtools"], executable=supplied)
    assert launch.call_args.args == (["samtools"],)
    started = Path(launch.call_args.kwargs["executable"])
    assert started.is_absolute()
    assert started.samefile(program)


@pytest.mark.parametrize("missing", ["check", "launcher"])
@pytest.mark.parametrize("host", [0xAA64, 0x8664])
def test_3066_viewer_with_an_older_cli_starts_no_unchecked_tool_on_arm64(
    host: int,
    missing: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.delattr(process_registry, "LAUNCH_CHECKS_WINDOWS_ARM64", raising=False)
    # The unchecked launcher of the CLI between #3004 and #3066.
    monkeypatch.setattr(
        process_registry,
        "launch_program",
        lambda launch, command, **kwargs: launch(command, **kwargs),
    )
    if missing == "launcher":
        monkeypatch.delattr(process_registry, "launch_program")
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: host)
    spec = importlib.util.spec_from_file_location(
        "viewer_with_older_cli", VIEWER_SCRIPTS / "viewer_region.py"
    )
    assert spec and spec.loader
    viewer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(viewer)
    launched = Mock(side_effect=OSError("stopped before launch"))
    monkeypatch.setattr(subprocess, "Popen", launched)
    (tmp_path / "s.vcf.gz.tbi").touch()
    program = tmp_path / "bcftools.exe"
    _write_pe(program, 0x8664)
    try:
        viewer._vcf_present_contigs(str(tmp_path / "s.vcf.gz"), str(program))
    except (OSError, viewer.CliUpdateRequired) as error:
        assert ("Update the CLI" in str(error)) is (host == 0xAA64)
    assert launched.called is (host != 0xAA64)


def test_3066_cram_profile_reports_why_samtools_was_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _native_arm64_python: None
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    samtools = tmp_path / "samtools.exe"
    _write_pe(samtools, 0x8664)
    monkeypatch.setattr(profiles, "get_tool_path", lambda _: str(samtools))
    with pytest.raises(WGSExtractError, match="native ARM64 requires"):
        profiles.validate_output_profile("archive")


@pytest.mark.parametrize("entry", [".", "second"])
@pytest.mark.parametrize("name", ["tool", "tool.exe", "tool.cmd"])
def test_3004_arm64_starts_an_absolute_path_from_a_relative_path_entry(
    _script_before_program: Path, monkeypatch: pytest.MonkeyPatch, entry: str, name: str
) -> None:
    program = _script_before_program
    _write_pe(program, 0xAA64)
    program.with_name("tool.cmd").write_text("@exit /b 3\r\n", encoding="ascii")
    monkeypatch.chdir(program.parent if entry == "." else program.parents[1])
    monkeypatch.setenv("PATH", entry)
    command = [name]
    checked = windows_arm64.assert_native_windows_command(command)
    started = Path(checked or command[0])
    assert started.is_absolute()
    assert started.samefile(
        program.with_name("tool.cmd" if name == "tool.cmd" else "tool.exe")
    )


@pytest.mark.parametrize("name", ["second/tool", "second/tool.exe", "second/tool.cmd"])
def test_3004_arm64_makes_a_relative_program_absolute(
    _script_before_program: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    program = _script_before_program
    _write_pe(program, 0xAA64)
    program.with_name("tool.cmd").write_text("@exit /b 3\r\n", encoding="ascii")
    monkeypatch.chdir(program.parents[1])
    command = [name]
    checked = windows_arm64.assert_native_windows_command(command)
    started = Path(checked or command[0])
    assert started.is_absolute()
    assert started.samefile(
        program.with_name("tool.cmd" if name.endswith(".cmd") else "tool.exe")
    )


def test_3004_arm64_does_not_search_again_for_a_missing_relative_program(
    _script_before_program: Path,
) -> None:
    started = windows_arm64.assert_native_windows_command(["missing/tool"])
    assert started == str(Path.cwd() / "missing" / "tool")


def test_3004_arm64_does_not_add_exe_to_a_name_with_an_extension(
    _script_before_program: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_pe(_script_before_program.with_name("tool.exe.exe"), 0xAA64)
    with pytest.raises(ToolLaunchError, match=r"Could not find tool\.exe "):
        utils._normalize_subprocess_cmd(["tool.exe"])
    monkeypatch.chdir(_script_before_program.parents[1])
    started = windows_arm64.assert_native_windows_command(["second/tool.exe"])
    assert started == str(Path.cwd() / "second" / "tool.exe")


def test_3004_arm64_refuses_a_name_that_only_a_script_has(
    _script_before_program: Path,
) -> None:
    with pytest.raises(ToolLaunchError, match=r"Could not find tool\.exe"):
        utils._normalize_subprocess_cmd(["tool"])
    script = _script_before_program.parents[1] / "first" / "tool.cmd"
    assert utils._normalize_subprocess_cmd(["tool.cmd", "x"])[0] == str(script)


@pytest.mark.parametrize("name", ["tool.cmd", "TOOL.BAT", "tool.Ps1"])
def test_3004_arm64_checks_a_program_image_named_like_a_script(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    binary = tmp_path / name
    _write_pe(binary, 0x8664)
    try:
        utils._normalize_subprocess_cmd([str(binary)])
    except WGSExtractError as error:
        assert "native ARM64 requires" in str(error)
    else:
        pytest.fail("an x64 program passed as a script")


@pytest.mark.parametrize("content", [b"", b"not a PE"])
def test_3004_arm64_does_not_take_a_broken_program_for_a_script(
    content: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    binary = tmp_path / "tool.EXE"
    binary.write_bytes(content)
    with pytest.raises(WGSExtractError, match="missing DOS header"):
        utils._normalize_subprocess_cmd([str(binary)])


@pytest.mark.parametrize("name", ["gatk.cmd", "GATK.bat", "gatk.Ps1"])
def test_3004_arm64_batch_wrapper_does_not_hide_an_unsupported_tool(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    wrapper = tmp_path / name
    wrapper.write_text("@exit /b 3\r\n", encoding="ascii")
    with pytest.raises(WGSExtractError, match="Java GATK is not supported"):
        utils.run_command([str(wrapper), "HaplotypeCaller"])


@pytest.mark.parametrize(
    "wrapper", ["wsl.exe", "bash.exe", "docker.exe", "docker.cmd", "docker.Ps1"]
)
def test_arm64_runtime_rejects_non_native_tool_substitutes(
    wrapper: str, monkeypatch: pytest.MonkeyPatch, _native_arm64_python: None
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    with pytest.raises(ValueError, match="tool substitutes"):
        windows_arm64.assert_native_windows_command([wrapper, "samtools"])


def test_arm64_version_probe_does_not_launch_x64_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _native_arm64_python: None
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    binary = tmp_path / "bwa.exe"
    _write_pe(binary, 0x8664)
    # A Windows PATH lookup can't be simulated on POSIX; launching the x64
    # stand-in there would fail as "exec format error" instead.
    monkeypatch.setattr(dependency_checks, "get_tool_path", lambda _: str(binary))
    assert "native ARM64 requires" in str(dependency_checks.get_tool_version("bwa"))


@pytest.mark.parametrize(
    "arguments", [["--in", "s.fasta"], ["--in", r"C:\x\s.FA.GZ"], ["--write-fasta-msa"]]
)
def test_arm64_haplogrep_rejects_foreign_jbwa_before_java(
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _native_arm64_python: None,
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    java = tmp_path / "java.exe"
    _write_pe(java, 0xAA64)
    command = [str(java), "-jar", "haplogrep3.jar", "classify"]
    with pytest.raises(WGSExtractError, match="JBWA JNI kernels are not qualified"):
        utils.run_command([*command, *arguments])
    _launches([*command, "--in", "s.vcf.gz"])
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    _launches([*command, *arguments])


def test_arm64_features_reject_prism_python_before_input_processing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    python = tmp_path / "python.exe"
    _write_pe(python, 0x8664)
    monkeypatch.setattr(sys, "executable", str(python))
    with pytest.raises(WGSExtractError, match="Prism-emulated Python"):
        verify_platform_support(argparse.Namespace(command="info"))


@posix_only
@pytest.mark.parametrize(("machine", "found"), [(0x8664, True), (0xAA64, False)])
def test_arm64_discovery_does_not_start_foreign_environments(
    machine: int, found: bool, monkeypatch: pytest.MonkeyPatch, fake_pixi: FakePixi
) -> None:
    """Finding a tool in another Pixi environment runs that environment's
    Python; on ARM64 that would be an emulated x64 one."""
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: machine)
    prefix = fake_pixi.env("multiqc")
    python_tool(prefix / "bin", "multiqc", 'print("multiqc 1.25")')
    assert (pixi_tools.pixi_env_tool("multiqc") is not None) is found


def test_arm64_rejects_cross_environment_pixi_wrappers(
    monkeypatch: pytest.MonkeyPatch, _native_arm64_python: None
) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    with pytest.raises(ValueError, match="cross-environment Pixi wrappers"):
        windows_arm64.assert_native_windows_command(
            ["pixi", "run", "-e", "bio-tools", "bwa"]
        )


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows installer")
def test_native_arm64_installer_refuses_before_bootstrap() -> None:
    if windows_arm64.windows_native_machine() != 0xAA64:
        pytest.skip("requires Windows ARM64")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", str(root / "install_windows.bat"), "--dry-run"],
        capture_output=True,
        text=True,
        encoding="oem",
        check=False,
    )
    assert result.returncode == 1
    assert "win-arm64" in result.stdout
    assert (
        "Track native CLI toolchain qualification in issue #2950 and desktop distribution in issue #2951."
        in result.stdout.splitlines()
    )
    assert "Ensuring Pixi" not in result.stdout


def test_3063_arm64_bwa_mem2_aligns_few_reads_without_a_huge_buffer(tmp_path):
    root = Path(__file__).resolve().parents[1] / "packaging/windows-arm64"
    recipe = (root / "recipes/bwa-mem2/recipe.yaml").read_text(encoding="utf-8")
    assert "0002-batch-sized-read-buffers.patch" in recipe
    bwa = shutil.which("bwa-mem2")
    if platform.system() != "Windows" or platform.machine() != "ARM64" or not bwa:
        pytest.skip("needs native Windows ARM64 bwa-mem2")
    # Every build reports version 2.3; the recipe's own gate runs this smoke test too.
    build = package_build(bwa, "bwa-mem2") or "unpackaged"
    number = build.removeprefix("wgse_arm64_")
    if not number.isdecimal() or int(number) < 2:
        pytest.skip(f"bwa-mem2 build {build} lacks #3063's fix (from wgse_arm64_2)")
    # Checks every record's position, and that one and four threads agree.
    smoke = root / "tests/bwa_smoke.py"
    command = [sys.executable, str(smoke), "--bwa", bwa, "--output", str(tmp_path)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
