"""Focused native aligners gpu memory regressions."""

import json
import os
import shlex
import shutil
from argparse import Namespace
from pathlib import Path

import psutil
import pytest

from tests.alignment_test_helpers import _old_alignment
from tests.fake_tool_launchers import HOST_IS_WINDOWS, python_tool
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.htslib_helpers import needs_tools, write_fasta
from tests.test_alignment_commands import _samtools
from tests.test_native_aligners import (
    GIB,
    _align,
    _copy_bam,
    _copy_reference_index,
    _cuda_capabilities,
    _install_build,
    _mapper,
    _native,
    _needed,
    _prepared_short_reads,
    _run_realign,
    _short_reads_genome,
    _sort_memory,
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
from wgsextract_cli.commands.alignment import common, preparation, short_reads
from wgsextract_cli.commands.realignment import (
    mapping as realignment_mapping,
)
from wgsextract_cli.commands.realignment import (
    resources as realignment_resources,
)
from wgsextract_cli.core import config, native_aligners, windows_arm64
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.alignment.memory import (
    WindowsCommitLimits,
    bwa_gpu_memory,
    estimate_mapping_memory,
)
from wgsextract_cli.core.bwa_mem2 import INDEX_SUFFIXES
from wgsextract_cli.core.config import settings

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)


_GENOME_SIZED_MATE_BYTES = 14_000_000


def _genome_sized_reads(tmp_path, monkeypatch):
    """Short reads whose per-mate reported input byte size fills 2 threads' 1G
    sorts without forcing bwa to discard 28 MB of synthetic FASTQ comments."""
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    read_paths = {reads.r1, reads.r2}
    real_size = preparation.regular_files_bytes

    def sized(paths):
        items = list(paths)
        if not any(str(path) in read_paths for path in items):
            return real_size(items)
        total = 0
        for path in items:
            if str(path) in read_paths:
                if not Path(path).is_file():
                    return None
                total += _GENOME_SIZED_MATE_BYTES
            else:
                size = real_size([path])
                if size is None:
                    return None
                total += size
        return total

    for mod in (preparation, realignment_mapping, realignment_resources):
        monkeypatch.setattr(mod, "regular_files_bytes", sized)
    return reads


@pytest.fixture(scope="module")
def _bwa_baselines(tmp_path_factory):
    """Build each upstream ``--native-aligners off`` baseline once per module."""
    root = tmp_path_factory.mktemp("gpu-memory-baselines")
    cache: dict[bool, Namespace] = {}

    def get(*, without_samblaster: bool = False) -> Namespace:
        if without_samblaster in cache:
            return cache[without_samblaster]
        slot = root / f"sb{int(not without_samblaster)}"
        reads = _prepared_short_reads(slot, index_bwa=True)
        memory = psutil.virtual_memory()._replace(total=64 * GIB, available=64 * GIB)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(psutil, "virtual_memory", lambda: memory)
            if without_samblaster:
                resolve = common.get_tool_path

                def no_samblaster(tool):
                    return None if tool == "samblaster" else resolve(tool)

                mp.setattr(common, "get_tool_path", no_samblaster)
                mp.setattr(preparation, "get_tool_path", no_samblaster)
            bam, _ = _align(
                reads, slot / "off", "--native-aligners", "off", memory="256M"
            )
        entry = Namespace(bam=bam, records=_samtools("view", bam))
        cache[without_samblaster] = entry
        return entry

    return get


def test_issue1403_clearing_gpu_preference_restores_unset_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("prefer_native_gpu = false\n", encoding="utf-8")
    with config.scoped_config(path):
        assert config.typed_settings().prefer_native_gpu is False

        config.save_config({"prefer_native_gpu": None})

        assert "prefer_native_gpu" not in config.load_config()
        assert config.typed_settings().prefer_native_gpu is None


