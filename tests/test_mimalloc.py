"""#646: bcftools SNP and indel calling run bcftools with wgse-mimalloc on Apple Silicon."""

import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.test_contig_calling import multicontig_sample  # noqa: F401 (fixture)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.mimalloc import LIBRARY
from wgsextract_cli.core.utils import run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

Sample = tuple[str, str]
_SAMTOOLS_LOCK = threading.Lock()


def _resolve_cacheable(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved(
    exe: str, expected: Path | None, *, path_env: str | None = None
) -> bool:
    if expected is None:
        return False
    try:
        has_sep = (
            os.sep in exe or "/" in exe or (os.altsep is not None and os.altsep in exe)
        )
        candidate = exe if has_sep else shutil.which(exe, path=path_env)
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _run_pysam_samtools_query(
    cmd: list[str], expected_samtools: Path | None, *, path_env: str | None = None
) -> tuple[int, str, str] | None:
    if (
        _pysam is None
        or len(cmd) < 3
        or not _matches_resolved(cmd[0], expected_samtools, path_env=path_env)
    ):
        return None
    args = cmd[1:]
    if args[0] == "view" and args[1] == "-H":
        ref: str | None = None
        if len(args) == 3:
            target = args[2]
        elif len(args) == 5 and args[2] == "-T":
            ref, target = args[3], args[4]
        else:
            return None
        if target == "-" or not Path(target).is_file():
            return None
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                kwargs: dict[str, Any] = {"check_sq": False}
                if ref is not None and mode == "rc":
                    kwargs["reference_filename"] = ref
                with _pysam.AlignmentFile(target, mode, **kwargs) as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    if args[0] == "idxstats" and (
        len(args) == 2 or (len(args) == 4 and args[1] == "-@")
    ):
        target = args[-1]
        if (
            target == "-"
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or not (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            return None
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.AlignmentFile(target, "rb") as af:
                    lines = [
                        f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                        for s in af.get_index_statistics()
                    ]
                    lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_mimalloc_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accelerate read-only htslib metadata queries while keeping all real bcftools calls."""
    if _pysam is None:
        return
    real_pr_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _safe_pr_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if (getattr(p, "pid", 0) or 0) > 0]
        if real:
            real_pr_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if (getattr(p, "pid", 0) or 0) > 0]
        if real:
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_pr_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)

    expected_samtools = _resolve_cacheable("samtools")
    expected_bcftools = _resolve_cacheable("bcftools")
    expected_tabix = _resolve_cacheable("tabix")
    prev_spawn = process_registry.ProcessRegistry.spawn
    if expected_bcftools is not None or expected_tabix is not None:
        install_fast_htslib_queries(monkeypatch)
        htslib_spawn = process_registry.ProcessRegistry.spawn
    else:
        htslib_spawn = prev_spawn

    def _safe_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        if len(cmd_list) < 2 or cmd_list[1:] == ["--version"]:
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        env = kwargs.get("env")
        if env is not None and (
            not os.path.isabs(cmd_list[0])
            or (isinstance(env, Mapping) and "DYLD_INSERT_LIBRARIES" in env)
        ):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        path_env = env.get("PATH") if isinstance(env, Mapping) else None
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if same_cwd and stdin in (None, subprocess.DEVNULL):
            result = _run_pysam_samtools_query(
                cmd_list, expected_samtools, path_env=path_env
            )
            if result is not None:
                code, stdout_text, stderr_text = result
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target, stdout_text, text=text, fallback_stream=None
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target, stderr_text, text=text, fallback_stream=None
                )
                return _CompletedProcess(
                    cmd_list,
                    code,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
        if htslib_spawn is not prev_spawn and (
            _matches_resolved(cmd_list[0], expected_bcftools, path_env=path_env)
            or _matches_resolved(cmd_list[0], expected_tabix, path_env=path_env)
        ):
            if len(cmd_list) == 5 and cmd_list[1:4] == ["view", "-h", "--no-version"]:
                cmd = [cmd_list[0], "view", "--no-version", "-h", cmd_list[4]]
            return htslib_spawn(self, name, cmd, factory=factory, **kwargs)
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)


def _call(
    sample: Sample, outdir: Path, kind: str, mimalloc: str
) -> tuple[str, dict[str, object]]:
    bam, ref = sample
    params = api.CallSmallParams(
        variants=kind,
        input=Path(bam), ref=Path(ref), outdir=outdir, threads=3,
        ploidy="GRCh38", mimalloc=mimalloc,
    )  # fmt: skip
    result = api.call.small(params)
    vcf = outdir / f"{Path(bam).stem}_{kind}.vcf.gz"
    if _pysam is not None:
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(str(vcf)) as vf:
                    body = "".join(str(record) for record in vf)
            finally:
                _pysam.set_verbosity(prev)
        return body, result.metrics
    body_result = run_command(["bcftools", "view", "-H", str(vcf)], capture_output=True)
    return body_result.stdout, result.metrics


def _apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")


def _installed_library() -> Path | None:
    bcftools = shutil.which("bcftools")
    library = Path(bcftools).parent.parent / LIBRARY if bcftools else None
    return library if library and library.is_file() else None


@needs_htslib
def test_off_calls_with_the_system_allocator(
    multicontig_sample: Sample,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _apple_silicon(monkeypatch)
    caplog.set_level(logging.INFO)
    body, metrics = _call(multicontig_sample, tmp_path, "snp", "off")
    assert "chr20\t" in body
    assert metrics["bcftools_allocator"] == "system"
    assert "mimalloc off" in caplog.text


@needs_htslib
@pytest.mark.skipif(
    sys.platform == "win32", reason="the env/bin symlink needs a Unix bcftools"
)
def test_a_library_bcftools_cannot_load_falls_back_with_the_same_records(
    multicontig_sample: Sample,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A wgse-mimalloc that bcftools doesn't load (protected binary, broken
    file) must not break calling: bcftools runs with the system allocator."""
    real = shutil.which("bcftools")
    assert real
    env = tmp_path / "env"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "bcftools").symlink_to(real)
    library = env / LIBRARY
    library.parent.mkdir(parents=True)
    library.write_bytes(b"not a Mach-O library")
    monkeypatch.setenv("PATH", f"{env / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")
    clear_tool_caches()
    _apple_silicon(monkeypatch)
    caplog.set_level(logging.INFO)

    off, _ = _call(multicontig_sample, tmp_path / "off", "indel", "off")
    auto, metrics = _call(multicontig_sample, tmp_path / "auto", "indel", "auto")
    assert auto == off and "chr20\t" in auto
    assert metrics["bcftools_allocator"] == "system"
    assert f"didn't load {library}" in caplog.text
    clear_tool_caches()


@needs_htslib
@pytest.mark.skipif(
    not (platform.system() == "Darwin" and platform.machine() == "arm64")
    or _installed_library() is None,
    reason="wgse-mimalloc is installed only on macOS arm64",
)
@pytest.mark.parametrize("kind", ["snp", "indel"])
def test_mimalloc_calls_the_same_records(
    multicontig_sample: Sample,  # noqa: F811
    tmp_path: Path,
    kind: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    system, _ = _call(multicontig_sample, tmp_path / "system", kind, "off")
    mimalloc, metrics = _call(multicontig_sample, tmp_path / "mimalloc", kind, "auto")
    assert metrics["bcftools_allocator"] == "mimalloc"
    assert f"use mimalloc ({_installed_library()})" in caplog.text
    assert mimalloc == system and "chr20\t" in system
