"""Sampling, CRAM reference resolution, and deadline tests for YFull preflight."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.server_preflight_client import _serve
from tests.test_server_preflight_yfull import (
    _HG38_HEADER,
    _cram_from_bam,
    _install_t2t_library,
    _tool_hider,
)
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.commands._readiness_tools import command_tools
from wgsextract_cli.commands.reads import align
from wgsextract_cli.core import (
    bwa_mem2,
    config,
    dependencies,
    read_scope,
    yfull_realign,
)
from wgsextract_cli.core.alignment import read_counts, sequencing
from wgsextract_cli.core.optional_tools import missing_tools
from wgsextract_cli.core.process_registry import (
    close_pipes,
    process_group_kwargs,
    terminate_trees,
)
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    WGSExtractError,
    run_command,
)
from wgsextract_cli.server import preflight_yfull


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_tool_version_cache(monkeypatch)
    yield


def _pid_alive(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return bool(proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_t2t_preflight_does_not_decode_cram_without_confirmed_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unconfirmed non-T2T CRAMs block preflight without decoding records, even with T2T and mapper present."""
    _install_t2t_library(tmp_path, monkeypatch)

    # Encode CRAMs using a FASTA in an unlinked location so local_reference() returns None.
    outside_ref_dir = tmp_path / "unconfigured_ref"
    outside_ref_dir.mkdir()
    source_fasta = write_fasta(
        outside_ref_dir / "src.fa",
        {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )

    cram_dir = tmp_path / "work"
    cram_dir.mkdir()
    base_sq = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:500",
        "@SQ\tSN:chrY\tLN:500",
        "@SQ\tSN:chrM\tLN:500",
    ]
    ont_cram = _cram_from_bam(
        sam_to_bam(
            base_sq
            + [
                "@RG\tID:r1\tSM:s1\tPL:ONT",
                f"r1\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}\tRG:Z:r1",
            ],
            tmp_path / "ont.bam",
        ),
        source_fasta,
        cram_dir / "ont.cram",
    )
    pb_cram = _cram_from_bam(
        sam_to_bam(
            base_sq
            + [
                "@RG\tID:p1\tSM:s1\tPL:PACBIO",
                f"m64001_1/1/ccs\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}\tRG:Z:p1",
            ],
            tmp_path / "pb.bam",
        ),
        source_fasta,
        cram_dir / "pb.cram",
    )
    # No @RG PL, with an ONT UUID read name that would only be discovered if records were decoded.
    no_pl_cram = _cram_from_bam(
        sam_to_bam(
            base_sq
            + [
                f"01234567-89ab-cdef-0123-456789abcdef\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}",
            ],
            tmp_path / "no_pl.bam",
        ),
        source_fasta,
        cram_dir / "no_pl.cram",
    )

    # Spy on the subprocess boundary to prove no samtools view/head decodes unconfirmed CRAMs.
    decode_commands: list[list[str]] = []
    real_popen = subprocess.Popen
    real_run = subprocess.run

    def _spy_popen(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and any(
            part in {"view", "head"} for part in cmd
        ):
            decode_commands.append([str(part) for part in cmd])
        return real_popen(cmd, *args, **kwargs)  # type: ignore[call-overload]

    def _spy_run(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and any(
            part in {"view", "head"} for part in cmd
        ):
            decode_commands.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    monkeypatch.setattr(subprocess, "run", _spy_run)

    # Public planner skips CRAM record decoding when reference is None.
    no_pl_header = "\n".join(base_sq)
    assert (
        yfull_realign.plan_yfull_realign(
            no_pl_cram, no_pl_header, contigs=["chrY"], reference=None, can_sample=True
        ).mapper
        == "bwa"
    )
    assert decode_commands == []

    hidden = _tool_hider(monkeypatch)
    hidden.add("pbmm2")

    # tools ready / command_tools preserves header-PL decisions without decoding records.
    assert yfull_realign.yfull_realign_mapper(ont_cram) == "minimap2"
    assert yfull_realign.yfull_realign_mapper(pb_cram) == "minimap2"
    assert yfull_realign.yfull_realign_mapper(no_pl_cram) == "bwa"
    assert "minimap2" in command_tools(
        Namespace(
            _command="reads extract", region="ymt", input=ont_cram, ref=None, t2t=True
        )
    )
    assert decode_commands == []

    # Server preflight blocks on missing CRAM decoding reference without decoding records.
    with _serve(
        tmp_path, [cram_dir, tmp_path / "refs"], network="off", in_process=True
    ) as client:
        hidden.add("minimap2")
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, ont_report = client.request(
                "POST",
                route,
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": str(ont_cram),
                        "outdir": str(cram_dir),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not ont_report["ready"], ont_report
            assert any(
                d["code"] == "reference_unconfirmed" and d["severity"] == "error"
                for d in ont_report["diagnostics"]
            ), ont_report
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == "minimap2"
                for d in ont_report["diagnostics"]
            ), ont_report

        # Even with T2T and the mapper installed, missing decoding reference still blocks Start.
        hidden.discard("minimap2")
        for cram_path in (ont_cram, no_pl_cram):
            for route in ("/estimate", "/estimate?check_dependencies=1"):
                status, report = client.request(
                    "POST",
                    route,
                    {
                        "op": "reads/extract",
                        "params": {
                            "region": "ymt",
                            "input": str(cram_path),
                            "outdir": str(cram_dir),
                            "t2t": True,
                        },
                    },
                )
                assert status == 200 and not report["ready"], (cram_path, route, report)
                assert any(
                    d["code"] == "reference_unconfirmed" and d["severity"] == "error"
                    for d in report["diagnostics"]
                ), report

        # Without @RG PL or a confirmed decoding reference, don't emit a speculative bwa error.
        hidden.add("bwa")
        status, no_pl_no_bwa = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(no_pl_cram),
                    "outdir": str(cram_dir),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not no_pl_no_bwa["ready"], no_pl_no_bwa
        assert any(
            d["code"] == "reference_unconfirmed" and d["severity"] == "error"
            for d in no_pl_no_bwa["diagnostics"]
        )
        assert not any(
            d["code"] == "tool_missing" for d in no_pl_no_bwa["diagnostics"]
        ), no_pl_no_bwa
    assert decode_commands == []


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_deps_ready_resolves_cram_source_ref_from_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tools ready`` resolves a paired PacBio CRAM's source FASTA from --ref <library> or default library."""
    ref_lib = _install_t2t_library(tmp_path, monkeypatch)
    genomes = ref_lib / "genomes"
    source_fasta = write_fasta(
        genomes / "custom_source.fa",
        {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )

    cram_dir = tmp_path / "work"
    cram_dir.mkdir()
    pb_pe_cram = _cram_from_bam(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:500",
                "@SQ\tSN:chrY\tLN:500",
                "@SQ\tSN:chrM\tLN:500",
                "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
                f"m64001_1/1/ccs\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'C' * 50}\t{'I' * 50}\tRG:Z:pb1",
                f"m64001_1/1/ccs\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'C' * 50}\t{'I' * 50}\tRG:Z:pb1",
            ],
            tmp_path / "pb_pe.bam",
        ),
        source_fasta,
        cram_dir / "pb_pe.cram",
    )

    # Explicit --ref <library> resolves the matching source FASTA, decodes paired reads -> bwa.
    assert yfull_realign.yfull_realign_mapper(pb_pe_cram, ref=ref_lib) == "bwa"
    tools_with_lib = command_tools(
        Namespace(
            _command="reads extract",
            region="ymt",
            input=pb_pe_cram,
            ref=ref_lib,
            t2t=True,
        )
    )
    assert "bwa" in tools_with_lib and "minimap2" not in tools_with_lib

    # Configured default reference_library resolves the same source FASTA when --ref is omitted.
    monkeypatch.setitem(config.settings, "reference_library", str(ref_lib))
    assert yfull_realign.yfull_realign_mapper(pb_pe_cram) == "bwa"

    # Read scope is still enforced: when ref_lib is outside allowed folders, do not read/decode.
    with read_scope.limited_to_folders([cram_dir]):
        assert yfull_realign.yfull_realign_mapper(pb_pe_cram, ref=ref_lib) == "minimap2"
        assert yfull_realign.yfull_realign_mapper(pb_pe_cram) == "minimap2"

    # A symlinked source FASTA inside an allowed library pointing outside read_scope is ignored.
    scoped_lib = cram_dir / "scoped_lib"
    scoped_genomes = scoped_lib / "genomes"
    scoped_genomes.mkdir(parents=True)
    link_fa = scoped_genomes / "custom_source.fa"
    link_fai = scoped_genomes / "custom_source.fa.fai"
    try:
        link_fa.symlink_to(source_fasta)
        link_fai.symlink_to(Path(f"{source_fasta}.fai"))
    except OSError:
        pytest.skip("symlinks are unavailable")
    with read_scope.limited_to_folders([cram_dir]):
        assert (
            yfull_realign.yfull_realign_mapper(pb_pe_cram, ref=scoped_lib) == "minimap2"
        )


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_server_check_dependencies_does_not_resample_or_escape_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server /estimate?check_dependencies=1 samples Y/MT once and runs command_tools inside read_scope."""
    from wgsextract_cli.server import preflight as server_preflight

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    _install_t2t_library(allowed, monkeypatch)

    short_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
        ],
        allowed / "short.bam",
    )

    sample_calls = 0
    real_popen = subprocess.Popen

    def _counting_popen(cmd: object, *args: object, **kwargs: object) -> object:
        nonlocal sample_calls
        if isinstance(cmd, (list, tuple)) and "view" in cmd:
            sample_calls += 1
        return real_popen(cmd, *args, **kwargs)  # type: ignore[call-overload]

    scope_checks: list[tuple[bool, bool]] = []
    real_command_tools = command_tools

    def _checking_command_tools(options: Namespace) -> list[str]:
        scope_checks.append(
            (
                read_scope.may_follow(allowed / "short.bam"),
                read_scope.may_follow(outside / "secret.bam"),
            )
        )
        return real_command_tools(options)

    monkeypatch.setattr(subprocess, "Popen", _counting_popen)
    monkeypatch.setattr(server_preflight, "command_tools", _checking_command_tools)

    with _serve(tmp_path, [allowed], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": short_bam,
                    "outdir": str(allowed),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report

    assert sample_calls == 1
    assert scope_checks == [(True, False)]


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_2188_yfull_t2t_requires_minimap2_and_bwa_not_pbmm2_or_bwa_mem2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_realign() requires minimap2 for SE PacBio and verifies bwa before short_read_command()."""
    from wgsextract_cli.core.alignment import memory as alignment_memory

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    ref_lib = _install_t2t_library(allowed, monkeypatch)
    t2t_gz = ref_lib / "genomes" / "chm13v2.0.fa.gz"
    for suffix in bwa_mem2.INDEX_SUFFIXES:
        Path(f"{t2t_gz}{suffix}").write_bytes(b"idx")

    pb_se_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
            f"m64001_1/1/ccs\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
        ],
        allowed / "pb_se.bam",
    )
    short_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
        ],
        allowed / "short.bam",
    )

    overrides: dict[str, str | None] = {}
    original_get_tool_path = dependencies.get_tool_path

    def fake_get_tool_path(name: str, *, fresh: bool = False) -> str | None:
        return (
            overrides[name]
            if name in overrides
            else original_get_tool_path(name, fresh=fresh)
        )

    monkeypatch.setattr(dependencies, "get_tool_path", fake_get_tool_path)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * 1024**3)

    # 1. Single-end PacBio: run_realign() forces auto -> minimap2, so pbmm2 never substitutes.
    overrides.update({"minimap2": None, "pbmm2": "/fake/pbmm2"})
    pb_opts = Namespace(
        _command="reads extract", region="ymt", input=Path(pb_se_bam), t2t=True
    )
    pb_tools = command_tools(pb_opts)
    assert "minimap2" in pb_tools and "pbmm2" not in pb_tools
    assert "minimap2" in missing_tools(pb_opts, pb_tools, fresh=True)

    with _serve(tmp_path, [allowed], network="off", in_process=True) as client:
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, pb_blocked = client.request(
                "POST",
                route,
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": pb_se_bam,
                        "outdir": str(allowed),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not pb_blocked["ready"], (route, pb_blocked)
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == "minimap2"
                for d in pb_blocked["diagnostics"]
            )

        with pytest.raises(MissingDependencyError, match="minimap2"):
            run_wgsextract(
                "reads",
                "extract",
                "--region",
                "ymt",
                "--input",
                pb_se_bam,
                "--outdir",
                str(allowed / "pb_out"),
                "--t2t",
                "--threads",
                "1",
            )

        # 2. Short reads: _bwa_setup() verifies bwa even when bwa-mem2 + index + 64 GiB RAM exist.
        overrides.clear()
        overrides.update({"bwa": None, "bwa-mem2": "/fake/bwa-mem2"})
        short_opts = Namespace(
            _command="reads extract", region="ymt", input=Path(short_bam), t2t=True
        )
        short_tools = command_tools(short_opts)
        assert "bwa" in short_tools and "bwa-mem2" not in short_tools
        assert dependencies.check_dependencies(short_tools) == ["bwa"]

        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, bwa_blocked = client.request(
                "POST",
                route,
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": short_bam,
                        "outdir": str(allowed),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not bwa_blocked["ready"], (route, bwa_blocked)
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == "bwa"
                for d in bwa_blocked["diagnostics"]
            )

        with pytest.raises(MissingDependencyError, match="bwa"):
            run_wgsextract(
                "reads",
                "extract",
                "--region",
                "ymt",
                "--input",
                short_bam,
                "--outdir",
                str(allowed / "bwa_out"),
                "--t2t",
                "--threads",
                "1",
            )


