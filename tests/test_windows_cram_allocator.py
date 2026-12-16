"""#1123: exact records and safe fallback for the qualified Windows encoder."""

import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.htslib_helpers import needs_htslib
from tests.test_bam_commands import genome as genome
from tests.test_bam_commands import no_remote_refs as no_remote_refs
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.variant_files import get_file_version

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_SH = shutil.which("sh")

pytestmark = needs_htslib


def _body(output: Path, reference: str) -> str:
    if _pysam is not None:
        prev = _pysam.set_verbosity(0)
        try:
            with _pysam.AlignmentFile(
                str(output), "rc", reference_filename=reference
            ) as alignment:
                return "".join(f"{read.to_string()}\n" for read in alignment)
        finally:
            _pysam.set_verbosity(prev)
    result = run_command(
        ["samtools", "view", "-T", reference, str(output)], capture_output=True
    )
    return str(result.stdout)


@cache
def _samtools_version_banner(real: str, mtime_ns: int, size: int) -> str:
    del mtime_ns, size
    version = subprocess.run(
        [real, "--version"], capture_output=True, text=True, check=True
    )
    return version.stdout


def _fixture_executable(
    directory: Path, name: str, real: str, mode: str, state: Path | None = None
) -> Path:
    # Mismatch the allocator's HTSlib, not the command's minimum samtools version.
    if sys.platform != "win32" and _SH is not None:
        resolved = Path(real).resolve()
        stat = resolved.stat()
        real_banner = _samtools_version_banner(
            str(resolved), stat.st_mtime_ns, stat.st_size
        )
        mismatch_banner = (
            "\n".join(
                "Using htslib 0.1" if line.startswith("Using htslib ") else line
                for line in real_banner.splitlines()
            )
            + "\n"
        )
        quoted_real = shlex.quote(real)
        if state is None:
            banner = mismatch_banner if mode == "mismatch" else real_banner
            stats = (
                ""
                if mode == "missing_stats"
                else "printf 'subproc 0\\nprocess: peak commit: fixture\\n' >&2\n"
            )
            exit_code = 7 if mode == "nonzero" else 0
            script = (
                f"#!{_SH}\n"
                'if [ "$#" -eq 1 ] && [ "$1" = "--version" ]; then\n'
                f"printf '%s' {shlex.quote(banner)}\n"
                f"{stats}"
                f"exit {exit_code}\n"
                "fi\n"
                f'exec {quoted_real} "$@"\n'
                "#"
            )
        else:
            quoted_state = shlex.quote(str(state))
            script = (
                f"#!{_SH}\n"
                'if [ "$#" -eq 1 ] && [ "$1" = "--version" ]; then\n'
                f'_state="$(cat {quoted_state})"\n'
                'case "$_state" in\n'
                '  *\'"mode": "mismatch"\'*|*\'"mode":"mismatch"\'*)'
                f" printf '%s' {shlex.quote(mismatch_banner)} ;;\n"
                f"  *) printf '%s' {shlex.quote(real_banner)} ;;\n"
                "esac\n"
                'case "$_state" in\n'
                '  *\'"mode": "missing_stats"\'*|*\'"mode":"missing_stats"\'*) ;;\n'
                "  *) printf 'subproc 0\\nprocess: peak commit: fixture\\n' >&2 ;;\n"
                "esac\n"
                'case "$_state" in\n'
                '  *\'"mode": "nonzero"\'*|*\'"mode":"nonzero"\'*) exit 7 ;;\n'
                "  *) exit 0 ;;\n"
                "esac\n"
                "fi\n"
                f'exec {quoted_real} "$@"\n'
                "#"
            )
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text(script, encoding="utf-8", newline="\n")
        path.chmod(0o755)
        return path
    source = f"""
import json, os, subprocess, sys
mode = {mode!r}
state = {str(state) if state else None!r}
if state:
    mode = json.load(open(state))["mode"]
if sys.argv[1:] == ["--version"]:
    version = subprocess.run([{real!r}, "--version"], capture_output=True, text=True)
    banner = version.stdout
    if mode == "mismatch":
        banner = "\\n".join(
            "Using htslib 0.1" if line.startswith("Using htslib ") else line
            for line in banner.splitlines()
        ) + "\\n"
    print(banner, end="")
    if mode != "missing_stats":
        print("subproc 0\\nprocess: peak commit: fixture", file=sys.stderr)
    sys.exit(7 if mode == "nonzero" else 0)
os.execv({real!r}, [{real!r}, *sys.argv[1:]])
"""
    return python_tool(directory, name, source)