def _windows_bwa_candidate(tmp_path, capabilities):
    real = shutil.which("bwa")
    assert real is not None
    bindir = tmp_path / "custom aligner"
    if not HOST_IS_WINDOWS:
        bindir.mkdir(parents=True, exist_ok=True)
        path = bindir / "custom-bwa"
        path.write_text(
            "#!/bin/sh\n"
            'if [ "${1-}" = "capabilities" ]; then\n'
            f"  printf '%s' {shlex.quote(capabilities)}\n"
            "  exit 0\n"
            "fi\n"
            'if [ "${1-}" = "--backend" ]; then\n'
            "  shift 2\n"
            "fi\n"
            f'exec {shlex.quote(real)} "$@"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path
    return python_tool(
        bindir,
        "custom-bwa",
        f"""\
import subprocess, sys
args = sys.argv[1:]
if args[:1] == ["capabilities"]:
    sys.stdout.write({capabilities!r})
    sys.exit(0)
if args[:1] == ["--backend"]:
    args = args[2:]
sys.exit(subprocess.call([{real!r}, *args]))
""",
    )


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    ("mode", "backend", "reason"),
    [
        ("missing", None, None),
        ("unusable", None, None),
        ("cpu", "cpu", None),
        ("cuda-auto", "cuda", None),
        ("cuda", "cuda", None),
        ("cuda-config", "cuda", None),
        ("cpu-config", "cpu", None),
        ("gpu-overrides-config", "cuda", None),
        ("cuda-config-disabled", "cpu", None),
        ("low-ram", "cpu", "memory_budget_cpu"),
        ("low-commit", "cpu", "windows_commit_budget_cpu"),
        ("low-ram-preferred", "cpu", "memory_budget_cpu"),
        ("low-commit-preferred", "cpu", "windows_commit_budget_cpu"),
        ("unknown-commit", "cpu", "windows_commit_unavailable_cpu"),
        ("commit-stepdown", "cuda", "windows_commit_budget_low_sort"),
        ("ram-and-commit-same-step", "cuda", "memory_budget_cuda_low_sort"),
        ("commit-steps-past-ram", "cuda", "windows_commit_budget_low_sort"),
    ],
)
def test_issue1403_windows_automatic_cuda_requires_memory_preflight(
    tmp_path, monkeypatch, ram, caplog, _bwa_baselines, mode, backend, reason
):
    """#1403: automatic Windows CUDA still requires the RAM and commit checks."""
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Windows", machine=lambda: "AMD64"),
    )
    ram(11 * GIB // 2 if mode.startswith("low-ram") else 64 * GIB)
    caplog.set_level("INFO")
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    ram_budget = (_needed(reads, "1G") + _needed(reads, "768M")) // 2
    if mode in {"ram-and-commit-same-step", "commit-steps-past-ram"}:
        ram(2 * GIB + ram_budget)
    candidate = tmp_path / "missing" / "wgse-bwa.exe"
    if mode != "missing":
        capabilities = (
            "not JSON"
            if mode == "unusable"
            else _cuda_capabilities("bwa", cuda_available=mode != "cpu")
        )
        candidate = _windows_bwa_candidate(tmp_path, capabilities)
    monkeypatch.setitem(settings, "wgse_bwa_path", str(candidate))
    commit = {
        "low-commit": 4 * GIB,
        "low-commit-preferred": 4 * GIB,
        "unknown-commit": None,
        "commit-stepdown": 23 * GIB // 4,
        "ram-and-commit-same-step": 23 * GIB // 4,
        "commit-steps-past-ram": 21 * GIB // 4,
    }
    monkeypatch.setattr(
        short_reads,
        "windows_commit_limits",
        lambda: WindowsCommitLimits(commit.get(mode, 32 * GIB)),
    )
    # Exercise the real samtools pipeline in a deployment without optional samblaster.
    resolve = common.get_tool_path

    def without_samblaster(tool):
        return None if tool == "samblaster" else resolve(tool)

    monkeypatch.setattr(common, "get_tool_path", without_samblaster)
    monkeypatch.setattr(preparation, "get_tool_path", without_samblaster)
    monkeypatch.delitem(settings, "prefer_native_gpu", raising=False)
    if mode in {"cuda-config", "cuda-config-disabled"}:
        monkeypatch.setitem(settings, "prefer_native_gpu", True)
    elif mode in {"cpu-config", "gpu-overrides-config"}:
        monkeypatch.setitem(settings, "prefer_native_gpu", False)
    options = (
        ["--prefer-native-gpu"]
        if mode in {"cuda", "gpu-overrides-config"} or mode.endswith("-preferred")
        else ["--no-prefer-native-gpu"]
        if mode == "cuda-config-disabled"
        else []
    )
    sort_memory = (
        "1G"
        if mode
        in {"commit-stepdown", "ram-and-commit-same-step", "commit-steps-past-ram"}
        else "256M"
    )
    bam, result = _align(reads, tmp_path / "out", *options, memory=sort_memory)
    upstream = _bwa_baselines(without_samblaster=True)

    assert _samtools("view", bam) == upstream.records
    assert result.metrics.get("native_aligner_backend") == backend
    assert result.metrics.get("native_aligner_backend_reason") == reason
    assert ("native_aligner_unusable" in {w.code for w in result.warnings}) == (
        mode in {"missing", "unusable"}
    )
    if mode == "low-commit":
        assert "Windows commit" in caplog.text
    if mode in {"commit-stepdown", "ram-and-commit-same-step"}:
        assert result.metrics["native_aligner_sort_memory_actual"] == "768M"
    if mode == "ram-and-commit-same-step":
        assert result.metrics["native_aligner_memory_budget_bytes"] == ram_budget
    if mode == "commit-steps-past-ram":
        assert result.metrics["native_aligner_sort_memory_actual"] == "512M"
        assert result.metrics["native_aligner_memory_budget_bytes"] == commit[mode]


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    ("streaming", "cuda", "hardware_supported"),
    [
        (False, True, True),
        (True, True, True),
        (False, False, False),
        (False, False, True),
    ],
    ids=["fastq", "bam", "cpu-only", "cuda-unavailable"],
)
def test_issue1403_realign_respects_windows_cuda_policy_on_resume(
    tmp_path, monkeypatch, ram, _bwa_baselines, streaming, cuda, hardware_supported
):
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Windows", machine=lambda: "AMD64"),
    )
    monkeypatch.setattr(
        short_reads, "windows_commit_limits", lambda: WindowsCommitLimits(32 * GIB)
    )
    capabilities = json.loads(_cuda_capabilities("bwa", cuda_available=cuda))
    capabilities["cuda_hardware_supported"] = hardware_supported
    candidate = _windows_bwa_candidate(tmp_path, json.dumps(capabilities))
    monkeypatch.setitem(settings, "wgse_bwa_path", str(candidate))
    monkeypatch.delitem(settings, "prefer_native_gpu", raising=False)
    ram(64 * GIB)
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    source = _copy_bam(_bwa_baselines().bam, tmp_path / "off")
    out = tmp_path / "out"
    options = {"threads": 2, "memory": "256M"}
    if not streaming:
        options.update(r1=reads.r1, r2=reads.r2)

    first = _run_realign(source, reads.ref, out, prefer_native_gpu=False, **options)
    (bam,) = out.glob("*_aligned.bam")
    assert first.metrics["native_aligner_backend"] == "cpu"
    control = _samtools("view", str(bam))

    automatic = _run_realign(source, reads.ref, out, **options)
    assert automatic.metrics["native_aligner_backend"] == ("cuda" if cuda else "cpu")
    assert automatic.details is not None
    (align_step,) = [
        step for step in automatic.details["steps"] if step["step"] == "align"
    ]
    assert align_step["action"] == ("run" if cuda else "skip")
    assert _samtools("view", str(bam)) == control
    forced_cpu = _run_realign(
        source, reads.ref, out, prefer_native_gpu=False, **options
    )
    assert forced_cpu.metrics["native_aligner_backend"] == "cpu"
    assert _samtools("view", str(bam)) == control


