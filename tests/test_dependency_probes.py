"""Version probes, dependency verification and the `tools check` report, run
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
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fake_tool_launchers import (
    HOST_IS_WINDOWS_ARM64,
    prepare_tool_launcher,
    python_tool,
)
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser
from wgsextract_cli import api
from wgsextract_cli.core import (
    dependency_checks,
    pixi_tools,
    process_registry,
    windows_arm64,
)
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.dependency_checks import (
    bcftools_at_least,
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
    # These fixtures exercise probe parsing, not native ARM64 qualification.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)


@pytest.mark.parametrize(
    ("banner", "minimum", "supported"),
    [
        (None, (1, 25), False),
        ("bcftools development build", (1, 25), False),
        ("bcftools 1.3", (1, 25), False),
        ("bcftools 1.24.99", (1, 25), False),
        ("bcftools 1.25.1", (1, 25), True),
        ("bcftools 1.25-rc1", (1, 25), True),
        ("bcftools 1.19", (1, 19), True),
    ],
)
def test_bcftools_at_least(
    monkeypatch: pytest.MonkeyPatch,
    banner: str | None,
    minimum: tuple[int, int],
    supported: bool,
) -> None:
    monkeypatch.setattr(dependency_checks, "get_tool_version", lambda _tool: banner)
    assert bcftools_at_least(*minimum) is supported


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
    """Write a fast POSIX shell stand-in executable."""
    prepare_tool_launcher(host, name)
    path = host / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _echo_tool(
    host: Path,
    name: str,
    *,
    out: tuple[str, ...] = (),
    err: tuple[str, ...] = (),
    code: int = 0,
) -> str:
    """A lightweight stand-in tool printing fixed stdout/stderr lines and exiting."""
    if sys.platform != "win32":
        lines = [f"printf '%s\\n' {shlex.quote(line)}" for line in out]
        lines.extend(f"printf '%s\\n' {shlex.quote(line)} >&2" for line in err)
        if code:
            lines.append(f"exit {code}")
        return _sh_tool(host, name, "\n".join(lines))
    if (
        not HOST_IS_WINDOWS_ARM64
        and not err
        and code == 0
        and len(out) == 1
        and out[0].isascii()
        and out[0].strip().lower() not in {"", "on", "off"}
        and not any(char in out[0] for char in '&|<>^()%!"\r\n')
    ):
        prepare_tool_launcher(host, name)
        launcher = host / f"{name}.cmd"
        launcher.write_bytes(f"@echo {out[0]}\r\n".encode("ascii"))
        return str(launcher)
    body_lines = [f"print({line!r})" for line in out]
    body_lines.extend(f"err({line!r})" for line in err)
    if code:
        body_lines.append(f"sys.exit({code})")
    return _tool(host, name, "; ".join(body_lines))


_POSIX_SLEEP = shutil.which("sleep") if sys.platform != "win32" else None


def _sleep_tool(host: Path, name: str) -> str:
    """A stand-in tool that blocks until killed."""
    if _POSIX_SLEEP is not None:
        return _sh_tool(host, name, f"exec {shlex.quote(_POSIX_SLEEP)} 60")
    return _tool(host, name, "time.sleep(60)")


def _crash_tool(host: Path, name: str, sig: str) -> str:
    """A stand-in tool that terminates with a crash signal or NTSTATUS."""
    if sys.platform != "win32":
        return _sh_tool(host, name, f"ulimit -c 0\nkill -{sig.removeprefix('SIG')} $$")
    return _tool(host, name, f"crash({sig!r})")


def _same_path(a: str | None, b: str) -> bool:
    return a is not None and os.path.normcase(a) == os.path.normcase(b)


def _runs(log: Path) -> int:
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


def _logging_runs(log: Path) -> str:
    """Tool body: record each start in log."""
    return f"open({str(log)!r}, 'a').write('run\\n')\n"


def _expire_captures(capture, blocked, *timeouts):
    attempts = []
    short_limit = 0.05 if sys.platform != "win32" else 0.25

    def run(command, *, timeout, **kwargs):
        attempts.append((list(command), timeout))
        if timeout in timeouts:
            # Keep real polling and cleanup without waiting out the full budget.
            return capture([str(blocked), *command[1:]], timeout=short_limit, **kwargs)
        return capture(command, timeout=timeout, **kwargs)

    return run, attempts


# Version probes.


@pytest.mark.parametrize(
    ("tool", "body", "sh_body", "expected"),
    [
        (
            "bcftools",
            'print("bcftools 1.21"); print("Using htslib 1.21")',
            "printf '%s\\n' 'bcftools 1.21' 'Using htslib 1.21'",
            "bcftools 1.21",
        ),
        # bwa has no --version: it prints its usage and fails, bare or not.
        (
            "bwa",
            'err("Program: bwa (alignment)"); err("Version: 0.7.18-r1243"); sys.exit(1)',
            "printf '%s\\n' 'Program: bwa (alignment)' 'Version: 0.7.18-r1243' >&2; exit 1",
            "Version: 0.7.18-r1243",
        ),
        # bwa-mem2 prints its usage for --version; `version` prints the version.
        (
            "bwa-mem2",
            'if args != ["version"]: print("Usage: bwa-mem2 <command>"); sys.exit(1)\n'
            'err("Launching executable bwa-mem2.avx2"); print("2.3")',
            'if [ "$#" -ne 1 ] || [ "$1" != "version" ]; then '
            "printf '%s\\n' 'Usage: bwa-mem2 <command>'; exit 1; fi\n"
            "printf '%s\\n' 'Launching executable bwa-mem2.avx2' >&2\n"
            "printf '%s\\n' '2.3'",
            "2.3",
        ),
        (
            "delly",
            'print("DEBUG: probing"); print("Delly version: v1.2.6")',
            "printf '%s\\n' 'DEBUG: probing' 'Delly version: v1.2.6'",
            "Delly version: v1.2.6",
        ),
        (
            "vep",
            "if args: sys.exit(2)\n"
            'print("#----#"); print("Versions:"); print("  ensembl-vep : 113.0")',
            'if [ "$#" -gt 0 ]; then exit 2; fi\n'
            "printf '%s\\n' '#----#' 'Versions:' '  ensembl-vep : 113.0'",
            "ensembl-vep : 113.0",
        ),
        ("sniffles", "sys.exit(1)", "exit 1", "Unknown"),
        (
            "pbsv",
            'if args: sys.exit(2)\nprint("Usage: pbsv <tool>"); print("Tools: discover call")',
            'if [ "$#" -gt 0 ]; then exit 2; fi\n'
            "printf '%s\\n' 'Usage: pbsv <tool>' 'Tools: discover call'",
            "Unknown",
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


# Fleet captures and documented formats retain their provenance in the fixture.
_BANNER_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "tool_version_banners.json").read_text()
)


@pytest.mark.parametrize(
    "case",
    _BANNER_CASES,
    ids=[f"{case['tool']}-{i}" for i, case in enumerate(_BANNER_CASES)],
)
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_2969_catalogue_version_banners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: dict[str, str], stream: str
) -> None:
    tool = case["tool"]
    banner = "\n".join(case["output"].splitlines()) + "\n"

    def capture(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        stdout = banner if stream == "stdout" else ""
        stderr = banner if stream == "stderr" else ""
        return subprocess.CompletedProcess(command, 0, stdout, stderr)

    monkeypatch.setattr(process_registry, "run_captured_pipes", capture)
    monkeypatch.setattr(
        dependency_checks, "get_tool_path", lambda name: str(tmp_path / name)
    )
    monkeypatch.setattr(dependency_checks, "tool_unsupported_reason", lambda name: None)

    assert get_tool_version(tool) == case["expected"], case["source"]


@pytest.mark.parametrize("tool", ["samtools", "fastp"])
def test_2969_unknown_version_is_not_a_manifest_version(host, tool):
    from wgsextract_cli.core.tool_versions import tool_version

    _echo_tool(host, tool, out=("Preparing cache",))

    assert tool_version(tool) is None


def test_2969_unknown_version_is_hidden_in_text_but_available_in_json(
    host,
    _shared_mandatory_bin,
    reuse_tool_versions,
):
    _mandatory_tools(host, without=("samtools",), shared_bin=_shared_mandatory_bin)
    _echo_tool(host, "samtools", out=("Preparing cache",))
    _echo_tool(host, "fastp", out=("Preparing cache",))

    result = api.tools.list(api.ToolsListParams())

    assert "(Unknown)" not in result.text
    for name in ("samtools", "fastp"):
        row = next(row for row in result.details["tools"] if row["name"] == name)
        assert row["version"] == "Unknown"
        assert row["status"] == "installed"
        assert row["path"]


@pytest.mark.parametrize(
    "banner, expected", [("vep 0.5.0", "0.5.0"), ("vep 0.6.0", "0.6.0")]
)
def test_2969_journal_version_tracks_vep_not_its_dependency(host, banner, expected):
    from wgsextract_cli.core.tool_versions import tool_version

    _echo_tool(host, "vep-rs", out=("libfoo 2.3", banner))

    assert tool_version("vep-rs") == expected


def test_2969_unknown_version_does_not_add_probes(host, tmp_path):
    log = tmp_path / "probe-runs.log"
    _tool(host, "spectre", _logging_runs(log) + 'err("Preparing cache")')

    assert get_tool_version("spectre") == "Unknown"
    assert get_tool_version("spectre") == "Unknown"
    assert _runs(log) == 1


def test_version_probe_without_the_tool(host):
    assert get_tool_version("samtools") is None


@posix_only
def test_a_loader_abort_is_a_crash(host):
    _echo_tool(
        host,
        "samtools",
        err=("dyld[1]: Library not loaded: @rpath/libhts.3.dylib",),
        code=134,
    )

    # macOS' loader aborts the process: SIGABRT, reported as a crash.
    assert get_tool_version("samtools") == "Error: samtools crashed (SIGABRT)"


@pytest.mark.parametrize(
    ("body", "sh_body", "crashed"),
    [
        pytest.param(
            "os.kill(os.getpid(), signal.SIGABRT)",
            "ulimit -c 0\nkill -ABRT $$",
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
            "ulimit -c 0\nkill -SEGV $$",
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
    _echo_tool(host, "samtools", out=("samtools 1.21",), code=code)

    version = get_tool_version("samtools")

    assert version is not None and "crashed" not in version


def test_version_probe_reports_a_missing_library(host):
    _echo_tool(
        host,
        "samtools",
        err=("dyld[1]: Library not loaded: @rpath/libhts.3.dylib",),
        code=1,
    )

    assert get_tool_version("samtools") == (
        "Error: dyld[1]: Library not loaded: @rpath/libhts.3.dylib"
    )


def test_version_probe_reports_a_missing_shared_library_on_linux(host):
    _echo_tool(
        host,
        "samtools",
        err=(
            "samtools: error while loading shared libraries: libhts.so.3: "
            "cannot open shared object file: No such file or directory",
        ),
        code=127,
    )

    version = get_tool_version("samtools")

    assert version is not None and version.startswith("Error: samtools: error while")


def test_a_wrapper_whose_target_is_not_found_is_an_error(host):
    _echo_tool(
        host,
        "tabix",
        err=("/env/bin/tabix: 2: exec: tabix.real: not found",),
        code=127,
    )

    assert get_tool_version("tabix") == (
        "Error: /env/bin/tabix: 2: exec: tabix.real: not found"
    )


def test_not_found_in_help_text_is_no_error(host):
    _echo_tool(
        host,
        "fastp",
        out=("usage: fastp", "  exits 3 if the adapter is not found"),
        code=1,
    )

    assert get_tool_version("fastp") == "Unknown"


def test_a_timed_out_probe_is_retried_with_a_longer_limit(host, monkeypatch):
    samtools = _echo_tool(host, "samtools", out=("samtools 1.21",))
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
    _echo_tool(host, "samtools", out=("samtools 1.21",))
    assert get_tool_version("samtools") == "samtools 1.21"


@posix_only
def test_a_probe_gives_the_tool_no_input(host, monkeypatch):
    """A tool that reads its input must not wait on the user's terminal: here,
    a pipe that never closes."""
    _sh_tool(
        host,
        "samtools",
        "while IFS= read -r _; do :; done\nprintf '%s\\n' 'samtools 1.21'",
    )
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
    _echo_tool(prefix / "bin", "sniffles", out=("Sniffles2 2.6.3",))

    assert get_tool_version("sniffles") == "Sniffles2 2.6.3"


@posix_pixi
@pytest.mark.parametrize("change", ["uninstalled", "unreadable pixi info"])
def test_a_probe_never_installs_an_environment(host, fake_pixi, tmp_path, change):
    """An environment can go after the tool was found: the probe reports it,
    and the command that installs it, without running the tool (which
    `pixi run` would install the environment for)."""
    log = tmp_path / "runs.log"
    prefix = fake_pixi.env("pacbio", locked=("sniffles",))
    python_tool(prefix / "bin", "sniffles", _logging_runs(log) + 'print("2.6.3")')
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
    _echo_tool(prefix / "bin", "sniffles", out=("Sniffles2 2.6.3",))
    assert get_tool_version("sniffles") == "Sniffles2 2.6.3"

    fake_pixi.uninstall("pacbio")
    _echo_tool(prefix / "bin", "sniffles", out=("Sniffles2 2.7.0",))
    fake_pixi.install("pacbio")

    assert get_tool_version("sniffles") == "Sniffles2 2.7.0"


def test_1723_parallel_probes_preserve_order_and_scoped_config(host, tmp_path):
    marker = tmp_path / "granite-started"
    _tool(
        host,
        "samtools",
        f"""
