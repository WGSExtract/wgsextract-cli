"""Version probes, dependency verification and the `deps check` report, run
against small fake tools on the host's PATH and the fake pixi from
tests/fakes/pixi.py."""

import io
import json
import logging
import os
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.core import (
    dependency_checks,
    pixi_tools,
    process_registry,
    windows_arm64,
)
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.dependency_checks import (
    check_all_dependencies,
    get_tool_version,
    verify_dependencies,
)
from wgsextract_cli.core.tool_catalog import required_dependency_tools
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    ToolLaunchError,
    WGSExtractError,
    run_command,
    run_pipeline,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="NTSTATUS codes")
# Probing another environment sends pixi a multi-line `python -c` argument,
# which a batch-file pixi stand-in can't pass on.
posix_pixi = pytest.mark.skipif(
    sys.platform == "win32", reason="a batch file can't take a multi-line argument"
)


@pytest.fixture(autouse=True)
def _x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fake CMD tools exercise probe parsing, not native ARM64 qualification.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)


@pytest.fixture
def host(fake_pixi: FakePixi, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The host's programs folder, alone on PATH. The CLI runs in the
    workspace's default environment, which has none of them; its lockfile has
    minimap2 and bwa."""
    prefix = fake_pixi.env("default", locked=("minimap2", "bwa"))
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "default")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    return fake_pixi.host_bin


_PRELUDE = """\
import os, signal, sys, time
args = sys.argv[1:]  # the probe argument (--version, --help), if any
def err(text):
    print(text, file=sys.stderr)
def crash(name):
    # Windows has no such signals: it ends a crashed process with an NTSTATUS.
    if sys.platform == "win32":
        sys.stdout.flush()
        status = {"SIGILL": 0xC000001D, "SIGSEGV": 0xC0000005}[name]
        os._exit(status - (1 << 32))  # as a C int
    os.kill(os.getpid(), getattr(signal, name))
"""

# What crash(name) is reported as.
CRASHED = (
    {"SIGILL": "crashed (illegal instruction)", "SIGSEGV": "crashed (access violation)"}
    if sys.platform == "win32"
    else {"SIGILL": "crashed (SIGILL)", "SIGSEGV": "crashed (SIGSEGV)"}
)


def _tool(host: Path, name: str, body: str) -> str:
    """A fake tool on PATH running the Python body after _PRELUDE."""
    return str(python_tool(host, name, _PRELUDE + body + "\n"))


def _sh_tool(host: Path, name: str, script: str) -> str:
    """Fast POSIX stand-in executable avoiding Python interpreter startup."""
    host.mkdir(parents=True, exist_ok=True)
    path = host / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _emit_tool(
    host: Path,
    name: str,
    *,
    stdout: str = "",
    stderr: str = "",
    exit_code: int = 0,
) -> str:
    """Stand-in tool that prints fixed output and exits with ``exit_code``."""
    if sys.platform != "win32":
        lines: list[str] = []
        if stdout:
            lines.append(f"printf '%s\\n' {shlex.quote(stdout)}")
        if stderr:
            lines.append(f"printf '%s\\n' {shlex.quote(stderr)} >&2")
        if exit_code:
            lines.append(f"exit {exit_code}")
        return _sh_tool(host, name, "\n".join(lines))
    parts: list[str] = []
    if stdout:
        parts.append(f"print({stdout!r})")
    if stderr:
        parts.append(f"err({stderr!r})")
    if exit_code:
        parts.append(f"sys.exit({exit_code})")
    return _tool(host, name, "; ".join(parts))


def _crash_tool(host: Path, name: str, sig_name: str) -> str:
    """Stand-in tool that dies from ``sig_name`` (or Windows NTSTATUS)."""
    if sys.platform != "win32":
        sig = sig_name.removeprefix("SIG")
        return _sh_tool(host, name, f"kill -s {sig} $$")
    return _tool(host, name, f"crash({sig_name!r})")


_SLEEP_BIN = shutil.which("sleep")
_CAT_BIN = shutil.which("cat")


def _sleep_tool(host: Path, name: str, seconds: int = 60) -> str:
    """Stand-in tool that blocks until killed."""
    if sys.platform != "win32" and _SLEEP_BIN is not None:
        return _sh_tool(host, name, f"exec {shlex.quote(_SLEEP_BIN)} {seconds}")
    return _tool(host, name, f"time.sleep({seconds})")


def _same_path(a: str | None, b: str) -> bool:
    return a is not None and os.path.normcase(a) == os.path.normcase(b)


def _runs(log: Path) -> int:
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


_EXPIRE_TIMEOUT = 0.05 if sys.platform != "win32" else 0.25


def _expire_captures(capture, blocked, *timeouts):
    attempts = []

    def run(command, *, timeout, **kwargs):
        attempts.append((list(command), timeout))
        if timeout in timeouts:
            # Keep real polling and cleanup without waiting out the full budget.
            return capture(
                [str(blocked), *command[1:]], timeout=_EXPIRE_TIMEOUT, **kwargs
            )
        return capture(command, timeout=timeout, **kwargs)

    return run, attempts


# Version probes.


@pytest.mark.parametrize(
    ("tool", "body", "sh_body", "expected"),
    [
        (
            "bcftools",
            'print("bcftools 1.21"); print("Using htslib 1.21")',
            "printf 'bcftools 1.21\\nUsing htslib 1.21\\n'",
            "bcftools 1.21",
        ),
        # bwa has no --version: it prints its usage and fails, bare or not.
        (
            "bwa",
            'err("Program: bwa (alignment)"); err("Version: 0.7.18-r1243"); sys.exit(1)',
            "printf 'Program: bwa (alignment)\\nVersion: 0.7.18-r1243\\n' >&2\nexit 1",
            "Version: 0.7.18-r1243",
        ),
        # bwa-mem2 prints its usage for --version; `version` prints the version.
        (
            "bwa-mem2",
            'if args != ["version"]: print("Usage: bwa-mem2 <command>"); sys.exit(1)\n'
            'err("Launching executable bwa-mem2.avx2"); print("2.3")',
            'if [ "$#" -ne 1 ] || [ "$1" != "version" ]; then\n'
            "  printf 'Usage: bwa-mem2 <command>\\n'\n"
            "  exit 1\n"
            "fi\n"
            "printf 'Launching executable bwa-mem2.avx2\\n' >&2\n"
            "printf '2.3\\n'",
            "2.3",
        ),
        (
            "delly",
            'print("DEBUG: probing"); print("Delly version: v1.2.6")',
            "printf 'DEBUG: probing\\nDelly version: v1.2.6\\n'",
            "Delly version: v1.2.6",
        ),
        (
            "vep",
            "if args: sys.exit(2)\n"
            'print("#----#"); print("Versions:"); print("  ensembl-vep : 113.0")',
            'if [ "$#" -ne 0 ]; then exit 2; fi\n'
            "printf '#----#\\nVersions:\\n  ensembl-vep : 113.0\\n'",
            "ensembl-vep : 113.0",
        ),
        ("sniffles", "sys.exit(1)", "exit 1", "Available"),
        (
            "pbsv",
            'if args: sys.exit(2)\nprint("Usage: pbsv <tool>"); print("Tools: discover call")',
            'if [ "$#" -ne 0 ]; then exit 2; fi\n'
            "printf 'Usage: pbsv <tool>\\nTools: discover call\\n'",
            "Available",
        ),
    ],
)
def test_version_probe_reads_each_tools_way_of_reporting(
    host, tool, body, sh_body, expected
):
    if sys.platform != "win32":
        _sh_tool(host, tool, sh_body)
    else:
        _tool(host, tool, body)

    assert get_tool_version(tool) == expected
    if tool == "bcftools":
        assert get_tool_version(tool, full_banner=True) == (
            "bcftools 1.21\nUsing htslib 1.21"
        )


def test_version_probe_without_the_tool(host):
    assert get_tool_version("samtools") is None


@posix_only
def test_a_loader_abort_is_a_crash(host):
    _emit_tool(
        host,
        "samtools",
        stderr="dyld[1]: Library not loaded: @rpath/libhts.3.dylib",
        exit_code=134,
    )

    # macOS' loader aborts the process: SIGABRT, reported as a crash.
    assert get_tool_version("samtools") == "Error: samtools crashed (SIGABRT)"


@pytest.mark.parametrize(
    ("body", "sh_body", "crashed"),
    [
        pytest.param(
            "os.kill(os.getpid(), signal.SIGABRT)",
            "kill -s ABRT $$",
            "SIGABRT",
            marks=posix_only,
        ),
        # A wrapper shell reports its child's death by signal N as 128 + N.
        pytest.param("sys.exit(132)", "exit 132", "SIGILL", marks=posix_only),
        pytest.param(
            "os.kill(os.getpid(), 35)",
            "kill -35 $$",
            "signal 35",
            marks=pytest.mark.skipif(
                not sys.platform.startswith("linux"), reason="Linux's real-time signals"
            ),
        ),
        (
            'crash("SIGSEGV")',
            "kill -s SEGV $$",
            CRASHED["SIGSEGV"].removeprefix("crashed (")[:-1],
        ),
        pytest.param(
            "os._exit(0xC0000135 - (1 << 32))",
            None,
            "a DLL it needs was not found",
            marks=windows_only,
        ),
        pytest.param(
            "os._exit(0xC0000417 - (1 << 32))",
            None,
            "NTSTATUS 0xC0000417",
            marks=windows_only,
        ),
    ],
)
def test_a_tool_that_dies_is_reported_crashed(host, body, sh_body, crashed):
    if sys.platform != "win32" and sh_body is not None:
        _sh_tool(host, "samtools", sh_body)
    else:
        _tool(host, "samtools", body)

    assert get_tool_version("samtools") == f"Error: samtools crashed ({crashed})"


@pytest.mark.parametrize("code", [0, 1, 127, 128, 160, 255])
def test_ordinary_exit_codes_are_not_crashes(host, code):
    _emit_tool(host, "samtools", stdout="samtools 1.21", exit_code=code)

    version = get_tool_version("samtools")

    assert version is not None and "crashed" not in version


def test_version_probe_reports_a_missing_library(host):
    _emit_tool(
        host,
        "samtools",
        stderr="dyld[1]: Library not loaded: @rpath/libhts.3.dylib",
        exit_code=1,
    )

    assert get_tool_version("samtools") == (
        "Error: dyld[1]: Library not loaded: @rpath/libhts.3.dylib"
    )


def test_version_probe_reports_a_missing_shared_library_on_linux(host):
    _emit_tool(
        host,
        "samtools",
        stderr=(
            "samtools: error while loading shared libraries: libhts.so.3: "
            "cannot open shared object file: No such file or directory"
        ),
        exit_code=127,
    )

    version = get_tool_version("samtools")

    assert version is not None and version.startswith("Error: samtools: error while")


def test_a_wrapper_whose_target_is_not_found_is_an_error(host):
    _emit_tool(
        host,
        "tabix",
        stderr="/env/bin/tabix: 2: exec: tabix.real: not found",
        exit_code=127,
    )

    assert get_tool_version("tabix") == (
        "Error: /env/bin/tabix: 2: exec: tabix.real: not found"
    )


def test_not_found_in_help_text_is_no_error(host):
    _emit_tool(
        host,
        "fastp",
        stdout="usage: fastp\n  exits 3 if the adapter is not found",
        exit_code=1,
    )

    assert get_tool_version("fastp") == "Available"


def test_a_timed_out_probe_is_retried_with_a_longer_limit(host, monkeypatch):
    samtools = _emit_tool(host, "samtools", stdout="samtools 1.21")
    blocked = _sleep_tool(host, "blocked")
    run, attempts = _expire_captures(process_registry.run_captured_pipes, blocked, 2)
    monkeypatch.setattr(process_registry, "run_captured_pipes", run)
    monkeypatch.setattr(dependency_checks, "VERSION_PROBE_TIMEOUT", 2)
    monkeypatch.setattr(dependency_checks, "VERSION_PROBE_RETRY_TIMEOUT", 60)

    assert get_tool_version("samtools") == "samtools 1.21"
    resolved = get_tool_path("samtools")
    assert resolved is not None and _same_path(resolved, samtools)
    expected = [([resolved, "--version"], limit) for limit in (2, 60)]
    assert attempts == expected
    # Cached: a second probe in the same process runs nothing.
    assert get_tool_version("samtools") == "samtools 1.21"
    assert attempts == expected


def test_a_probe_that_times_out_twice_is_slow_to_start(host, monkeypatch):
    blocked = _sleep_tool(host, "samtools")
    with monkeypatch.context() as patch:
        run, attempts = _expire_captures(
            process_registry.run_captured_pipes, blocked, 1, 2
        )
        patch.setattr(process_registry, "run_captured_pipes", run)
        patch.setattr(dependency_checks, "VERSION_PROBE_TIMEOUT", 1)
        patch.setattr(dependency_checks, "VERSION_PROBE_RETRY_TIMEOUT", 2)
        with pytest.raises(MissingDependencyError) as error:
            verify_dependencies(["samtools"])

    assert str(error.value).startswith("samtools is slow to start: ")
    assert str(error.value).endswith("did not finish in 1 seconds, nor in 2 on a retry")
    assert [timeout for _, timeout in attempts] == [1, 2]
    # Not cached: once the tool starts promptly, the same process finds it.
    _emit_tool(host, "samtools", stdout="samtools 1.21")
    assert get_tool_version("samtools") == "samtools 1.21"


@posix_only
def test_a_probe_gives_the_tool_no_input(host, monkeypatch):
    """A tool that reads its input must not wait on the user's terminal: here,
    a pipe that never closes."""
    if _CAT_BIN is not None:
        _sh_tool(
            host,
            "samtools",
            f"{shlex.quote(_CAT_BIN)} >/dev/null\nprintf 'samtools 1.21\\n'",
        )
    else:
        _tool(host, "samtools", 'sys.stdin.read(); print("samtools 1.21")')
    monkeypatch.setattr(dependency_checks, "VERSION_PROBE_TIMEOUT", 2)
    monkeypatch.setattr(dependency_checks, "VERSION_PROBE_RETRY_TIMEOUT", 2)
    read_end, write_end = os.pipe()
    stdin = os.dup(0)
    os.dup2(read_end, 0)
    try:
        version = get_tool_version("samtools")
    finally:
        os.dup2(stdin, 0)
        for fd in (stdin, read_end, write_end):
            os.close(fd)

    assert version == "samtools 1.21"


# Tools in another Pixi environment.


@posix_pixi
def test_a_tool_in_another_installed_environment_is_probed_there(host, fake_pixi):
    prefix = fake_pixi.env("pacbio", locked=("sniffles",))
    _emit_tool(prefix / "bin", "sniffles", stdout="Sniffles2 2.6.3")

    assert get_tool_version("sniffles") == "Sniffles2 2.6.3"


@posix_pixi
@pytest.mark.parametrize("change", ["uninstalled", "unreadable pixi info"])
def test_a_probe_never_installs_an_environment(host, fake_pixi, tmp_path, change):
    """An environment can go after the tool was found: the probe reports it,
    and the command that installs it, without running the tool (which
    `pixi run` would install the environment for)."""
    log = tmp_path / "runs.log"
    prefix = fake_pixi.env("pacbio", locked=("sniffles",))
    _sh_tool(
        prefix / "bin",
        "sniffles",
        f"printf 'run\\n' >> {shlex.quote(str(log))}\nprintf '2.6.3\\n'",
    )
    assert get_tool_path("sniffles") is not None
    if change == "uninstalled":
        fake_pixi.uninstall("pacbio")
    else:
        fake_pixi.set(info_stdout="WARN pixi is updating")
        pixi_tools.clear_pixi_caches()

    version = get_tool_version("sniffles")

    assert version is not None
    assert version.startswith("Error: Pixi env 'pacbio' is not installed. Run: ")
    assert "install --locked" in version and version.endswith("-e pacbio")
    assert _runs(log) == 0
    assert fake_pixi.installed("pacbio") == (change != "uninstalled")


@posix_pixi
def test_1723_probe_version_changes_after_optional_environment_reinstall(
    host, fake_pixi
):
    prefix = fake_pixi.env("pacbio", locked=("sniffles",))
    _emit_tool(prefix / "bin", "sniffles", stdout="Sniffles2 2.6.3")
    assert get_tool_version("sniffles") == "Sniffles2 2.6.3"

    fake_pixi.uninstall("pacbio")
    _emit_tool(prefix / "bin", "sniffles", stdout="Sniffles2 2.7.0")
    fake_pixi.install("pacbio")

    assert get_tool_version("sniffles") == "Sniffles2 2.7.0"


def test_1723_parallel_probes_preserve_order_and_scoped_config(host, tmp_path):
    marker = tmp_path / "granite-started"
    if sys.platform != "win32" and _SLEEP_BIN is not None:
        q_marker = shlex.quote(str(marker))
        q_sleep = shlex.quote(_SLEEP_BIN)
        _sh_tool(
            host,
            "samtools",
            f"i=0\nwhile [ $i -lt 500 ]; do\n"
            f"  [ -f {q_marker} ] && break\n"
            f"  {q_sleep} 0.01\n"
            f"  i=$((i + 1))\n"
            f"done\n"
            f"[ -f {q_marker} ] || exit 127\n"
            f"printf 'samtools 1.21\\n'",
        )
        granite = _sh_tool(
            tmp_path / "configured",
            "granite",
            f": > {q_marker}\nprintf 'granite (0.5.0)\\n'",
        )
    else:
        _tool(
            host,
            "samtools",
            f"""
for _ in range(500):
    if os.path.isfile({str(marker)!r}):
        break
    time.sleep(0.02)
else:
    sys.exit(127)
print("samtools 1.21")
""",
        )
        granite = _tool(
            tmp_path / "configured",
            "granite",
            f'open({str(marker)!r}, "w").close(); print("granite (0.5.0)")',
        )
    config = tmp_path / "config.toml"
    config.write_text(f"granite_executable = {json.dumps(granite)}\n", encoding="utf-8")

    with scoped_config(config):
        results = check_all_dependencies(["samtools", "granite"], [])
        assert _same_path(get_tool_path("granite"), granite)

    assert get_tool_path("granite") is None
    requested = [
        (row["name"], row["version"])
        for row in results["mandatory"]
        if row["name"] not in {"WGSExtract-cli", "Python Runtime"}
    ]
    assert requested == [
        ("samtools", "samtools 1.21"),
        ("granite", "granite (0.5.0)"),
    ]


# Verifying dependencies.


def test_verify_rejects_a_pre_1_0_samtools(host):
    _emit_tool(
        host,
        "samtools",
        stdout="Program: samtools\nVersion: 0.1.19-44428cd",
        exit_code=1,
    )
    _emit_tool(host, "bcftools", stdout="bcftools 1.21")

    verify_dependencies(["bcftools"])
    with pytest.raises(WGSExtractError, match=r"samtools version Version: 0\.1\.19"):
        verify_dependencies(["samtools", "bcftools"])


@pytest.mark.parametrize("version, accepted", [("1.9", False), ("1.10", True)])
def test_verify_requires_a_samtools_with_write_index(host, version, accepted):
    """#545 review: align writes its index with samtools 1.10's --write-index."""
    _emit_tool(host, "samtools", stdout=f"samtools {version}")

    if accepted:
        verify_dependencies(["samtools"])
    else:
        with pytest.raises(WGSExtractError, match=r"samtools 1\.9 is too old"):
            verify_dependencies(["samtools"])


def test_verify_rejects_a_samtools_that_crashes(host):
    _crash_tool(host, "samtools", "SIGILL")

    with pytest.raises(WGSExtractError) as error:
        verify_dependencies(["samtools"])
    assert str(error.value) == f"samtools does not run: samtools {CRASHED['SIGILL']}"


def test_check_all_dependencies_marks_crashing_tools_missing(host):
    samtools = _emit_tool(host, "samtools", stdout="samtools 1.21")
    _crash_tool(host, "bcftools", "SIGSEGV")
    _emit_tool(host, "sniffles", stdout="Sniffles2 2.6.3")

    results = check_all_dependencies(
        ["python3", "samtools", "bcftools"], ["sniffles", "minimap2"]
    )

    by_name = {r["name"]: r for r in results["mandatory"] + results["optional"]}
    assert list(by_name) == [
        "WGSExtract-cli",
        "Python Runtime",
        "samtools",
        "bcftools",
        "sniffles",
        "minimap2",
    ]
    assert by_name["Python Runtime"]["path"] == sys.executable
    assert "(Required >= 3.13)" in by_name["Python Runtime"]["version"]
    assert _same_path(by_name["samtools"]["path"], samtools)
    assert by_name["samtools"]["runtime"] == "native"
    assert by_name["samtools"]["version"] == "samtools 1.21"
    assert by_name["bcftools"]["path"] is None
    assert by_name["bcftools"]["runtime"] == "missing"
    assert by_name["bcftools"]["version"] == f"Error: bcftools {CRASHED['SIGSEGV']}"
    assert by_name["sniffles"]["version"] == "Sniffles2 2.6.3"
    assert by_name["minimap2"]["path"] is None
    assert by_name["minimap2"]["version"].startswith("Run: ")
    assert "install --locked" in by_name["minimap2"]["version"]


@pytest.mark.skipif(
    sys.platform == "win32", reason="wgse-deepvariant is for Linux and macOS"
)
def test_deps_check_follows_wgse_deepvariant_into_its_pixi_environment_719(
    host, fake_pixi, monkeypatch
):
    """#748 review: the install hint keeps the weights step, and the
    environment, which has no Python, is found once installed even where the
    host has no `python`."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    prefix = fake_pixi.env("deepvariant", locked=("wgse-deepvariant",), installed=False)
    (prefix / "bin" / "python").unlink()
    fake_pixi.set(host_python=False)
    _emit_tool(prefix / "bin", "wgse-deepvariant", stdout="deepvariant 0.2.0")

    (missing,) = check_all_dependencies([], ["wgse-deepvariant"])["optional"]
    assert missing["path"] is None
    assert "install --locked" in missing["version"]
    assert "-e deepvariant" in missing["version"]
    assert "deepvariant_weights" in missing["version"]

    fake_pixi.install("deepvariant")
    clear_tool_caches()
    (found,) = check_all_dependencies([], ["wgse-deepvariant"])["optional"]
    assert found["path"] is not None
    assert found["version"] == "deepvariant 0.2.0"


def test_a_slow_lockfile_query_still_gives_the_install_hint(
    host, tmp_path, monkeypatch
):
    """#518: a pixi query that stalled past its limit on a cold Windows start
    dropped minimap2's install hint from `deps check`; it is retried."""
    blocked = _sleep_tool(tmp_path, "blocked-pixi")
    first, retry = pixi_tools.PIXI_QUERY_TIMEOUTS
    run, attempts = _expire_captures(process_registry.run_captured, blocked, first)
    monkeypatch.setattr(pixi_tools, "run_captured", run)

    results = check_all_dependencies([], ["minimap2"])

    (minimap2,) = results["optional"]
    assert minimap2["path"] is None
    assert minimap2["version"].startswith("Run: ")
    assert "install --locked" in minimap2["version"]
    first_list, retried_list = [
        attempt for attempt in attempts if attempt[0][1] == "list"
    ]
    assert first_list[1] == first
    assert retried_list == (first_list[0], retry)


def test_log_dependency_info(host, caplog):
    samtools = _emit_tool(host, "samtools", stdout="samtools 1.21")
    caplog.set_level(logging.DEBUG)

    dependency_checks.log_dependency_info(["samtools", "bwa"])

    assert f"samtools -> {get_tool_path('samtools')} (samtools 1.21)" in caplog.text
    assert _same_path(get_tool_path("samtools"), samtools)
    assert "bwa -> NOT FOUND" in caplog.text


def test_2644_log_dependency_info_skips_probes_when_debug_disabled(
    host, caplog, monkeypatch
):
    _emit_tool(host, "samtools", stdout="samtools 1.21")
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(
        dependency_checks,
        "get_tool_version",
        lambda tool: pytest.fail(f"Unexpected version probe for {tool}"),
    )

    dependency_checks.log_dependency_info(["samtools", "bwa"])

    assert caplog.text == ""


# `deps check`


def test_deps_check_tool_prints_its_path(host, capsys):
    samtools = _emit_tool(host, "samtools")

    found = api.deps.check(api.DepsCheckParams(tool="samtools"))
    assert _same_path(found.text.removesuffix("\n"), samtools)
    assert _same_path(found.details["path"], samtools)

    with pytest.raises(api.CommandFailed) as error:
        api.deps.check(api.DepsCheckParams(tool="bwa"))
    assert error.value.exit_code == 3
    assert str(error.value).startswith("Tool not found: bwa. Run: ")


def test_deps_check_tool_with_debug_logs_its_path_instead(host, capsys):
    samtools = _emit_tool(host, "samtools")

    parser, _ = build_parser(lazy=True)
    for argv, printed in (([], True), (["--debug"], False)):
        args = parser.parse_args(["deps", "check", "--tool", "samtools", *argv])
        args.func(args)
        out = capsys.readouterr().out.removesuffix("\n")
        assert _same_path(out, samtools) if printed else out == ""


def test_1356_deps_check_and_launch_explain_smart_app_control(host, monkeypatch):
    _mandatory_tools(host, without=("bwa",))
    executable = _emit_tool(host, "bwa")
    real_popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        if _same_path(str(argv[0]), executable):
            error = OSError("localized OS error")
            error.winerror = 4551
            raise error
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    result = api.deps.check(api.DepsCheckParams(), check=False)
    assert result.exit_code == 3
    assert "bwa" in result.error.message and "Smart App Control" in result.error.message
    assert "[blocked]" in next(
        line for line in result.text.splitlines() if "bwa " in line
    )
    row = next(row for row in result.details["mandatory"] if row["name"] == "bwa")
    assert row["path"] is None
    assert executable.lower() in row["version"].lower()
    assert "Smart App Control" in row["version"]
    assert "approved build" in row["version"]

    for run in (
        lambda: run_command([executable]),
        lambda: run_pipeline([[executable]]),
    ):
        with pytest.raises(ToolLaunchError) as failure:
            run()
        assert "Smart App Control" in str(failure.value)
        assert executable.lower() in str(failure.value).lower()


@pytest.mark.parametrize(
    ("tool", "child_name", "diagnostic"),
    [
        ("bwa-mem2", "bwa-mem2.avx512bw.exe", "bwa-mem2: can't start {} (error 4551)"),
        (
            "vep-rs",
            "vep-rs.exe",
            "Error launching '{}': application blocked (os error 4551)",
        ),
    ],
)
def test_1356_version_probe_names_blocked_children_with_apostrophes(
    host, tool, child_name, diagnostic
):
    child = rf"C:\O'Brien Tools\{child_name}"
    _emit_tool(host, tool, stderr=diagnostic.format(child), exit_code=1)

    version = get_tool_version(tool)
    assert version is not None and version.startswith("Error:")
    assert f"blocked {child} (" in version
    assert "WDAC" in version


# The report lists these, but a user can run most commands without them.
OPTIONAL_TOOLS = ("fastqc", "fastp", "curl")


def _mandatory_tools(host: Path, *, without: tuple[str, ...] = ()) -> None:
    for tool in required_dependency_tools():
        if tool not in without + OPTIONAL_TOOLS:
            _emit_tool(host, tool, stdout=f"{tool} 1.21")


def _report(monkeypatch, encoding: str | None) -> tuple[dict[str, str], str | None]:
    """Run `deps check` with stdout in this encoding (None: a StringIO, which
    has none). Returns its rows by tool name, and the error it ends with."""
    stdout = (
        io.StringIO()
        if encoding is None
        else io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    )
    monkeypatch.setattr(sys, "stdout", stdout)
    result = api.deps.check(api.DepsCheckParams(), check=False)
    error = result.error.message if result.error else None
    rows = {line.split()[1]: line for line in result.text.splitlines() if " " in line}
    return rows, error


@pytest.mark.parametrize(
    ("encoding", "found", "warning", "missing"),
    [
        ("utf-8", "✅", "⚠️ ", "❌"),
        (None, "✅", "⚠️ ", "❌"),
        # A Windows console in a legacy code page.
        ("ascii", "OK", "WARN", "MISS"),
    ],
    ids=["utf-8", "no encoding", "ascii"],
)
def test_deps_check_report(host, monkeypatch, encoding, found, warning, missing):
    _mandatory_tools(host, without=("bwa",))
    _emit_tool(host, "fastp", stdout="fastp 0.24.0")

    rows, error = _report(monkeypatch, encoding)

    assert rows["samtools"].startswith(f"{found} ")
    assert rows["samtools"].endswith("[native] (samtools 1.21)")
    assert rows["fastp"].startswith(f"{found} ")
    assert rows["bwa"].startswith(f"{missing} ")
    assert rows["minimap2"].startswith(f"{warning} ")
    for tool in ("bwa", "minimap2"):
        assert "[missing] (Run: " in rows[tool]
        assert rows[tool].endswith("-e default)")
    assert error == (
        "Missing mandatory tool(s): bwa. Install them to ensure full functionality."
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fake tools")
@pytest.mark.parametrize(
    ("machine", "listed"), [("x86_64", False), ("arm64", True)], ids=["intel", "arm"]
)
def test_deps_check_lists_clair3_only_where_it_runs(host, monkeypatch, machine, listed):
    """#640: Bioconda has no Clair3 2.x for Intel macOS and `call small --caller clair3`
    refuses it there, so `deps check` names it unavailable, not an old one on PATH."""
    _mandatory_tools(host)
    _emit_tool(host, "run_clair3.sh", stdout="Clair3 v1.0.10")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: machine)

    rows, _ = _report(monkeypatch, "utf-8")

    assert ("run_clair3.sh" in rows) == listed
    assert ("run_clair3.sh" in rows.get("available", "")) != listed


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fake tools")
@pytest.mark.parametrize(
    ("system", "machine", "listed"),
    [
        ("linux", "x86_64", True),
        ("darwin", "arm64", False),
        ("linux", "aarch64", False),
    ],
    ids=["linux-x86", "apple-silicon", "linux-arm"],
)
def test_deps_check_lists_run_deepvariant_only_where_it_is_used(
    host, monkeypatch, system, machine, listed
):
    """#665: ARM64 hosts, Apple Silicon too, run only the native image, never
    Google's x86-64 run_deepvariant, so `deps check` names it unavailable."""
    _mandatory_tools(host)
    _emit_tool(host, "run_deepvariant", stdout="1.10.0")
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)

    rows, _ = _report(monkeypatch, "utf-8")

    assert ("run_deepvariant" in rows) == listed
    assert ("run_deepvariant" in rows.get("available", "")) != listed