@pytest.mark.parametrize("platform_mode", ["posix", "win32"])
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("import time; time.sleep(30)", None),
        (
            "import sys, time; sys.stdout.write('r1\\t0\\tchrY'); sys.stdout.flush(); time.sleep(30)",
            None,
        ),
        (
            "import sys, time; sys.stdout.write('r1\\t0\\tchrY\\t10\\t60\\t50M\\t*\\t0\\t0\\tA\\tI\\n'); "
            "sys.stdout.flush(); time.sleep(30)",
            yfull_realign._ReadSample(1, 1, "r1", "r1"),
        ),
    ],
)
def test_2188_yfull_sample_reads_interrupts_stalled_pipe_at_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_mode: str,
    script: str,
    expected: yfull_realign._ReadSample | None,
) -> None:
    """A stalled samtools pipe is interrupted at _SAMPLE_TIMEOUT_S and the child is killed."""
    if platform_mode == "posix" and sys.platform == "win32":
        pytest.skip("POSIX PollSelector path is not used on Windows")
    spawned: list[subprocess.Popen[Any]] = []
    real_popen = subprocess.Popen
    stall = "time.sleep(30)"
    assert stall in script
    ready_script = "import sys; " + script.replace(
        stall, f"sys.stderr.write('READY\\n'); sys.stderr.flush(); {stall}", 1
    )
    ready_proc = real_popen(
        [sys.executable, "-S", "-c", ready_script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **process_group_kwargs(),
    )
    try:
        assert ready_proc.stderr is not None
        ready = ready_proc.stderr.readline()
        if ready.strip() != b"READY":
            rest = ready_proc.stderr.read()
            ready_proc.stderr.close()
            raise AssertionError(
                "stalled-pipe child failed before signalling ready "
                f"(rc={ready_proc.poll()}): {(ready + rest).decode('utf-8', 'replace')!r}"
            )
        ready_proc.stderr.close()

        def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
            if not spawned:
                spawned.append(ready_proc)
                return ready_proc
            proc: subprocess.Popen[Any] = real_popen(cmd, *args, **kwargs)
            spawned.append(proc)
            return proc

        monkeypatch.setattr(sys, "platform", platform_mode)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        monkeypatch.setattr(
            dependencies, "get_tool_path", lambda name, fresh=False: "samtools"
        )
        head_calls = 0
        real_run_captured = yfull_realign.run_captured

        def spy_run_captured(cmd: Any, *args: Any, **kwargs: Any) -> object:
            nonlocal head_calls
            if isinstance(cmd, (list, tuple)) and "head" in cmd:
                head_calls += 1
            return real_run_captured(cmd, *args, **kwargs)

        monkeypatch.setattr(yfull_realign, "run_captured", spy_run_captured)

        start = time.monotonic()
        plan = yfull_realign.plan_yfull_realign(
            tmp_path / "stalled.bam",
            "\n".join(_HG38_HEADER),
            contigs=["chrY"],
            can_sample=True,
            sample_timeout=0.5,
        )
        elapsed = time.monotonic() - start

        assert elapsed < 5.0, f"stalled sample blocked for {elapsed:.2f}s"
        assert len(spawned) == 1 and spawned[0].poll() is not None
        assert head_calls == 0
        if expected is None:
            assert plan.sampled_reads == 0 and plan.unpaired_count == 0
        else:
            assert plan.sampled_reads == expected.records
            assert plan.unpaired_count == expected.unpaired
            assert plan.unpaired_example == expected.first_unpaired
    finally:
        if ready_proc.poll() is None:
            terminate_trees([ready_proc])
        close_pipes(ready_proc)


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_estimate_kills_wrapped_samtools_grandchild_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When samtools is a wrapper spawning a sleeping grandchild, /estimate returns at deadline and leaves no process."""
    _install_t2t_library(tmp_path, monkeypatch)
    bam = sam_to_bam(
        _HG38_HEADER
        + [
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}",
        ],
        tmp_path / "wrapped.bam",
    )

    pids_file = tmp_path / "wrapper_pids.txt"
    wrapper = tmp_path / "samtools_wrapper.py"
    wrapper.write_text(
        "import os, pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pids_file)!r}).write_text(f'{{os.getpid()}}\\n{{child.pid}}\\n', encoding='utf-8')\n"
        "child.wait()\n",
        encoding="utf-8",
    )
    quote_command = subprocess.list2cmdline if os.name == "nt" else shlex.join
    wrapper_cmd = quote_command([sys.executable, str(wrapper)])

    original_get_tool_path = dependencies.get_tool_path

    def fake_get_tool_path(name: str, *, fresh: bool = False) -> str | None:
        if name == "samtools":
            return wrapper_cmd
        return original_get_tool_path(name, fresh=fresh)

    monkeypatch.setattr(dependencies, "get_tool_path", fake_get_tool_path)
    real_plan = preflight_yfull.plan_yfull_realign

    def bounded_plan(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("sample_timeout") is None:
            kwargs["sample_timeout"] = 0.5
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(preflight_yfull, "plan_yfull_realign", bounded_plan)

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        start = time.monotonic()
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        elapsed = time.monotonic() - start

    assert status == 200, report
    assert elapsed < 10.0, f"/estimate blocked for {elapsed:.2f}s"
    assert any(
        d["code"] == "read_pairing_inconclusive" and d["severity"] == "warning"
        for d in report["diagnostics"]
    ), report
    pids = [int(line) for line in pids_file.read_text(encoding="utf-8").splitlines()]
    assert len(pids) == 2
    # Windows can briefly report killed job members as live after the response.
    exit_deadline = time.monotonic() + 2.0
    while pids := [pid for pid in pids if _pid_alive(pid)]:
        remaining = exit_deadline - time.monotonic()
        assert remaining > 0, f"processes {pids} survived /estimate deadline"
        time.sleep(min(0.01, remaining))


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_t2t_ultima_read_name_without_rg_pl_matches_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-name-only Ultima (no @RG PL) uses Illumina defaults at runtime, blocking SE reads."""
    _install_t2t_library(tmp_path, monkeypatch)
    qname = "038266_2-Z0138-3185054028"
    se_bam = sam_to_bam(
        _HG38_HEADER
        + [f"{qname}\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}"],
        tmp_path / "ultima_se_no_rg.bam",
    )
    pe_bam = sam_to_bam(
        _HG38_HEADER
        + [
            f"{qname}\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}",
            f"{qname}\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}",
        ],
        tmp_path / "ultima_pe_no_rg.bam",
    )
    assert sequencing.input_platform(se_bam) == "ultima"
    assert align.resolve_platform(None, se_bam) == "illumina"

    # Simulate Linux ARM64 GATK gate: must NOT trigger because runtime stays on Illumina.
    monkeypatch.setattr(
        "wgsextract_cli.server.preflight_yfull.tool_unsupported_reason",
        lambda tool: "GATK unsupported on Linux ARM64" if tool == "gatk" else None,
    )
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, se_blocked = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": se_bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not se_blocked["ready"], se_blocked
        codes = {d["code"] for d in se_blocked["diagnostics"]}
        assert "unpaired_short_reads" in codes and "platform_unsupported" not in codes

        status, pe_ready = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": pe_bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and pe_ready["ready"], pe_ready

    with pytest.raises(WGSExtractError, match="single-end"):
        run_wgsextract(
            "reads",
            "extract",
            "--region",
            "ymt",
            "--input",
            se_bam,
            "--outdir",
            str(tmp_path / "out_se"),
            "--t2t",
            "--threads",
            "1",
        )


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_t2t_unknown_rg_pl_does_not_probe_read_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown @RG PL tag takes precedence over ONT-like read names, matching _input_platform."""
    _install_t2t_library(tmp_path, monkeypatch)
    bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:r1\tSM:s1\tPL:IONTORRENT",
            f"01234567-89ab-cdef-0123-456789abcdef\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:r1",
            f"01234567-89ab-cdef-0123-456789abcdef\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:r1",
        ],
        tmp_path / "unknown_pl.bam",
    )
    assert sequencing.input_platform(bam) is None
    assert align.resolve_platform(None, bam) == "illumina"
    assert yfull_realign.yfull_realign_mapper(Path(bam)) == "bwa"

    hidden = _tool_hider(monkeypatch)
    hidden.add("bwa")
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, blocked = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not blocked["ready"], blocked
        assert any(
            d["code"] == "tool_missing" and d.get("tool") == "bwa"
            for d in blocked["diagnostics"]
        )


def test_2188_classify_pairing_covers_conclusive_and_truncated_states() -> None:
    """Shared pairing classification distinguishes conclusive vs truncated samples."""
    empty = read_counts.UnpairedSample(0, 0, None)
    paired = read_counts.UnpairedSample(10, 0, None)
    single_end = read_counts.UnpairedSample(10, 10, "r1")
    mixed = read_counts.UnpairedSample(10, 1, "r5")

    assert read_counts.classify_pairing(empty) == "empty"
    assert read_counts.classify_pairing(paired) == "paired"
    assert read_counts.classify_pairing(single_end) == "single_end"
    assert read_counts.classify_pairing(mixed) == "mixed"

    assert read_counts.classify_pairing(empty, truncated=True) == "inconclusive"
    assert read_counts.classify_pairing(paired, truncated=True) == "inconclusive"
    assert read_counts.classify_pairing(single_end, truncated=True) == "inconclusive"
    assert read_counts.classify_pairing(mixed, truncated=True) == "mixed"


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2228_yfull_pacbio_over_256_se_passes_without_bwa_and_mixed_still_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure single-end PacBio (>256 reads) needs only minimap2; mixed PacBio (256 SE + pair) blocks."""
    _install_t2t_library(tmp_path, monkeypatch)
    se_300 = [
        "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
        *[
            f"pb_se_{i}\t0\tchrY\t{10 + i}\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1"
            for i in range(300)
        ],
    ]
    pb_se_bam = sam_to_bam(_HG38_HEADER + se_300, tmp_path / "pb_300_se.bam")

    mixed_258 = [
        "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
        *[
            f"pb_se_{i}\t0\tchrY\t{10 + i}\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1"
            for i in range(256)
        ],
        f"pb_pe\t99\tchrY\t500\t60\t50M\t=\t600\t150\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
        f"pb_pe\t147\tchrY\t600\t60\t50M\t=\t500\t-150\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
    ]
    pb_mixed_bam = sam_to_bam(_HG38_HEADER + mixed_258, tmp_path / "pb_256_se_pe.bam")

    # Pure single-end PacBio (>256 reads) requires only minimap2 (no false block when bwa is absent).
    assert yfull_realign.yfull_realign_mappers(Path(pb_se_bam)) == ("minimap2",)
    tools = command_tools(
        Namespace(
            _command="reads extract", region="ymt", input=Path(pb_se_bam), t2t=True
        )
    )
    assert "minimap2" in tools and "bwa" not in tools

    hidden = _tool_hider(monkeypatch)
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        hidden.add("bwa")
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, ready = client.request(
                "POST",
                route,
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": pb_se_bam,
                        "outdir": str(tmp_path),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and ready["ready"], (route, ready)

        # Mixed PacBio (256 SE reads followed by a pair) is caught inside the 10,000-read
        # runtime window and blocks with unpaired_short_reads even when both mappers exist.
        hidden.clear()
        status, blocked = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": pb_mixed_bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not blocked["ready"], blocked
        assert any(
            d["code"] == "unpaired_short_reads" and d["severity"] == "error"
            for d in blocked["diagnostics"]
        ), blocked


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2228_yfull_pacbio_byte_and_deadline_truncation_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Byte-capped pure-SE PacBio confirms 0 paired reads; mixed or deadline-capped stays conservative."""
    se_records = [
        "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
        *[
            f"m64001_{i}/1/ccs\t0\tchrY\t{10 + i * 10}\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1"
            for i in range(6)
        ],
    ]
    pb_se_bam = sam_to_bam(_HG38_HEADER + se_records, tmp_path / "pb_byte_cap_se.bam")
    pb_mixed_bam = sam_to_bam(
        _HG38_HEADER
        + se_records
        + [
            f"m64001_pe/1/ccs\t99\tchrY\t500\t60\t50M\t=\t600\t150\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
            f"m64001_pe/1/ccs\t147\tchrY\t600\t60\t50M\t=\t500\t-150\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
        ],
        tmp_path / "pb_byte_cap_mixed.bam",
    )
    header = "\n".join(_HG38_HEADER + ["@RG\tID:pb1\tSM:s1\tPL:PACBIO"])

    # Byte-capped pure single-end PacBio confirms 0 paired primary reads -> single_end, minimap2 only.
    se_plan = yfull_realign.plan_yfull_realign(
        Path(pb_se_bam),
        header,
        contigs=["chrY"],
        can_sample=True,
        sample_max_bytes=320,
    )
    assert se_plan.pairing == "single_end"
    assert 0 < se_plan.sampled_reads < 6
    assert yfull_realign.resolve_yfull_mappers(se_plan) == ("minimap2",)

    # Byte-capped PacBio with a pair past the byte cap stays inconclusive -> requires both mappers.
    mixed_plan = yfull_realign.plan_yfull_realign(
        Path(pb_mixed_bam),
        header,
        contigs=["chrY"],
        can_sample=True,
        sample_max_bytes=320,
    )
    assert mixed_plan.pairing == "inconclusive"
    assert 0 < mixed_plan.sampled_reads < 6
    assert yfull_realign.resolve_yfull_mappers(mixed_plan) == ("minimap2", "bwa")

    # Deadline-capped after 1 single-end record stays inconclusive -> requires both mappers.
    real_popen = subprocess.Popen
    ready_script = (
        "import sys, time; "
        "sys.stdout.write('m64001_1/1/ccs\\t0\\tchrY\\t10\\t60\\t50M\\t*\\t0\\t0\\tA\\tI\\n'); "
        "sys.stdout.flush(); sys.stderr.write('READY\\n'); sys.stderr.flush(); time.sleep(30)"
    )
    spawned: list[subprocess.Popen[Any]] = []
    ready_proc = real_popen(
        [sys.executable, "-S", "-c", ready_script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **process_group_kwargs(),
    )
    try:
        assert ready_proc.stderr is not None
        ready = ready_proc.stderr.readline()
        if ready.strip() != b"READY":
            rest = ready_proc.stderr.read()
            ready_proc.stderr.close()
            raise AssertionError(
                "stalled-pipe child failed before signalling ready "
                f"(rc={ready_proc.poll()}): {(ready + rest).decode('utf-8', 'replace')!r}"
            )
        ready_proc.stderr.close()

        def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
            if not spawned:
                spawned.append(ready_proc)
                return ready_proc
            proc: subprocess.Popen[Any] = real_popen(cmd, *args, **kwargs)
            spawned.append(proc)
            return proc

        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", fake_popen)
            mp.setattr(
                dependencies, "get_tool_path", lambda name, fresh=False: "samtools"
            )
            plan = yfull_realign.plan_yfull_realign(
                tmp_path / "stalled_pb.bam",
                header,
                contigs=["chrY"],
                can_sample=True,
                sample_timeout=0.5,
            )
        assert len(spawned) == 1 and spawned[0].poll() is not None
    finally:
        if ready_proc.poll() is None:
            terminate_trees([ready_proc])
        close_pipes(ready_proc)
    assert plan.pairing == "inconclusive"
    assert plan.sampled_reads == 1
    assert yfull_realign.resolve_yfull_mappers(plan) == ("minimap2", "bwa")


@needs_tools("samtools", "bgzip", "bwa")
def test_2228_yfull_short_reads_over_256_paired_passes_and_mixed_past_256_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure paired short reads (>256) pass without inconclusive warning; late SE reads still block."""
    _install_t2t_library(tmp_path, monkeypatch)
    # 150 pairs = 300 paired primary reads (> old 256 cap), all paired.
    paired_300 = ["@RG\tID:rg1\tSM:s1\tPL:ILLUMINA"]
    for i in range(150):
        pos = 10 + i * 2
        paired_300.append(
            f"p{i}\t99\tchrY\t{pos}\t60\t50M\t=\t{pos + 1}\t100\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1"
        )
        paired_300.append(
            f"p{i}\t147\tchrY\t{pos + 1}\t60\t50M\t=\t{pos}\t-100\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1"
        )
    paired_300_bam = sam_to_bam(
        _HG38_HEADER + paired_300, tmp_path / "short_300_paired.bam"
    )

    # 128 pairs = 256 paired records, followed by 1 single-end record past the old 256 cap.
    paired_256_then_se = ["@RG\tID:rg1\tSM:s1\tPL:ILLUMINA"]
    for i in range(128):
        pos = 10 + i * 2
        paired_256_then_se.append(
            f"q{i}\t99\tchrY\t{pos}\t60\t50M\t=\t{pos + 1}\t100\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1"
        )
        paired_256_then_se.append(
            f"q{i}\t147\tchrY\t{pos + 1}\t60\t50M\t=\t{pos}\t-100\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1"
        )
    paired_256_then_se.append(
        f"late_se\t0\tchrY\t900\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1"
    )
    mixed_late_bam = sam_to_bam(
        _HG38_HEADER + paired_256_then_se, tmp_path / "short_256_then_se.bam"
    )

    # Byte-capped short-read sample stays inconclusive and keeps bwa.
    header = "\n".join(_HG38_HEADER + ["@RG\tID:rg1\tSM:s1\tPL:ILLUMINA"])
    capped = yfull_realign.plan_yfull_realign(
        Path(paired_300_bam),
        header,
        contigs=["chrY"],
        can_sample=True,
        sample_max_bytes=320,
    )
    assert capped.pairing == "inconclusive"
    assert yfull_realign.resolve_yfull_mappers(capped) == ("bwa",)

    assert yfull_realign.yfull_realign_mappers(Path(paired_300_bam)) == ("bwa",)
    hidden = _tool_hider(monkeypatch)
    hidden.add("minimap2")

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": paired_300_bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report
        assert not any(
            d["code"] == "read_pairing_inconclusive" for d in report["diagnostics"]
        ), report

        # Single-end read past the old 256-record prefix is now caught and blocks Start.
        status, mixed_report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": mixed_late_bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not mixed_report["ready"], mixed_report
        codes = {d["code"] for d in mixed_report["diagnostics"]}
        assert "unpaired_short_reads" in codes
        assert "read_pairing_inconclusive" not in codes


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2228_yfull_t2t_preflight_skips_qname_probe_for_mismatching_explicit_cram_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRAM without @RG PL + explicit mismatching FASTA skips _probe_first_qname and samtools decode."""
    _install_t2t_library(tmp_path, monkeypatch)

    source_fasta = write_fasta(
        tmp_path / "src.fa",
        {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )
    wrong_fasta = write_fasta(
        tmp_path / "wrong.fa",
        {"chr1": "A" * 500, "chrY": "T" * 400, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(wrong_fasta)])
    run_command(
        ["samtools", "dict", str(wrong_fasta), "-o", reference_dict_path(wrong_fasta)]
    )

    no_pl_cram = _cram_from_bam(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:500",
                "@SQ\tSN:chrY\tLN:500",
                "@SQ\tSN:chrM\tLN:500",
                f"01234567-89ab-cdef-0123-456789abcdef\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}",
            ],
            tmp_path / "no_pl_mismatch.bam",
        ),
        source_fasta,
        tmp_path / "no_pl_mismatch.cram",
    )

    decode_commands: list[list[str]] = []
    real_popen = subprocess.Popen
    real_run = subprocess.run

    def _spy_popen(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and any(
            part in {"view", "head"} for part in cmd
        ):
            decode_commands.append([str(part) for part in cmd])
        return real_popen(cmd, *args, **kwargs)  # type: ignore[call-overload]

    def _spy_run(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and any(
            part in {"view", "head"} for part in cmd
        ):
            decode_commands.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    monkeypatch.setattr(subprocess, "run", _spy_run)

    hidden = _tool_hider(monkeypatch)
    hidden.add("bwa")

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, report = client.request(
                "POST",
                route,
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": str(no_pl_cram),
                        "ref": str(wrong_fasta),
                        "outdir": str(tmp_path),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not report["ready"], (route, report)
            assert any(
                d["code"] == "reference_mismatch" and d["severity"] == "error"
                for d in report["diagnostics"]
            ), (route, report)
            assert not any(
                d["code"] == "tool_missing" for d in report["diagnostics"]
            ), (route, report)

    assert decode_commands == []
