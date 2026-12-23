"""Focused native aligners minimap2 regressions."""

import hashlib
import json
import os
import shlex
import shutil
import tempfile
from argparse import Namespace
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from tests.fake_tool_launchers import (
    HOST_IS_WINDOWS,
    expose_tool_fakes,
    only_tools,
    python_tool,
)
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.session_probe_cache import install_session_probe_cache
from tests.test_alignment_commands import _samtools, _short_reads
from tests.test_native_aligners import (
    GIB,
    _align,
    _align_single,
    _install_build,
    _linux,
    _minimap2_cuda,
    _native,
)
from tests.test_native_aligners import (
    apple_silicon as apple_silicon,
)
from tests.test_native_aligners import (
    bwa_bin as bwa_bin,
)
from tests.test_native_aligners import (
    glibc_2_44 as glibc_2_44,
)
from tests.test_native_aligners import (
    linux as linux,
)
from tests.test_native_aligners import (
    linux_x86_64 as linux_x86_64,
)
from tests.test_native_aligners import (
    mem3_bin as mem3_bin,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.commands.alignment import backends, common, preparation
from wgsextract_cli.core import native_aligners, progress, utils, windows_arm64
from wgsextract_cli.core.alignment.memory import (
    estimate_mapping_memory,
)
from wgsextract_cli.core.alignment.samtools_commands import sort_memory
from wgsextract_cli.core.file_lock import build_lock

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_UPSTREAM_SINGLE_MEM: dict[tuple[str, ...], str] = {}


@pytest.fixture(autouse=True)
def _fast_minimap2_hooks(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # Heartbeat stall detection is tested in test_progress.py; skip per-poll
    # /proc tree scans in these aligner-selection regressions.
    monkeypatch.setattr(progress, "process_cpu_seconds", lambda *_pids: None)
    monkeypatch.setattr(utils, "process_cpu_seconds", lambda *_pids: None)
    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture(scope="module")
def _short_reads_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build deterministic short-read template once inside session basetemp."""
    if not shutil.which("minimap2") or not shutil.which("samtools"):
        pytest.skip("minimap2/samtools missing")
    cache_root = shared_basetemp_cache(tmp_path_factory, "minimap2-short-reads")
    template = cache_root / "template"
    marker = cache_root / "template.complete"
    if not marker.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(marker) + ".lock"):
            if not marker.is_file():
                staging = cache_root / f"staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                _short_reads(staging)
                if template.exists():
                    shutil.rmtree(template)
                staging.replace(template)
                marker.write_text("ok\n", encoding="utf-8")
    return template


def _copy_short_reads(work: Path, template: Path) -> Namespace:
    """Give each test private writable FASTA/FASTQ copies strictly inside ``work``."""
    ref_dir = work / "ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref = ref_dir / "ref.fa"
    r1 = work / "reads_R1.fq"
    r2 = work / "reads_R2.fq"
    shutil.copy2(template / "ref" / "ref.fa", ref)
    shutil.copy2(template / "ref" / "ref.fa.fai", ref_dir / "ref.fa.fai")
    shutil.copy2(template / "reads_R1.fq", r1)
    shutil.copy2(template / "reads_R2.fq", r2)
    return Namespace(ref=str(ref), r1=str(r1), r2=str(r2))


@pytest.fixture(scope="module")
def _upstream_single_records(
    tmp_path_factory: pytest.TempPathFactory, _short_reads_template: Path
):
    """Build each upstream single-end ``minimap2 --native-aligners off`` SAM baseline once."""
    root = tmp_path_factory.mktemp("minimap2-upstream")
    shared = shared_basetemp_cache(tmp_path_factory, "minimap2-upstream")

    def get(*options: str) -> str:
        key = tuple(options)
        if key in _UPSTREAM_SINGLE_MEM:
            return _UPSTREAM_SINGLE_MEM[key]
        digest = hashlib.sha256(
            json.dumps(list(key), separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
        record_file = shared / f"single-{digest}.sam"
        if record_file.is_file():
            records = record_file.read_text(encoding="utf-8")
            _UPSTREAM_SINGLE_MEM[key] = records
            return records
        shared.mkdir(parents=True, exist_ok=True)
        with build_lock(str(record_file) + ".lock"):
            if record_file.is_file():
                records = record_file.read_text(encoding="utf-8")
                _UPSTREAM_SINGLE_MEM[key] = records
                return records
            slot = root / digest
            reads = _copy_short_reads(slot, _short_reads_template)
            memory = psutil.virtual_memory()._replace(
                total=64 * GIB, available=64 * GIB
            )
            resolve = common.get_tool_path

            def no_samblaster(tool: str) -> str | None:
                return None if tool == "samblaster" else resolve(tool)

            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(psutil, "virtual_memory", lambda: memory)
                mp.setattr(common, "get_tool_path", no_samblaster)
                mp.setattr(preparation, "get_tool_path", no_samblaster)
                bam, _ = _align_single(
                    reads, slot / "off", *options, "--native-aligners", "off"
                )
            records = _samtools("view", bam)
            fd, tmp_name = tempfile.mkstemp(dir=shared, prefix=f".{record_file.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(records)
                os.replace(tmp_name, record_file)
            except BaseException:
                with suppress(OSError):
                    os.unlink(tmp_name)
                raise
            _UPSTREAM_SINGLE_MEM[key] = records
            return records

    return get


@pytest.mark.usefixtures("apple_silicon")
def test_auto_aligns_long_reads_with_wgse_minimap2(
    tmp_path, request, _short_reads_template
):
    bindir = only_tools(request, "minimap2", "samtools")
    reads = _copy_short_reads(tmp_path, _short_reads_template)
    _install_build(bindir, "minimap2")

    native_bam, native = _align(reads, tmp_path / "auto", "--aligner", "minimap2")
    upstream_bam, upstream = _align(
        reads, tmp_path / "off", "--aligner", "minimap2", "--native-aligners", "off"
    )

    assert _samtools("view", native_bam) == _samtools("view", upstream_bam)
    assert native.metrics["aligner"] == "minimap2"
    assert _native(native) == {
        "native_aligner": "wgse-minimap2",
        "native_aligner_version": "0.1.0",
        "native_aligner_source": "path",
        "native_aligner_backend": "cpu",
    }
    assert native.provenance.tools["wgse-minimap2"] == "0.1.0"
    assert _native(upstream) == {}


@pytest.mark.parametrize(
    ("machine", "version", "options", "backend"),
    [
        ("x86_64", "0.4.0", ("--platform", "ont"), "cuda"),
        ("x86_64", "0.4.0", ("--platform", "hifi"), "cuda"),
        # Before 0.4.0 wgse-minimap2 had no --backend.
        ("x86_64", "0.3.0", ("--platform", "ont"), "cpu"),
        # wgse-minimap2 is built for Linux x86-64 only.
        ("aarch64", "0.4.0", ("--platform", "ont"), None),
    ],
)
def test_linux_long_reads_run_wgse_minimap2_on_cuda(
    tmp_path,
    request,
    monkeypatch,
    ram,
    _short_reads_template,
    _upstream_single_records,
    machine,
    version,
    options,
    backend,
):
    _linux(monkeypatch, machine)
    ram(64 * GIB)
    bindir = only_tools(request, "minimap2", "samtools")
    reads = _copy_short_reads(tmp_path, _short_reads_template)
    _install_build(bindir, "minimap2", _minimap2_cuda(version))

    bam, result = _align_single(reads, tmp_path / "auto", *options)

    if backend is None:
        assert _native(result) == {}
    else:
        assert result.metrics["native_aligner"] == "wgse-minimap2"
        assert result.metrics["native_aligner_backend"] == backend
    assert _samtools("view", bam) == _upstream_single_records(*options)
    assert not result.warnings


@pytest.mark.usefixtures("linux_x86_64")
def test_linux_short_reads_keep_wgse_minimap2_on_the_cpu(
    tmp_path, request, _short_reads_template
):
    # sr's gap fills stay on the CPU even with --cuda, so no GPU is set up.
    bindir = only_tools(request, "minimap2", "samtools")
    reads = _copy_short_reads(tmp_path, _short_reads_template)
    _install_build(bindir, "minimap2", _minimap2_cuda())

    bam, result = _align(reads, tmp_path / "out", "--aligner", "minimap2")

    assert result.metrics["native_aligner"] == "wgse-minimap2"
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert _samtools("view", "-c", bam) != "0\n"


@pytest.mark.usefixtures("linux_x86_64")
def test_linux_wgse_minimap2_without_ram_for_its_gpu_runs_on_the_cpu(
    tmp_path, request, ram, _short_reads_template
):
    bindir = only_tools(request, "minimap2", "samtools")
    reads = _copy_short_reads(tmp_path, _short_reads_template)
    _install_build(bindir, "minimap2", _minimap2_cuda())

    size = Path(reads.r1).stat().st_size

    def needed(gpu_bytes):
        return estimate_mapping_memory(
            reads.ref,
            "minimap2",
            threads="2",
            # #781: the sort gets no more than these reads fill.
            memory=sort_memory("2", "1G", input_bytes=size),
            samblaster=False,
            platform="ont",
            read_length=100,
            preset="map-ont",
            input_bytes=size,
            gpu_bytes=gpu_bytes,
        ).total

    # #752 review: just the CPU backend's estimate, which the GPU backend's
    # (with its RAM's headroom too) exceeds.
    ram(64 * GIB, needed(0))

    bam, result = _align_single(reads, tmp_path / "out", "--platform", "ont")

    assert result.metrics["native_aligner"] == "wgse-minimap2"
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert _samtools("view", "-c", bam) != "0\n"


@pytest.mark.usefixtures("linux_x86_64")
def test_linux_wgse_minimap2_keeps_its_gpu_when_busy_at_the_first_probe(
    tmp_path, request, _short_reads_template
):
    # #752 review: capabilities are asked once per process, and a GPU busy then
    # reports cuda_available false; --backend auto checks it as each run starts.
    bindir = only_tools(request, "minimap2", "samtools")
    reads = _copy_short_reads(tmp_path, _short_reads_template)
    _install_build(bindir, "minimap2", _minimap2_cuda(cuda_available=False))

    _, result = _align_single(reads, tmp_path / "out", "--platform", "hifi")

    assert result.metrics["native_aligner_backend"] == "cuda"


@pytest.mark.parametrize(
    ("installed", "cuda_available", "commit_gib", "options", "backend"),
    [
        (True, True, 64, (), "cuda"),
        (True, False, 64, (), "cpu"),
        (True, True, 64, ("--no-prefer-native-gpu",), "cpu"),
        (True, True, 1, ("--prefer-native-gpu",), "cpu"),
        (False, False, 64, (), None),
    ],
)
def test_issue1121_windows_long_reads_select_cuda_or_fall_back(
    tmp_path,
    request,
    monkeypatch,
    ram,
    _short_reads_template,
    _upstream_single_records,
    installed,
    cuda_available,
    commit_gib,
    options,
    backend,
):
    monkeypatch.setattr(
        native_aligners,
        "platform",
        SimpleNamespace(system=lambda: "Windows", machine=lambda: "AMD64"),
    )
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)
    monkeypatch.setattr(backends, "windows_available_commit", lambda: commit_gib * GIB)
    ram(64 * GIB)
    bindir = only_tools(request, "minimap2", "samtools", copy_on_windows=True)
    minimap2 = shutil.which("minimap2")
    assert minimap2 is not None
    reads = _copy_short_reads(tmp_path, _short_reads_template)
    if installed:
        # Stand in for a CUDA-capable executable, but map with real minimap2.
        capability_file = tmp_path / "capabilities.json"
        capability_file.write_text(
            _minimap2_cuda("0.4.1", cuda_available), encoding="utf-8"
        )
        if not HOST_IS_WINDOWS:
            wrapper = bindir / "wgse-minimap2"
            wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "${1-}" = "capabilities" ]; then\n'
                f'  while IFS= read -r line || [ -n "$line" ]; do printf \'%s\\n\' "$line"; done < {shlex.quote(str(capability_file))}\n'
                "  exit 0\n"
                "fi\n"
                'if [ "${1-}" = "--backend" ] && [ "${2-}" = "auto" ]; then\n'
                "  shift 2\n"
                "fi\n"
                f'exec {shlex.quote(minimap2)} "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
        else:
            python_tool(
                bindir,
                "wgse-minimap2",
                f"""
import subprocess, sys
from pathlib import Path
args = sys.argv[1:]
if args[:1] == ["capabilities"]:
    sys.stdout.write(Path({str(capability_file)!r}).read_text())
    sys.exit(0)
if args[:2] == ["--backend", "auto"]:
    args = args[2:]
sys.exit(subprocess.run([{minimap2!r}, *args]).returncode)
""",
            )
        expose_tool_fakes(monkeypatch, bindir, "wgse-minimap2")

    bam, result = _align_single(reads, tmp_path / "auto", "--platform", "ont", *options)
    upstream_records = _upstream_single_records("--platform", "ont")

    assert result.metrics.get("native_aligner_backend") == backend
    assert _samtools("view", bam) == upstream_records
    assert not result.warnings
    if installed and not cuda_available:
        # A long-lived CLI/API process can recover when another job frees VRAM.
        capability_file.write_text(_minimap2_cuda("0.4.1"), encoding="utf-8")
        retry_bam, retry = _align_single(
            reads, tmp_path / "gpu-now-available", "--platform", "ont"
        )
        assert retry.metrics["native_aligner_backend"] == "cuda"
        assert _samtools("view", retry_bam) == upstream_records