for _ in range(2000):
    if os.path.isfile({str(marker)!r}):
        break
    time.sleep(0.005)
else:
    sys.exit(127)
print("samtools 1.21")
""",
    )
    if sys.platform != "win32":
        granite = _sh_tool(
            tmp_path / "configured",
            "granite",
            f": > {shlex.quote(str(marker))}\nprintf '%s\\n' 'granite (0.5.0)'",
        )
    else:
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
    _echo_tool(
        host,
        "samtools",
        out=("Program: samtools", "Version: 0.1.19-44428cd"),
        code=1,
    )
    _echo_tool(host, "bcftools", out=("bcftools 1.21",))

    verify_dependencies(["bcftools"])
    with pytest.raises(WGSExtractError, match=r"samtools version Version: 0\.1\.19"):
        verify_dependencies(["samtools", "bcftools"])


@pytest.mark.parametrize("version, accepted", [("1.9", False), ("1.10", True)])
def test_verify_requires_a_samtools_with_write_index(host, version, accepted):
    """#545 review: align writes its index with samtools 1.10's --write-index."""
    _echo_tool(host, "samtools", out=(f"samtools {version}",))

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
    samtools = _echo_tool(host, "samtools", out=("samtools 1.21",))
    _crash_tool(host, "bcftools", "SIGSEGV")
    _echo_tool(host, "sniffles", out=("Sniffles2 2.6.3",))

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
    _echo_tool(prefix / "bin", "wgse-deepvariant", out=("deepvariant 0.2.0",))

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
    dropped minimap2's install hint from `tools check`; it is retried."""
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
    samtools = _echo_tool(host, "samtools", out=("samtools 1.21",))
    caplog.set_level(logging.DEBUG)

    dependency_checks.log_dependency_info(["samtools", "bwa"])

    assert f"samtools -> {get_tool_path('samtools')} (samtools 1.21)" in caplog.text
    assert _same_path(get_tool_path("samtools"), samtools)
    assert "bwa -> NOT FOUND" in caplog.text