def _convert(genome: dict[str, Any], directory: Path, mode: str) -> tuple[str, str]:
    result = api.reads.convert(
        api.ReadsConvertParams(
            to="cram",
            input=genome["bam"],
            ref=genome["ref"],
            outdir=directory,
            threads=2,
            cram_version="3.1",
            mimalloc=mode,
        )
    )
    (output,) = directory.glob("*.cram")
    return str(result.metrics["samtools_allocator"]), _body(output, genome["ref"])


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="executable script fixtures; native Windows package tested below",
)
@pytest.mark.parametrize("rejection", ["mismatch", "nonzero", "missing_stats"])
def test_1195_rejected_probe_preserves_system_records(
    genome: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_remote_refs: None,
    rejection: str,
) -> None:
    real = shutil.which("samtools")
    assert real
    directory = tmp_path / "tools"
    directory.mkdir()
    (directory / "samtools").symlink_to(real)
    _fixture_executable(directory, "samtools-mimalloc.exe", real, rejection)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    clear_tool_caches()
    control = _convert(genome, tmp_path / "off", "off")
    rejected = _convert(genome, tmp_path / "auto", "auto")
    assert rejected == control
    assert rejected[0] == "system" and "p0\t" in rejected[1]


@pytest.mark.skipif(
    sys.platform == "win32", reason="executable script replacement fixtures"
)
@pytest.mark.parametrize("changed", ["samtools", "samtools-mimalloc.exe"])
def test_1195_changed_executable_invalidates_activation(
    genome: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_remote_refs: None,
    changed: str,
) -> None:
    real = shutil.which("samtools")
    assert real
    directory = tmp_path / "tools"
    directory.mkdir()
    fixtures = [
        _fixture_executable(directory, name, real, mode)
        for name, mode in (
            ("samtools", "missing_stats"),
            ("samtools-mimalloc.exe", "valid"),
        )
    ]
    replacement = _fixture_executable(
        tmp_path / "replacement", changed, real, "mismatch"
    )
    padded_size = max(
        4096,
        *(len(path.read_bytes()) for path in (*fixtures, replacement)),
    )
    for fixture in fixtures:
        fixture.write_bytes(fixture.read_bytes().ljust(padded_size, b" "))
    replacement.write_bytes(replacement.read_bytes().ljust(padded_size, b" "))
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    clear_tool_caches()
    allocator, body = _convert(genome, tmp_path / "first", "auto")
    assert allocator == "mimalloc"
    previous = (directory / changed).stat()
    assert replacement.stat().st_size == previous.st_size
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    os.replace(replacement, directory / changed)
    allocator, changed_body = _convert(genome, tmp_path / "changed", "auto")
    assert allocator == "system" and changed_body == body


@pytest.mark.skipif(sys.platform == "win32", reason="executable script fixture state")
def test_1195_tool_cache_reset_clears_activation(
    genome: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_remote_refs: None,
) -> None:
    real = shutil.which("samtools")
    assert real
    directory = tmp_path / "tools"
    directory.mkdir()
    (directory / "samtools").symlink_to(real)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"mode": "valid"}), encoding="utf-8")
    _fixture_executable(directory, "samtools-mimalloc.exe", real, "valid", state)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    clear_tool_caches()
    allocator, body = _convert(genome, tmp_path / "first", "auto")
    assert allocator == "mimalloc"
    state.write_text(json.dumps({"mode": "missing_stats"}), encoding="utf-8")
    clear_tool_caches()
    allocator, changed_body = _convert(genome, tmp_path / "reset", "auto")
    assert allocator == "system" and changed_body == body