@needs_tools("bwa", "samtools")
def test_issue1403_windows_realign_dry_run_leaves_reference_unchanged(
    tmp_path, monkeypatch, ram, _bwa_baselines
):
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Windows", machine=lambda: "AMD64"),
    )
    monkeypatch.delitem(settings, "prefer_native_gpu", raising=False)
    ram(64 * GIB)
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    source = _copy_bam(_bwa_baselines().bam, tmp_path / "off")
    reference = tmp_path / "target"
    reference.mkdir()
    fasta = reference / "ref.fa"
    shutil.copyfile(reads.ref, fasta)
    for suffix in INDEX_SUFFIXES:
        (reference / f"ref.fa{suffix}").write_bytes(b"fake bwa-mem2 index")
    fake_bin = tmp_path / "bin"
    python_tool(fake_bin, "bwa-mem2", "raise SystemExit(0)\n")
    monkeypatch.setenv("PATH", str(fake_bin), prepend=os.pathsep)
    original = sorted(reference.iterdir())

    _run_realign(
        source, str(fasta), tmp_path / "out", dry_run=True, native_aligners="off"
    )

    assert sorted(reference.iterdir()) == original


@pytest.mark.usefixtures("apple_silicon")
def test_a_mac_short_of_ram_for_metal_sorts_in_less_memory(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines
):
    # #480: a 16 GB Mac. Sorting with less memory leaves the output unchanged;
    # the batch size (-K) never changes.
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    upstream = _bwa_baselines(without_samblaster=True)
    ram(2 * GIB + (_needed(reads, "1G") + _needed(reads, "768M")) // 2)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa --backend auto mem -K 100000000 ")
    assert _sort_memory(bam) == "768M"
    assert _samtools("view", bam) == upstream.records
    assert result.metrics["native_aligner_backend"] == "metal"


@pytest.mark.usefixtures("apple_silicon")
def test_a_mac_too_small_for_metal_runs_wgse_bwa_on_the_cpu(
    tmp_path, bwa_bin, ram, monkeypatch
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    ram(2 * GIB + _needed(reads, "256M") - GIB // 4)

    bam, result = _align(reads, tmp_path / "out", memory="256M")

    assert _mapper(bam).startswith("wgse-bwa mem -K 100000000 ")
    assert _sort_memory(bam) == "256M"
    assert result.metrics["native_aligner_backend"] == "cpu"


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(("requested", "expected"), [("auto", "2G"), ("512M", "512M")])
def test_staged_metal_auto_memory_uses_the_default_chunk_budget(
    tmp_path, bwa_bin, ram, monkeypatch, explicit, requested, expected
):
    _install_build(bwa_bin, "bwa")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nA\n", encoding="ascii")
    (tmp_path / "ref.fa.fai").write_text(
        "chr1\t3099922541\t6\t60\t61\n", encoding="ascii"
    )
    ram(13 * GIB)  # 11 GiB after headroom: direct Metal won't fit, staged will.
    monkeypatch.setitem(settings, "memory_limit", None if explicit else requested)
    job = common.AlignJob(
        aligner="bwa", threads=2, memory=requested, memory_explicit=explicit
    )
    command, sorting = short_reads.short_read_command(
        job,
        str(ref),
        threads="2",
        memory="512M",
        samblaster=True,
        reads=200_000_000,
        read_length=150,
    )
    assert command.staged and command.backend == "metal"
    assert sorting == expected


@pytest.mark.usefixtures("apple_silicon")
def test_issue747_gpu_does_not_inherit_an_over_budget_cpu_floor(
    tmp_path, bwa_bin, ram, caplog, monkeypatch, _bwa_baselines
):
    caplog.set_level("INFO")
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    upstream = _bwa_baselines(without_samblaster=True)
    budget = _needed(reads, "256M") - GIB // 4
    ram(2 * GIB + budget)

    bam, result = _align(reads, tmp_path / "out")

    assert _sort_memory(bam) == "256M"
    assert _samtools("view", bam) == upstream.records
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert result.metrics["native_aligner_backend_reason"] == "memory_budget_cpu"
    assert result.metrics["native_aligner_memory_estimate_bytes"] > budget
    assert result.metrics["native_aligner_memory_budget_bytes"] == budget
    assert result.metrics["native_aligner_sort_memory_requested"] == "1G"
    assert result.metrics["native_aligner_sort_memory_actual"] == "256M"
    assert any(
        "on the CPU" in message and "memory budget" in message
        for message in caplog.messages
    )
    assert "--prefer-native-gpu" in caplog.text


@pytest.mark.parametrize("host", ["apple_silicon", "linux_x86_64"])
def test_issue747_large_ram_host_keeps_gpu_when_momentary_available_is_low(
    tmp_path, bwa_bin, ram, monkeypatch, request, host
):
    request.getfixturevalue(host)
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    capabilities = _cuda_capabilities("bwa") if host == "linux_x86_64" else None
    _install_build(bwa_bin, "bwa", capabilities)
    ram(64 * GIB, available=GIB)

    bam, result = _align(reads, tmp_path / "out")

    assert result.metrics["native_aligner_backend"] == (
        "cuda" if host == "linux_x86_64" else "metal"
    )
    assert _sort_memory(bam) == "1G"


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("preference", ["flag", "config", "config_disabled_by_flag"])
def test_issue747_speed_opt_in_preserves_gpu_and_explicit_sort_memory(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines, preference
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    control = _bwa_baselines(without_samblaster=True)
    cpu = _needed(reads, "384M") - bwa_gpu_memory(reads.ref, 2 * 140)
    ram(2 * GIB + cpu - GIB // 4)
    options = ["--prefer-native-gpu"] if preference == "flag" else []
    if preference != "flag":
        monkeypatch.setitem(settings, "prefer_native_gpu", True)
    if preference == "config_disabled_by_flag":
        options = ["--no-prefer-native-gpu"]

    bam, result = _align(reads, tmp_path / "out", *options, memory="384M")

    gpu = preference != "config_disabled_by_flag"
    assert result.metrics["native_aligner_backend"] == ("metal" if gpu else "cpu")
    assert _sort_memory(bam) == ("384M" if gpu else "256M")
    assert result.metrics["native_aligner_backend_reason"] == (
        "prefer_gpu" if gpu else "memory_budget_cpu"
    )
    assert _samtools("view", bam) == control.records


@pytest.mark.usefixtures("apple_silicon")
def test_issue747_resume_preserves_fallback_explanation_and_speed_opt_in_reruns(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    source = _copy_bam(
        _bwa_baselines(without_samblaster=True).bam,
        tmp_path / "off",
    )
    ram(2 * GIB + _needed(reads, "256M") - GIB // 4)
    out = tmp_path / "out"

    def run(**options):
        return _run_realign(
            source, reads.ref, out, r1=reads.r1, r2=reads.r2,
            memory="1G", threads=2, no_preflight=True, **options,
        )  # fmt: skip

    first = run()
    (bam,) = out.glob("*_aligned.bam")
    written = bam.stat().st_mtime_ns
    resumed = run()
    assert bam.stat().st_mtime_ns == written
    assert _native(resumed) == _native(first)
    assert resumed.metrics["native_aligner_backend_reason"] == "memory_budget_cpu"
    assert (
        resumed.metrics["native_aligner_memory_estimate_bytes"]
        > (resumed.metrics["native_aligner_memory_budget_bytes"])
    )
    assert resumed.metrics["native_aligner_sort_memory_actual"] == _sort_memory(
        str(bam)
    )
    control = _samtools("view", str(bam))

    preferred = run(prefer_native_gpu=True)
    assert bam.stat().st_mtime_ns != written
    assert preferred.metrics["native_aligner_backend"] == "metal"
    assert preferred.metrics["native_aligner_sort_memory_actual"] == _sort_memory(
        str(bam)
    )
    assert _samtools("view", str(bam)) == control


@pytest.mark.usefixtures("apple_silicon")
def test_issue747_preference_tries_gpu_sort_stepdown_before_over_budget_override(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    control = _bwa_baselines(without_samblaster=True)
    ram(2 * GIB + (_needed(reads, "1G") + _needed(reads, "768M")) // 2)
    monkeypatch.setitem(settings, "prefer_native_gpu", True)

    bam, result = _align(reads, tmp_path / "out")

    assert result.metrics["native_aligner_backend"] == "metal"
    assert _sort_memory(bam) == "768M"
    assert (
        result.metrics["native_aligner_backend_reason"]
        == "memory_budget_metal_low_sort"
    )
    assert _samtools("view", bam) == control.records


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("memory_source", ["default", "config", "explicit"])
def test_issue747_over_budget_preference_preserves_only_explicit_sort_memory(
    tmp_path, bwa_bin, ram, monkeypatch, memory_source
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    cpu = _needed(reads, "384M") - bwa_gpu_memory(reads.ref, 2 * 140)
    ram(2 * GIB + cpu - GIB // 4)
    monkeypatch.setitem(settings, "prefer_native_gpu", True)
    if memory_source == "config":
        monkeypatch.setitem(settings, "memory_limit", "1G")

    bam, result = _align(
        reads,
        tmp_path / "out",
        memory="384M" if memory_source == "explicit" else None,
    )

    assert result.metrics["native_aligner_backend"] == "metal"
    assert result.metrics["native_aligner_backend_reason"] == "prefer_gpu"
    assert _sort_memory(bam) == ("384M" if memory_source == "explicit" else "256M")


@pytest.mark.usefixtures("apple_silicon")
def test_issue747_preference_does_not_rerun_an_already_fitting_gpu_alignment(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    source = _copy_bam(
        _bwa_baselines(without_samblaster=True).bam,
        tmp_path / "off",
    )
    ram(2 * GIB + (_needed(reads, "1G") + _needed(reads, "768M")) // 2)
    out = tmp_path / "out"
    options = {
        "r1": reads.r1,
        "r2": reads.r2,
        "memory": "1G",
        "threads": 2,
        "no_preflight": True,
    }
    first = _run_realign(source, reads.ref, out, **options)
    (bam,) = out.glob("*_aligned.bam")
    written = bam.stat().st_mtime_ns

    resumed = _run_realign(source, reads.ref, out, prefer_native_gpu=True, **options)

    assert bam.stat().st_mtime_ns == written
    assert _native(first) == _native(resumed)
    journal = json.loads(bam.with_suffix(".bam.steps.json").read_text(encoding="utf-8"))
    assert "prefer_native_gpu" not in journal["steps"]["align"]["params"]


@needs_tools("bwa", "samtools", "samblaster")
def test_issue747_real_metal_realign_adapts_to_low_physical_memory(
    tmp_path, monkeypatch
):
    native = native_aligners.find_native_aligner("bwa", "auto")
    if native is None or native.gpu != "metal":
        pytest.skip("Requires the installed real wgse-bwa Metal build")
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    (tmp_path / "old").mkdir()
    source, pairs = _old_alignment(tmp_path, reads.genome)
    memory = psutil.virtual_memory()
    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: memory._replace(total=16 * GIB, available=14 * GIB),
    )
    baseline_out = tmp_path / "baseline"
    baseline = _run_realign(
        source, reads.ref, baseline_out, memory="1G", aligner="bwa", no_preflight=False
    )
    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: memory._replace(total=4 * GIB, available=2 * GIB),
    )
    low_out = tmp_path / "low-memory"
    low = _run_realign(
        source, reads.ref, low_out, memory="1G", aligner="bwa", no_preflight=False
    )

    baseline_bam = str(baseline_out / "x_aligned.bam")
    low_bam = str(low_out / "x_aligned.bam")
    assert baseline.metrics["native_aligner_backend"] == "metal"
    assert low.metrics["native_aligner_backend"] == "cpu"
    # Input sizing already bounds these tiny buffers; fallback must not raise them.
    assert _sort_memory(low_bam) == _sort_memory(baseline_bam)
    baseline_records = _samtools("view", baseline_bam)
    assert len(baseline_records.splitlines()) == 2 * pairs
    assert _samtools("view", low_bam) == baseline_records


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize(("memory", "cpu_fits"), [("100M", False), ("384M", True)])
def test_issue747_cpu_fallback_retains_smaller_or_already_fitting_sort_budget(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines, memory, cpu_fits
):
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    _install_build(bwa_bin, "bwa")
    upstream = _bwa_baselines(without_samblaster=True)
    cpu = _needed(reads, memory) - bwa_gpu_memory(reads.ref, 2 * 140)
    budget = (cpu + _needed(reads, "256M")) // 2 if cpu_fits else cpu - GIB // 4
    ram(2 * GIB + budget)

    bam, result = _align(reads, tmp_path / "out", memory=memory)

    assert _sort_memory(bam) == memory
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert _samtools("view", bam) == upstream.records


@pytest.mark.usefixtures("apple_silicon")
def test_realign_keeps_streaming_when_only_metal_would_not_fit(tmp_path, bwa_bin, ram):
    # #541 review: picking Metal pushed realign off streaming ("Available RAM
    # changed before streaming started") into extracting FASTQs to disk.
    genome = _short_reads_genome()[:6_000]
    (tmp_path / "old").mkdir()
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": genome})
    _copy_reference_index(fasta, fasta.read_bytes(), "bwa", bwa_index.INDEX_SUFFIXES)
    ref = str(fasta)
    source, pairs = _old_alignment(tmp_path, genome)
    _install_build(bwa_bin, "bwa")
    reads = 2 * pairs
    upstream = estimate_mapping_memory(
        ref, "bwa", threads="2", memory="100M", samblaster=True, reads=reads,
        platform="illumina", read_length=100,
    ).total  # fmt: skip
    # Room for bwa's pipeline and collation's few reads, but not for the GPU.
    ram(16 * GIB, available=upstream + bwa_gpu_memory(ref, reads) // 2)
    outdir = tmp_path / "out"

    result = _run_realign(source, ref, outdir)

    bam = str(outdir / "x_aligned.bam")
    assert _mapper(bam).startswith("wgse-bwa mem ") and " -p " in _mapper(bam)
    steps = json.loads(
        (outdir / "x_aligned.bam.steps.json").read_text(encoding="utf-8")
    )["steps"]
    assert "extract" not in steps
    assert not list(outdir.glob("*.fastq.gz"))
    assert result.metrics["native_aligner_backend"] == "cpu"


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.skipif(HOST_IS_WINDOWS, reason="POSIX package executables")
@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_3058_completed_upstream_realign_survives_package_install_with_gpu_config(
    tmp_path, bwa_bin, ram, monkeypatch, _bwa_baselines, system
):
    monkeypatch.setattr(native_aligners.platform, "system", lambda: system)
    if system == "Linux":
        monkeypatch.setattr(native_aligners.platform, "machine", lambda: "x86_64")
    reads = _genome_sized_reads(tmp_path, monkeypatch)
    source = _copy_bam(_bwa_baselines(without_samblaster=True).bam, tmp_path / "old")
    ram(2 * GIB + _needed(reads, "256M") - GIB // 4)
    monkeypatch.setattr(native_aligners, "sys", Namespace(prefix=str(tmp_path)))
    monkeypatch.setitem(settings, "prefer_native_gpu", True)
    out = tmp_path / "out"

    def run():
        return _run_realign(
            source,
            reads.ref,
            out,
            r1=reads.r1,
            r2=reads.r2,
            memory="1G",
            threads=2,
            no_preflight=True,
        )

    first = run()
    (bam,) = out.glob("*_aligned.bam")
    written = bam.stat().st_mtime_ns
    package = (
        tmp_path / "bin"
        if system == "Linux"
        else tmp_path / "libexec" / "wgse-aligners"
    )
    installed = _install_build(
        package,
        "bwa",
        _cuda_capabilities("bwa") if system == "Linux" else None,
        real=str(bwa_bin / "bwa"),
    )
    if system == "Linux":
        monkeypatch.setenv("PATH", str(package) + os.pathsep + os.environ["PATH"])
    # Linux keeps name-based execution; Mac's private libexec uses its path.
    assert native_aligners.installed_build("bwa").command == (
        "wgse-bwa" if system == "Linux" else str(installed)
    )
    resumed = run()
    assert not _native(first) and not _native(resumed)
    assert bam.stat().st_mtime_ns == written
    journal = json.loads(bam.with_suffix(".bam.steps.json").read_text(encoding="utf-8"))
    assert "prefer_native_gpu" not in journal["steps"]["align"]["params"]


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("operation", ["align", "realign"])
@pytest.mark.parametrize(
    "case,free,available,checkpoint,cpu",
    [
        ("only-cpu", 50, 13, None, True),
        ("neither-disk", 20, 13, None, False),
        ("cpu-short-of-ram", 50, 10, None, False),
        ("only-staged", 80, 11, None, False),
        ("raw-saved", 50, 13, "alignment.json", False),
        ("merge-left", 20, 13, "parts.json", False),
        ("whole-merge", 95, 16, "parts.json", False),
        ("whole-cpu-too-large", 215, 16, None, False),
    ],
)
def test_staged_metal_disk_choice(
    tmp_path,
    request,
    ram,
    monkeypatch,
    caplog,
    operation,
    case,
    free,
    available,
    checkpoint,
    cpu,
):
    from tests.disk_volumes import Volumes
    from tests.fake_tool_launchers import only_tools
    from wgsextract_cli.commands.realignment.preparation import RealignJob
    from wgsextract_cli.core import results
    from wgsextract_cli.core.staged_alignment import workspace_path

    bindir = only_tools(request, "bwa", "samtools", "samblaster")
    _install_build(bindir, "bwa")
    sample = _genome_sized_reads(tmp_path, monkeypatch)
    source = tmp_path / "input.bam"
    source.touch()
    # At 200M reads, direct needs ~41 GiB disk and ~11.3 GiB RAM;
    # staged needs ~60 GiB disk and ~9.3 GiB RAM. At 830M, direct
    # overflows even 16 GiB and a final merge needs ~105 GiB disk.
    whole = case.startswith("whole-")
    reads = 830_000_000 if whole else 200_000_000
    ram((16 if whole else 13) * GIB, available=available * GIB)
    job = RealignJob(
        input=str(source),
        ref=sample.ref,
        r1=sample.r1,
        r2=sample.r2,
        outdir=str(tmp_path),
        threads=4,
        memory="256M",
        memory_explicit=True,
        input_reads=common.InputReads(reads, 151),
    )
    # A pipe named input_R1 is staged as reads_R1, but the mapper writes
    # input_aligned.bam. Its checkpoints follow the original output name.
    output = (
        str(tmp_path / "input_aligned.bam")
        if operation == "align"
        else common.aligned_output_path(str(tmp_path), sample.r1, sample.r2, "BAM")
    )
    work = workspace_path(output)
    if checkpoint:
        work.mkdir()
        (work / checkpoint).write_text('{"complete":true}', encoding="utf-8")
        if checkpoint == "alignment.json":
            (work / "unsorted.bam").touch()
    volumes = Volumes(monkeypatch)
    volumes.sizes[Path(sample.ref + ".bwt")] = 5 * GIB
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: usage._replace(free=free * GIB)
    )
    caplog.set_level("INFO")
    with results.collecting(results.CommandResult(command="reads " + operation)):
        if operation == "align":
            setup = common._AlignSetup(
                "4", "256M", str(tmp_path), sample.ref, "input", sample.r1
            )
            _, command = preparation._plan_bwa(job, setup, None, True, None, 0)
        else:
            needs = realignment_resources._report_resource_estimates(
                job,
                sample.ref,
                str(tmp_path),
                "4",
                "256M",
                reads,
                input_paths=[sample.r1, sample.r2],
                need_extract=False,
                paired=True,
                read_length=151,
            )
            command, _ = realignment_resources._short_read_plan(
                job,
                sample.ref,
                threads="4",
                memory="256M",
                samblaster=True,
                reads=reads,
                read_length=151,
            )
            assert bool(needs.staged_disk) is not cpu, case
            if case == "whole-merge":
                assert 95 * GIB < sum(n for _, n in needs.staged_disk) < 115 * GIB
            if cpu:
                disk = realignment_resources._disk_requirements(
                    str(source), str(tmp_path), False, reads
                )
                realignment_resources._require(job, disk, "4", needs)
        assert command.staged is not cpu, case
        assert command.backend == ("cpu" if cpu else "metal")
        if cpu:
            assert command.memory_decision.reason == "disk_budget_cpu"
            assert "LOW" not in caplog.text
        else:
            assert "The direct CPU plan fits" not in caplog.text


def test_stock_mem3_cpu_fit_does_not_require_compact(tmp_path, monkeypatch):
    from wgsextract_cli.core.native_aligners import AlignerCommand, NativeAligner

    ref = str(tmp_path / "ref.fa")
    write_fasta(Path(ref), {"chr1": "ACGT" * 100})
    native = NativeAligner(
        "bwa-mem3", "wgse-bwa-mem3", "wgse-bwa-mem3", "wgse-bwa-mem3", "1", "1", True
    )
    aligner = AlignerCommand(
        "bwa-mem3", native, gpu=True, options=("--compat=bwa-mem",)
    )
    job = common.AlignJob(aligner="bwa-mem3")
    options = {
        "threads": "1",
        "memory": "64M",
        "samblaster": False,
        "reads": 100,
        "read_length": 100,
    }
    cpu = estimate_mapping_memory(ref, "bwa-mem3", **options).total
    monkeypatch.setattr(short_reads, "available_memory", lambda: cpu + GIB // 2)
    monkeypatch.setattr(short_reads, "aligner_gpu_bytes", lambda *args: GIB)
    monkeypatch.setattr(short_reads, "find_compact_mem3", lambda mode: None)
    fitted = short_reads.fit_mem3(job, aligner, ref, **options, additional_ram_bytes=0)
    assert fitted is not None
    assert fitted.native == native
    assert not fitted.gpu