def test_2644_log_dependency_info_skips_probes_when_debug_disabled(
    host, caplog, monkeypatch
):
    _echo_tool(host, "samtools", out=("samtools 1.21",))
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(
        dependency_checks,
        "get_tool_version",
        lambda tool: pytest.fail(f"Unexpected version probe for {tool}"),
    )

    dependency_checks.log_dependency_info(["samtools", "bwa"])

    assert caplog.text == ""


# `tools check`


def test_deps_check_tool_prints_its_path(host, capsys):
    samtools = _echo_tool(host, "samtools")

    found = api.tools.check(api.ToolsCheckParams(tool="samtools"))
    assert _same_path(found.text.removesuffix("\n"), samtools)
    assert _same_path(found.details["path"], samtools)

    with pytest.raises(api.CommandFailed) as error:
        api.tools.check(api.ToolsCheckParams(tool="bwa"))
    assert error.value.exit_code == 3
    assert str(error.value).startswith("Tool not found: bwa. Run: ")


def test_deps_check_tool_with_debug_logs_its_path_instead(host, capsys):
    samtools = _echo_tool(host, "samtools")

    parser, _ = cached_lazy_parser()
    for argv, printed in (([], True), (["--debug"], False)):
        args = parser.parse_args(["tools", "check", "--tool", "samtools", *argv])
        args.func(args)
        out = capsys.readouterr().out.removesuffix("\n")
        assert _same_path(out, samtools) if printed else out == ""