@pytest.mark.skipif(sys.platform == "win32", reason="Pixi executable script fixture")
def test_1195_pixi_only_samtools_uses_its_companion_without_installing(
    genome: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_remote_refs: None,
    request: pytest.FixtureRequest,
) -> None:
    real = shutil.which("samtools")
    assert real
    pixi: FakePixi = request.getfixturevalue("fake_pixi")
    prefix = pixi.env("default", locked=("samtools",))
    (prefix / "bin/samtools").symlink_to(real)
    _fixture_executable(prefix / "bin", "samtools-mimalloc.exe", real, "valid")
    marker = prefix / "conda-meta/pixi"
    installed = marker.stat().st_mtime_ns
    if _SH is not None:
        # Forward read-only `pixi run --no-install ... samtools` without Python
        # startup while keeping install/mutating pixi subcommands on FakePixi.
        real_pixi = pixi.exe.with_name("pixi-py")
        pixi.exe.rename(real_pixi)
        expected_manifest = str(Path(__file__).resolve().parents[1] / "pixi.toml")
        pixi.exe.write_text(
            f"#!{_SH}\n"
            "_fast_run() {\n"
            '  [ "${1:-}" = "run" ] || return 1\n'
            "  shift\n"
            "  _no_install=0\n"
            "  _env=default\n"
            "  _manifest=\n"
            '  while [ "$#" -gt 0 ]; do\n'
            '    case "$1" in\n'
            "      --no-install) _no_install=1; shift ;;\n"
            '      --manifest-path) [ "$#" -ge 2 ] || return 1; _manifest="$2"; shift 2 ;;\n'
            '      --manifest-path=*) _manifest="${1#*=}"; shift ;;\n'
            '      -e|--environment) [ "$#" -ge 2 ] || return 1; _env="$2"; shift 2 ;;\n'
            '      --environment=*) _env="${1#*=}"; shift ;;\n'
            "      --) shift; break ;;\n"
            "      --*) shift ;;\n"
            "      *) break ;;\n"
            "    esac\n"
            "  done\n"
            f'  if [ -n "$_manifest" ] && [ "$_manifest" != {shlex.quote(expected_manifest)} ]; then\n'
            "    return 1\n"
            "  fi\n"
            f'  if [ "$_no_install" = 1 ] && [ "$_env" = "default" ] && '
            f'[ "${{1:-}}" = "samtools" ] && [ -f {shlex.quote(str(marker))} ]; then\n'
            "    shift\n"
            f'    exec {shlex.quote(str(prefix / "bin/samtools"))} "$@"\n'
            "  fi\n"
            "  return 1\n"
            "}\n"
            '_fast_run "$@"\n'
            f'exec {shlex.quote(str(real_pixi))} "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        pixi.exe.chmod(0o755)
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    clear_tool_caches()
    control = _convert(genome, tmp_path / "off", "off")
    allocator, body = _convert(genome, tmp_path / "auto", "auto")
    assert allocator == "mimalloc" and body == control[1]
    assert marker.stat().st_mtime_ns == installed


def test_1123_unusable_windows_cram_allocator_keeps_exact_records(
    genome: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_remote_refs: None,
) -> None:
    real = shutil.which("samtools")
    assert real
    tools = tmp_path / "tools"
    tools.mkdir()
    primary = tools / ("samtools.exe" if sys.platform == "win32" else "samtools")
    if sys.platform == "win32":
        shutil.copy2(real, primary)
    else:
        primary.symlink_to(real)
    (tools / "samtools-mimalloc.exe").write_bytes(b"not an executable")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    clear_tool_caches()
    bodies = []
    for allocator in ("off", "auto"):
        directory = tmp_path / allocator
        result = api.reads.convert(
            api.ReadsConvertParams(
                to="cram",
                input=genome["bam"],
                ref=genome["ref"],
                outdir=directory,
                threads=2,
                cram_version="3.1",
                mimalloc=allocator,
            )
        )
        assert result.metrics["samtools_allocator"] == "system"
        (output,) = directory.glob("*.cram")
        bodies.append(_body(output, genome["ref"]))
    assert bodies[0] == bodies[1] and "p0\t" in bodies[0]
    clear_tool_caches()


def test_1123_compatibility_cram_retains_system_allocator(
    genome: dict[str, Any], tmp_path: Path, no_remote_refs: None
) -> None:
    result = api.reads.convert(
        api.ReadsConvertParams(
            to="cram",
            input=genome["bam"],
            ref=genome["ref"],
            outdir=tmp_path,
            threads=2,
            mimalloc="auto",
        )
    )
    (output,) = tmp_path.glob("*.cram")
    assert get_file_version(str(output)).startswith("CRAM version 3.0")
    assert result.metrics["samtools_allocator"] == "system"
    assert "p0\t" in _body(output, genome["ref"])


@pytest.mark.skipif(
    sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"},
    reason="qualified native Windows x64 allocator package",
)
def test_1123_native_windows_cram_allocator_preserves_all_records(
    genome: dict[str, Any], tmp_path: Path, no_remote_refs: None
) -> None:
    primary = shutil.which("samtools")
    assert primary and Path(primary).with_name("samtools-mimalloc.exe").is_file()
    bodies = []
    for allocator in ("off", "auto"):
        directory = tmp_path / allocator
        result = api.reads.convert(
            api.ReadsConvertParams(
                to="cram",
                input=genome["bam"],
                ref=genome["ref"],
                outdir=directory,
                threads=2,
                cram_version="3.1",
                mimalloc=allocator,
            )
        )
        assert result.metrics["samtools_allocator"] == (
            "mimalloc" if allocator == "auto" else "system"
        )
        (output,) = directory.glob("*.cram")
        bodies.append(_body(output, genome["ref"]))
    assert bodies[0] == bodies[1] and "p0\t" in bodies[0]