@posix_pixi
@pytest.mark.parametrize(
    ("encoding", "marker"), [("utf-8", "🔵"), ("ascii", "ALT")], ids=["utf-8", "ascii"]
)
def test_deps_check_report_marks_a_tool_from_another_environment(
    host, fake_pixi, monkeypatch, encoding, marker
):
    _mandatory_tools(host)
    prefix = fake_pixi.env("pacbio", locked=("sniffles",))
    _emit_tool(prefix / "bin", "sniffles", stdout="Sniffles2 2.6.3")

    rows, error = _report(monkeypatch, encoding)

    assert rows["sniffles"].startswith(f"{marker} ")
    assert rows["sniffles"].endswith("[pixi alt env: pacbio] (Sniffles2 2.6.3)")
    assert error is None  # every mandatory tool is there


# pixi_tools: telling Pixi commands and paths apart.


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/home/me/.pixi/bin/pixi run -e gatk gatk", True),
        ("pixi.exe run --manifest-path a/pixi.toml -e vep vep", True),
        ("C:/tools/pixi.cmd run -e vep vep", True),
        ("pixi info", False),
        ("/usr/bin/samtools", False),
        ("", False),
        ('pixi run "unbalanced', False),
    ],
)
def test_is_pixi_tool_command(command, expected):
    assert pixi_tools.is_pixi_tool_command(command) is expected