def test_1356_deps_check_and_launch_explain_smart_app_control(host, monkeypatch):
    _mandatory_tools(host, without=("bwa",))
    executable = _echo_tool(host, "bwa")
    real_popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        if _same_path(str(argv[0]), executable):
            error = OSError("localized OS error")
            error.winerror = 4551
            raise error
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    result = api.tools.check(api.ToolsCheckParams(), check=False)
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
    _echo_tool(host, tool, err=(diagnostic.format(child),), code=1)

    version = get_tool_version(tool)
    assert version is not None and version.startswith("Error:")
    assert f"blocked {child} (" in version
    assert "WDAC" in version


# The report lists these, but a user can run most commands without them.
OPTIONAL_TOOLS = ("fastqc", "fastp", "curl")


@pytest.fixture(scope="module")
def _shared_mandatory_bin(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    bindir = tmp_path_factory.mktemp("mandatory-tools")
    created: list[Path] = []
    for tool in required_dependency_tools():
        if tool not in OPTIONAL_TOOLS:
            path = Path(_echo_tool(bindir, tool, out=(f"{tool} 1.21",)))
            if sys.platform != "win32":
                path.chmod(0o555)
            created.append(path)
    try:
        yield bindir
    finally:
        if sys.platform != "win32":
            for path in created:
                if path.exists():
                    path.chmod(0o755)


def _mandatory_tools(
    host: Path,
    *,
    without: tuple[str, ...] = (),
    shared_bin: Path | None = None,
) -> None:
    for tool in required_dependency_tools():
        if tool not in without + OPTIONAL_TOOLS:
            if shared_bin is not None and sys.platform != "win32":
                os.symlink(shared_bin / tool, host / tool)
            else:
                _echo_tool(host, tool, out=(f"{tool} 1.21",))


def _report(monkeypatch, encoding: str | None) -> tuple[dict[str, str], str | None]:
    """Run `tools check` with stdout in this encoding (None: a StringIO, which
    has none). Returns its rows by tool name, and the error it ends with."""
    stdout = (
        io.StringIO()
        if encoding is None
        else io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    )
    monkeypatch.setattr(sys, "stdout", stdout)
    result = api.tools.check(api.ToolsCheckParams(), check=False)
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
def test_deps_check_report(
    host,
    monkeypatch,
    _shared_mandatory_bin,
    reuse_tool_versions,
    encoding,
    found,
    warning,
    missing,
):
    _mandatory_tools(host, without=("bwa",), shared_bin=_shared_mandatory_bin)
    _echo_tool(host, "fastp", out=("fastp 0.24.0",))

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
def test_deps_check_lists_clair3_only_where_it_runs(
    host, monkeypatch, _shared_mandatory_bin, reuse_tool_versions, machine, listed
):
    """#640: Bioconda has no Clair3 2.x for Intel macOS and `call small --caller clair3`
    refuses it there, so `tools check` names it unavailable, not an old one on PATH."""
    _mandatory_tools(host, shared_bin=_shared_mandatory_bin)
    _echo_tool(host, "run_clair3.sh", out=("Clair3 v1.0.10",))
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
    host,
    monkeypatch,
    _shared_mandatory_bin,
    reuse_tool_versions,
    system,
    machine,
    listed,
):
    """#665: ARM64 hosts, Apple Silicon too, run only the native image, never
    Google's x86-64 run_deepvariant, so `tools check` names it unavailable."""
    _mandatory_tools(host, shared_bin=_shared_mandatory_bin)
    _echo_tool(host, "run_deepvariant", out=("1.10.0",))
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
    host,
    fake_pixi,
    monkeypatch,
    _shared_mandatory_bin,
    reuse_tool_versions,
    encoding,
    marker,
):
    _mandatory_tools(host, shared_bin=_shared_mandatory_bin)
    prefix = fake_pixi.env("pacbio", locked=("sniffles",))
    _echo_tool(prefix / "bin", "sniffles", out=("Sniffles2 2.6.3",))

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
    Pixi's path; tools check reported those tools as native, not from Pixi."""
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