def test_pixi_installed_in_a_folder_with_spaces_is_the_tools_runtime(monkeypatch):
    """A Windows install outside the default folders (here D:\\WGSE App) quotes
    Pixi's path; deps check reported those tools as native, not from Pixi."""
    from wgsextract_cli.core import runtime
    from wgsextract_cli.core.dependencies import get_tool_runtime

    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    command = '"D:/WGSE App/.pixi/bin/pixi.exe" run --no-install -e default samtools'

    assert get_tool_runtime(command) == "pixi"


def test_is_pixi_tool_path_needs_an_active_pixi_env(tmp_path, monkeypatch):
    env = tmp_path / "env"
    (env / "bin").mkdir(parents=True)
    tool = env / "bin" / "samtools"
    # Every PIXI_* variable: tests themselves may run under `pixi run`.
    for name in [n for n in os.environ if n.startswith("PIXI_")] + ["CONDA_PREFIX"]:
        monkeypatch.delenv(name, raising=False)

    assert not pixi_tools.is_pixi_tool_path(str(tool))
    monkeypatch.setenv("CONDA_PREFIX", str(env))
    assert not pixi_tools.is_pixi_tool_path(str(tool))  # a plain conda env
    monkeypatch.setenv("PIXI_PROJECT_ROOT", str(tmp_path))
    assert pixi_tools.is_pixi_tool_path(str(tool))
    assert not pixi_tools.is_pixi_tool_path("/usr/bin/samtools")

    monkeypatch.delenv("CONDA_PREFIX")
    monkeypatch.delenv("PIXI_PROJECT_ROOT")
    monkeypatch.setenv("PIXI_PREFIX", str(env))
    assert pixi_tools.is_pixi_tool_path(str(tool))