def test_cli8_persistent_version_cache_reuses_probe_and_invalidates_on_change(
    host, tmp_path
):
    log = tmp_path / "probe-runs.log"
    python_tool(
        host,
        "samtools",
        _logging_runs(log) + 'print("samtools 1.24")\n',
    )
    assert get_tool_version("samtools") == "samtools 1.24"
    assert _runs(log) == 1

    # Simulate a fresh process: empty in-memory cache, persistent disk cache intact.
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.24"
    assert _runs(log) == 1

    # Replacing the binary changes its file stamp and forces a fresh probe.
    python_tool(
        host,
        "samtools",
        _logging_runs(log) + 'print("samtools 1.25")\n',
    )
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.25"
    assert _runs(log) == 2


def test_3104_version_cache_stays_with_the_install(host, tmp_path, monkeypatch):
    """Uninstalling removes the install's state folder but not ~/.cache, so a
    cache there outlived the install."""
    from wgsextract_cli.core.last_run import state_directory

    cache_home = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    python_tool(host, "samtools", 'print("samtools 1.24")\n')

    assert get_tool_version("samtools") == "samtools 1.24"

    assert not cache_home.exists()
    # The desktop app's Windows uninstaller recognizes the file by this schema.
    saved = json.loads((state_directory() / "tool-versions.json").read_bytes())
    assert saved["schema"] == "wgsextract.tool-versions/1"


def test_3104_probe_leaves_the_shared_old_version_cache_alone(
    host, tmp_path, monkeypatch
):
    """Installs with the same lock shared one file in ~/.cache in 0.18.0 and
    0.18.1, so no install may delete it for the others."""
    from wgsextract_cli.core.last_run import state_directory

    cache_home = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    prefix = tmp_path / "install" / "envs" / "default"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    shared = cache_home / "wgsextract" / "tool-versions" / "0123456789abcdef.json"
    shared.parent.mkdir(parents=True)
    entries = {
        name: {"fp": [str(folder / "bin" / "samtools"), [1], None], "version": "1.23"}
        for name, folder in (("ours", prefix), ("theirs", tmp_path / "other"))
    }
    saved = json.dumps({"schema": 5, "entries": entries})
    shared.write_text(saved, encoding="utf-8")
    python_tool(host, "samtools", 'print("samtools 1.24")\n')

    assert get_tool_version("samtools") == "samtools 1.24"

    assert (state_directory() / "tool-versions.json").is_file()
    assert shared.read_text(encoding="utf-8") == saved


def test_3104_environment_update_probes_an_unchanged_tool_again(
    host, tmp_path, monkeypatch
):
    """An update can change a tool's libraries, and so what it reports, without
    changing its executable."""
    prefix = tmp_path / "env"
    marker = prefix / "conda-meta" / "pixi"
    marker.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(prefix))

    def lock(value: str) -> None:
        info = {"environment_name": "default", "environment_lock_file_hash": value}
        marker.write_text(json.dumps(info), encoding="utf-8")
        clear_tool_caches()

    library = tmp_path / "htslib-version"
    log = tmp_path / "probe-runs.log"
    body = f'print("samtools 1.24, htslib " + open({str(library)!r}).read())\n'
    python_tool(host, "samtools", _logging_runs(log) + body)

    library.write_text("1.24", encoding="utf-8")
    lock("before")
    assert get_tool_version("samtools") == "samtools 1.24, htslib 1.24"
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.24, htslib 1.24"
    assert _runs(log) == 1

    library.write_text("1.25", encoding="utf-8")
    lock("after")
    assert get_tool_version("samtools") == "samtools 1.24, htslib 1.25"
    assert _runs(log) == 2


@posix_pixi
def test_cli8_persistent_version_cache_invalidates_on_default_pixi_env_tool_update(
    fake_pixi, tmp_path, monkeypatch
):
    """Updating a tool in `pixi run -e default` invalidates the persisted
    version cache even when the `pixi` binary itself is unchanged, and missing
    install markers bypass persistence instead of serving stale cached results."""
    for name in (
        "PIXI_ENVIRONMENT_NAME",
        "PIXI_PREFIX",
        "PIXI_PROJECT_ROOT",
        "CONDA_PREFIX",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "host-python"))

    default_prefix = fake_pixi.env("default", locked=("samtools",))
    log = tmp_path / "default-probe-runs.log"
    python_tool(
        default_prefix / "bin",
        "samtools",
        _logging_runs(log) + 'print("samtools 1.24")\n',
    )
    resolved = get_tool_path("samtools")
    assert resolved is not None and "-e default" in resolved

    assert get_tool_version("samtools") == "samtools 1.24"
    assert _runs(log) == 1

    # Fresh process with unchanged default env reuses the persisted cache.
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.24"
    assert _runs(log) == 1

    # Updating the tool binary inside the `default` env invalidates the cache.
    python_tool(
        default_prefix / "bin",
        "samtools",
        _logging_runs(log) + 'print("samtools 1.25")\n',
    )
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.25"
    assert _runs(log) == 2

    # When the env installation cannot be fingerprinted (`pixi info` unreadable),
    # persistence is bypassed so fresh processes re-probe instead of serving
    # or storing an unfingerprinted wrapper entry.
    monkeypatch.setattr(dependency_checks, "get_tool_path", lambda _t: resolved)
    fake_pixi.set(info_stdout="unreadable")
    pixi_tools.clear_pixi_caches()
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.25"
    assert _runs(log) == 3
    clear_tool_caches()
    assert get_tool_version("samtools") == "samtools 1.25"
    assert _runs(log) == 4


def test_2969_debug_dependency_info_hides_unknown(host, caplog):
    executable = _echo_tool(host, "fastp", out=("Preparing cache",))
    with caplog.at_level(logging.DEBUG):
        dependency_checks.log_dependency_info(["fastp"])
    # Windows resolves PATHEXT's .CMD spelling on a case-insensitive filesystem.
    resolved = shutil.which("fastp")
    assert resolved is not None and Path(resolved) == Path(executable)
    assert f"Dependency: fastp -> {resolved} (version not reported)" in caplog.messages


def test_2969_fastvep_gate_explains_unreported_version(host):
    from wgsextract_cli.core.acmg_data import fastvep_version

    _echo_tool(host, "fastvep", out=("Preparing cache",))
    with pytest.raises(WGSExtractError) as error:
        fastvep_version()
    assert str(error.value) == (
        "fastVEP 0.5 is needed (found: version not reported); its "
        "classifier and messages are what WGS Extract was validated with."
    )


@pytest.mark.parametrize("unknown", ["bonefish", "samtools"])
def test_2969_bonefish_gate_explains_unreported_version(host, unknown):
    from wgsextract_cli.commands.alignment.bonefish import verify_bonefish
    from wgsextract_cli.core.dependency_checks import INSTALL_HINTS
    from wgsextract_cli.core.utils import UsageError

    for tool, version in (("bonefish", "0.5.2"), ("samtools", "1.25")):
        _echo_tool(
            host,
            tool,
            out=("Preparing cache" if tool == unknown else f"{tool} {version}",),
        )
    with pytest.raises(UsageError) as error:
        verify_bonefish()
    expected = (
        "bonefish 0.5.2 or later is required to preserve modification tags "
        "on full-length records (found version not reported). "
        + INSTALL_HINTS["bonefish"]
        if unknown == "bonefish"
        else "bonefish requires samtools 1.13 or later to read tagged FASTQ. "
        "Update the samtools on PATH (found version not reported)."
    )
    assert str(error.value) == expected


@pytest.mark.parametrize(
    "banner", ["requires Python > 3.8", "version %PATH%", "tool & echo extra", "on", ""]
)
def test_echo_tool_preserves_literal_banner(host, tmp_path, banner):
    """Version banners are data, not cmd.exe redirections or echo switches."""
    executable = _echo_tool(host, "banner", out=(banner,))
    result = subprocess.run(
        [executable],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    assert result.stdout == banner + "\n"
    assert not result.stderr


def test_echo_tool_replaces_sleeping_launcher(host: Path):
    sleeper = Path(_sleep_tool(host, "samtools"))
    launchers = {host / ("samtools" + suffix) for suffix in ("", ".cmd", ".exe")}
    for stale in launchers - {sleeper}:
        stale.write_bytes(b"stale launcher")
    replacement = Path(_echo_tool(host, "samtools", out=("samtools 1.21",)))
    assert {path for path in launchers if path.exists()} == {replacement}
    resolved = shutil.which("samtools")
    assert resolved is not None and Path(resolved) == replacement
    assert (
        subprocess.check_output([resolved, "--version"], text=True, timeout=10)
        == "samtools 1.21\n"
    )
