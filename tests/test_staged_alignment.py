import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from tests.htslib_helpers import needs_tools, write_fasta
from tests.prepared_data import sparse_truncate
from tests.realign_fixtures import prepare_short_reads
from tests.realign_fixtures import (
    reuse_realign_tool_versions as reuse_realign_tool_versions,
)
from tests.test_alignment_commands import _samtools, _short_reads
from wgsextract_cli import api
from wgsextract_cli.commands._extract_helpers import paired_fastq_stream
from wgsextract_cli.commands.align import read_group, run_streamed_alignment
from wgsextract_cli.commands.alignment.short_reads import bwa_index_suffixes
from wgsextract_cli.core import native_aligners, results
from wgsextract_cli.core.alignment.memory import bwa_gpu_memory, estimate_mapping_memory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.pixi_tools import is_pixi_tool_command
from wgsextract_cli.core.resource_estimates import estimate_resources
from wgsextract_cli.core.staged_alignment import run_staged_alignment, workspace_path
from wgsextract_cli.core.utils import WGSExtractError, run_pipeline

pytestmark = pytest.mark.usefixtures("reuse_realign_tool_versions")

GIB = 1024**3


@pytest.fixture(scope="module")
def _staged_index_checkpoints(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("staged-index-checkpoints")
    cache: dict[str, tuple[Path, object, Path]] = {}

    def get(aligner: str):
        if aligner not in cache:
            base = root / aligner
            reads = prepare_short_reads(
                base,
                bwa_index=(aligner == "bwa"),
                mem2_index=(aligner == "bwa-mem2"),
            )
            with pytest.raises(WGSExtractError):
                _stage_reads(base, reads, aligner=aligner, staged_output=str(base))
            cache[aligner] = (base, reads, workspace_path(str(base / "staged.bam")))
        return cache[aligner]

    return get


@pytest.fixture(scope="module")
def _duplicated_reads_baseline(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("staged-duplicated-reads")
    reads = prepare_short_reads(root, bwa_index=False)
    ref = str(
        write_fasta(
            root / "ref/duplicated.fa", {"chr1": reads.genome, "chr2": reads.genome}
        )
    )
    ordinary, _ = _align(reads, ref, root / "ordinary")
    expected = _samtools("view", ordinary)
    workspaces: dict[tuple[str, str], Path] = {}

    def marked_workspace(threads: str, compression_threads: str) -> Path:
        key = (threads, compression_threads)
        if key not in workspaces:
            stage = root / f"stage-{threads}-{compression_threads}"
            stage.mkdir()
            staged = str(stage / "parts.bam")
            with pytest.raises(WGSExtractError):
                run_staged_alignment(
                    [
                        [
                            "bwa",
                            "mem",
                            "-K",
                            "100000000",
                            "-t",
                            "2",
                            "-R",
                            read_group("reads"),
                            ref,
                            reads.r1,
                            reads.r2,
                        ]
                    ],
                    staged,
                    str(stage),
                    memory="16M",
                    fmt="BAM",
                    ref=ref,
                    index_suffixes=bwa_index_suffixes("bwa"),
                    threads=threads,
                    compression_threads=compression_threads,
                    chunk_records=3,
                    expected_reads=280,
                )
            workspaces[key] = workspace_path(staged)
        return workspaces[key]

    return reads, ref, expected, marked_workspace


def _align(reads, ref, out, *, native="off", prefer=None):
    result = api.reads.align(
        api.ReadsAlignParams(
            r1=Path(reads.r1),
            r2=Path(reads.r2),
            ref=Path(ref),
            outdir=out,
            threads=2,
            native_aligners=native,
            prefer_native_gpu=prefer,
        )
    )
    return out / "reads_aligned.bam", result


def _stage_reads(tmp_path, reads, *, aligner="bwa", staged_output=None, chunks=7):
    output = str(tmp_path / "staged.bam")
    # The executable may be a Pixi wrapper; it still maps with BWA's index.
    model = "bwa-mem2" if aligner == "bwa-mem2" else "bwa"
    return run_staged_alignment(
        [[aligner, "mem", "-t", "1", "-R", read_group("reads"),
          Path(reads.ref), Path(reads.r1), Path(reads.r2)]],
        output,
        staged_output or output,
        memory="16M",
        fmt="BAM",
        ref=reads.ref,
        index_suffixes=bwa_index_suffixes(model),
        chunk_records=chunks,
        expected_reads=280,
    )  # fmt: skip


@needs_tools("bwa", "samtools", "samblaster")
def test_issue1206_pixi_wrapped_samtools_writes_indexed_bam(tmp_path, monkeypatch):
    pixi = shutil.which("pixi")
    if not pixi:
        pytest.skip("Pixi required to test the tool fallback")
    bwa = get_tool_path("bwa")
    reads = prepare_short_reads(tmp_path, baseline=True)
    expected = _samtools("view", reads.baseline)
    # Simulate launching the installed Python CLI outside Pixi.
    path = [
        entry
        for entry in os.get_exec_path()
        if not shutil.which("samtools", path=entry)
    ]
    try:
        with monkeypatch.context() as env:
            env.setenv("PATH", os.pathsep.join(path))
            env.setenv("PIXI_EXE", pixi)
            env.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
            clear_tool_caches()
            samtools = get_tool_path("samtools")
            if not samtools or not is_pixi_tool_command(samtools):
                pytest.skip("samtools must be available through Pixi fallback")
            _stage_reads(tmp_path, reads, aligner=bwa, chunks=100)
    finally:
        clear_tool_caches()
    output = tmp_path / "staged.bam"
    assert (tmp_path / "staged.bam.bai").is_file()
    assert _samtools("view", output) == expected


@needs_tools("bwa", "samtools", "samblaster")
def test_issue1206_resume_ignores_file_named_like_thread_count(tmp_path, monkeypatch):
    reads = prepare_short_reads(tmp_path, baseline=True)
    baseline = reads.baseline
    with pytest.raises(WGSExtractError):
        _stage_reads(tmp_path, reads, staged_output=str(tmp_path))
    workspace = workspace_path(str(tmp_path / "staged.bam"))
    checkpoint = (workspace / "parts.json").read_bytes()

    monkeypatch.chdir(tmp_path)
    Path("1").write_text("not a pipeline input", encoding="utf-8")
    _stage_reads(tmp_path, reads)

    assert (workspace / "parts.json").read_bytes() == checkpoint
    assert _samtools("view", tmp_path / "staged.bam") == _samtools("view", baseline)

    # The same resume must reject changes to a real FASTQ argument.
    with Path(reads.r1).open("a", encoding="utf-8") as fastq:
        fastq.write("\n")
    with pytest.raises(WGSExtractError, match="checkpoint inputs/settings changed"):
        _stage_reads(tmp_path, reads)


@pytest.mark.parametrize(
    ("aligner", "index_suffix"),
    [
        ("bwa", ".amb"),
        ("bwa", ".ann"),
        ("bwa-mem2", ".0123"),
        ("bwa-mem2", ".bwt.2bit.64"),
    ],
)
@needs_tools("bwa", "samtools", "samblaster")
def test_issue1206_resume_rejects_changed_bwa_index(
    tmp_path, _staged_index_checkpoints, aligner, index_suffix
):
    if get_tool_path(aligner) is None:
        pytest.skip(f"{aligner} unavailable")
    base_dir, base_reads, base_workspace = _staged_index_checkpoints(aligner)
    shutil.copytree(base_dir / "ref", tmp_path / "ref")
    shutil.copy2(base_dir / "reads_R1.fq", tmp_path / "reads_R1.fq")
    shutil.copy2(base_dir / "reads_R2.fq", tmp_path / "reads_R2.fq")
    reads = type(base_reads)(
        genome=base_reads.genome,
        ref=str(tmp_path / "ref" / "ref.fa"),
        r1=str(tmp_path / "reads_R1.fq"),
        r2=str(tmp_path / "reads_R2.fq"),
    )
    workspace = workspace_path(str(tmp_path / "staged.bam"))
    shutil.copytree(base_workspace, workspace)
    if os.name == "posix":
        workspace.chmod(0o700)
    state_path = workspace / "alignment.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    old_ref = base_reads.ref
    state["contract"]["indexes"] = {
        (reads.ref + key[len(old_ref) :] if key.startswith(old_ref) else key): value
        for key, value in state["contract"]["indexes"].items()
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert json.loads((workspace / "parts.json").read_text(encoding="utf-8"))[
        "complete"
    ]

    with Path(reads.ref + index_suffix).open("ab") as index:
        index.write(b"\n")
    result = results.CommandResult(command="align")
    with (
        results.collecting(result),
        pytest.raises(WGSExtractError, match="checkpoint inputs/settings changed"),
    ):
        _stage_reads(tmp_path, reads, aligner=aligner)
    assert not (tmp_path / "staged.bam").exists()
    assert any(w.code == "staged_alignment_retained" for w in result.warnings)


@pytest.mark.parametrize("fmt", ["BAM", "CRAM"])
@pytest.mark.parametrize(("threads", "compression_threads"), [("1", "1"), ("2", "4")])
@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_compressed_parts_preserve_duplicate_flags_and_rg_order(
    tmp_path, _duplicated_reads_baseline, fmt, threads, compression_threads
):
    reads, ref, expected, marked_workspace = _duplicated_reads_baseline
    assert "XA:Z:" in expected
    output = str(tmp_path / ("parts.bam" if fmt == "BAM" else "parts.cram"))
    workspace = workspace_path(output)
    shutil.copytree(marked_workspace(threads, compression_threads), workspace)
    if os.name == "posix":
        workspace.chmod(0o700)
    result = results.CommandResult(command="align")
    with results.collecting(result):
        workspace = run_staged_alignment(
            [
                [
                    "bwa",
                    "mem",
                    "-K",
                    "100000000",
                    "-t",
                    "2",
                    "-R",
                    read_group("reads"),
                    ref,
                    reads.r1,
                    reads.r2,
                ]
            ],
            output,
            output,
            memory="16M",
            fmt=fmt,
            ref=ref,
            index_suffixes=bwa_index_suffixes("bwa"),
            threads=threads,
            compression_threads=compression_threads,
            chunk_records=3,
            expected_reads=280,
        )
    actual = (
        _samtools("view", output)
        if fmt == "BAM"
        else _samtools("view", "--reference", ref, output)
    )
    if fmt == "BAM":
        assert actual == expected
    else:
        assert [line.split("\t")[:11] for line in actual.splitlines()] == [
            line.split("\t")[:11] for line in expected.splitlines()
        ]
    assert "\tzI:" not in actual
    assert Path(output + (".bai" if fmt == "BAM" else ".crai")).is_file()
    checkpoint = json.loads((workspace / "parts.json").read_text(encoding="utf-8"))
    assert checkpoint["complete"]
    assert checkpoint["records"] == len(expected.splitlines())
    assert result.metrics["alignment_mode"] == "staged_metal"


@pytest.mark.parametrize(
    "profile,version",
    [("archive", b"\x03\x01"), ("calling", b"\x03\x00"), ("fast", b"\x03\x01")],
)
@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_staged_merge_honours_lossless_output_profile(
    tmp_path, profile, version
):
    reads = prepare_short_reads(tmp_path, baseline=True)
    ordinary = reads.baseline
    output = str(tmp_path / "staged.cram")
    sibling = tmp_path / "staged.bam"
    sibling_index = sibling.with_suffix(".bai")
    sibling.write_bytes(b"other alignment")
    sibling_index.write_bytes(b"other index")
    old_index = Path(output).with_suffix(".crai")
    old_index.write_bytes(b"stale alternate index")
    destinations = [Path(output), Path(output + ".crai")]
    for path in destinations:
        path.write_bytes(b"previous version")
        path.chmod(0o600)
    run_streamed_alignment(
        [
            "bwa",
            "mem",
            "-K",
            "100000000",
            "-R",
            read_group("reads"),
            reads.ref,
            reads.r1,
            reads.r2,
        ],
        output,
        threads="2",
        memory="16M",
        fmt="CRAM",
        ref=reads.ref,
        duplicates="samblaster",
        staged_mode=True,
        index_suffixes=bwa_index_suffixes("bwa"),
        expected_reads=280,
        exact_reads=280,
        output_profile=profile,
    )
    with Path(output).open("rb") as stream:
        assert stream.read(6) == b"CRAM" + version
    expected = _samtools("view", ordinary)
    actual = _samtools("view", "--reference", reads.ref, output)
    assert [line.split("\t")[:11] for line in actual.splitlines()] == [
        line.split("\t")[:11] for line in expected.splitlines()
    ]
    assert Path(output + ".crai").is_file()
    assert sibling_index.read_bytes() == b"other index"
    assert not old_index.exists()
    if os.name == "posix":
        assert [path.stat().st_mode & 0o777 for path in destinations] == [0o600, 0o600]
    assert not workspace_path(output).exists()


@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_failed_encoding_resumes_validated_parts_without_remapping(tmp_path):
    reads = prepare_short_reads(tmp_path, baseline=True)
    command = [
        [
            "bwa",
            "mem",
            "-K",
            "100000000",
            "-t",
            "2",
            "-R",
            read_group("reads"),
            reads.ref,
            reads.r1,
            reads.r2,
        ]
    ]
    output = str(tmp_path / "resumed.bam")
    with pytest.raises(WGSExtractError):
        run_staged_alignment(
            command,
            output,
            str(tmp_path),
            memory="16M",
            fmt="BAM",
            ref=reads.ref,
            index_suffixes=bwa_index_suffixes("bwa"),
            chunk_records=7,
            expected_reads=280,
        )
    workspace = workspace_path(output)
    checkpoint = (workspace / "parts.json").read_bytes()
    assert not (workspace / "unsorted.bam").exists()
    invalid = json.loads(checkpoint)
    invalid["parts"][0]["name"] = "../outside.bam"
    (workspace / "parts.json").write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="checkpoint path"):
        run_staged_alignment(
            command,
            output,
            output,
            memory="16M",
            fmt="BAM",
            ref=reads.ref,
            index_suffixes=bwa_index_suffixes("bwa"),
            chunk_records=7,
            expected_reads=280,
        )
    (workspace / "parts.json").write_bytes(checkpoint)
    run_staged_alignment(
        command,
        output,
        output,
        memory="16M",
        fmt="BAM",
        ref=reads.ref,
        index_suffixes=bwa_index_suffixes("bwa"),
        chunk_records=7,
        expected_reads=280,
    )
    assert (workspace / "parts.json").read_bytes() == checkpoint
    assert _samtools("view", output) == _samtools("view", reads.baseline)


@needs_tools("bwa", "samtools", "samblaster")
def test_issue968_multithreaded_real_metal_gate_and_speed_preference(
    tmp_path, monkeypatch
):
    native = native_aligners.find_native_aligner("bwa", "auto", quiet=True)
    if native is None or not native.metal_available or native.tool != "bwa":
        pytest.skip("Genuine wgse-bwa Metal hardware/build required")
    reads = _short_reads(tmp_path, comment=100_000)
    ordinary, _ = _align(reads, reads.ref, tmp_path / "ordinary")
    monkeypatch.setitem(settings, "memory_limit", None)
    gpu = bwa_gpu_memory(reads.ref, 280)
    # Trigger staging at its floor; a 2G-per-worker budget may fit streaming.
    needed = estimate_mapping_memory(
        reads.ref,
        "bwa",
        threads="2",
        memory="256M",
        samblaster=True,
        reads=280,
        read_length=100,
        gpu_bytes=gpu,
        staged=True,
    ).total
    real_memory = psutil.virtual_memory()

    def memory(budget):
        monkeypatch.setattr(
            psutil,
            "virtual_memory",
            lambda: real_memory._replace(
                total=budget + 2 * GIB, available=budget + 2 * GIB
            ),
        )

    memory(needed + GIB // 32)
    staged_path, staged = _align(reads, reads.ref, tmp_path / "staged", native="auto")
    assert (
        staged.metrics["native_aligner_backend_reason"] == "memory_budget_metal_staged"
    )
    assert set(staged.provenance.params["thread_plan"].values()) == {2}
    assert _samtools("view", staged_path) == _samtools("view", ordinary)
    realigned = api.reads.realign(
        api.ReadsRealignParams(
            input=ordinary,
            r1=Path(reads.r1),
            r2=Path(reads.r2),
            ref=Path(reads.ref),
            outdir=tmp_path / "realigned",
            threads=2,
        )
    )
    assert realigned.metrics["alignment_mode"] == "staged_metal"
    assert Path(reads.r1).is_file() and Path(reads.r2).is_file()
    minimum = estimate_mapping_memory(
        reads.ref,
        "bwa",
        threads="2",
        memory="256M",
        samblaster=True,
        reads=280,
        read_length=100,
        gpu_bytes=gpu,
        staged=True,
    ).total
    memory(minimum - GIB // 32)
    _, cpu = _align(reads, reads.ref, tmp_path / "cpu", native="auto")
    assert cpu.metrics["native_aligner_backend_reason"] == "memory_budget_cpu"
    _, preferred = _align(
        reads, reads.ref, tmp_path / "preferred", native="auto", prefer=True
    )
    assert preferred.metrics["native_aligner_backend_reason"] == "prefer_gpu"
    assert "alignment_mode" not in preferred.metrics


@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_staged_disk_estimate_does_not_double_count_phase_storage(tmp_path):
    reads = prepare_short_reads(tmp_path)
    estimate = estimate_resources(
        "realign",
        input_paths=[reads.r1, reads.r2],
        output_dir=str(tmp_path),
        reference=reads.ref,
        reads=835260415,
        read_length=151,
        threads="3",
        memory="2G",
        gpu_bytes=GIB,
        staged=True,
        extract_fastq=True,
    )
    disks = [row for row in estimate.resources if row.resource == "disk"]
    assert len(disks) == 1
    assert disks[0].estimated_bytes is not None
    # contract: phase maxima plus safety reserve stay below250GiB, not430GiB.
    assert 200 * GIB < disks[0].estimated_bytes < 250 * GIB
    assert "temporary" not in disks[0].components


@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_staged_estimate_includes_extraction_reserve_and_raw_resume_credit(
    tmp_path,
):
    reads = prepare_short_reads(tmp_path)
    options = {
        "input_paths": [reads.r1, reads.r2],
        "output_dir": str(tmp_path),
        "reference": reads.ref,
        "reads": 835260415,
        "read_length": 150,
        "memory": "2G",
        "staged": True,
    }
    one = estimate_resources("realign", threads="3", **options)
    many = estimate_resources("realign", threads="16", **options)
    # More sort workers reserve more memory, even in a staged pipeline.
    for three, sixteen in zip(one.resources, many.resources, strict=True):
        assert three.resource == sixteen.resource
        if three.resource == "memory":
            assert sixteen.estimated_bytes > three.estimated_bytes
        else:
            assert three.estimated_bytes == sixteen.estimated_bytes
            assert three.components == sixteen.components
    workspace = tmp_path / "checkpoint"
    workspace.mkdir()
    raw = workspace / "unsorted.bam"
    sparse_truncate(raw, 80 * GIB)
    (workspace / "alignment.json").write_text("{}", encoding="utf-8", newline="\n")
    resumed = estimate_resources(
        "realign", threads="3", staged_workspace=str(workspace), **options
    )

    def disk(estimate):
        return next(
            row.estimated_bytes for row in estimate.resources if row.resource == "disk"
        )

    assert disk(one) - disk(resumed) == 80 * GIB
    extraction = estimate_resources(
        "realign", threads="3", extract_fastq=True, **options
    )
    assert disk(extraction) >= disk(one)
    compact_reads = tmp_path / "large.bam"
    sparse_truncate(compact_reads, 40 * GIB)
    extraction_peak = estimate_resources(
        "realign",
        input_paths=[str(compact_reads)],
        output_dir=str(tmp_path),
        reference=reads.ref,
        reads=280,
        threads="3",
        memory="2G",
        staged=True,
        extract_fastq=True,
    )
    assert disk(extraction_peak) >= 138 * GIB
    unindexed = prepare_short_reads(tmp_path / "missing-index", bwa_index=False)
    missing = estimate_resources(
        "align",
        input_paths=[unindexed.r1, unindexed.r2],
        output_dir=str(tmp_path),
        reference=unindexed.ref,
        reads=835260415,
        threads="3",
        memory="2G",
        staged=True,
    )
    assert any(
        row.components.get("reference_indexes", 0) > 0
        for row in missing.resources
        if row.resource == "disk"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and mode protection")
@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_rejects_shared_checkpoint_permissions(tmp_path):
    reads = prepare_short_reads(tmp_path, bwa_index=False)
    output = str(tmp_path / "private.bam")
    workspace = workspace_path(output)
    workspace.mkdir(mode=0o755)
    workspace.chmod(0o755)
    with pytest.raises(WGSExtractError, match="0700"):
        run_staged_alignment(
            [["bwa", "mem", reads.ref, reads.r1, reads.r2]],
            output,
            output,
            memory="16M",
            fmt="BAM",
            ref=reads.ref,
            index_suffixes=bwa_index_suffixes("bwa"),
            expected_reads=280,
        )


@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_post_merge_validation_reports_retained_workspace(tmp_path):
    reads = prepare_short_reads(tmp_path)
    output = str(tmp_path / "invalid-count.bam")
    result = results.CommandResult(command="align")
    with results.collecting(result), pytest.raises(WGSExtractError):
        run_streamed_alignment(
            [
                "bwa",
                "mem",
                "-K",
                "100000000",
                "-R",
                read_group("reads"),
                reads.ref,
                reads.r1,
                reads.r2,
            ],
            output,
            threads="2",
            memory="16M",
            fmt="BAM",
            ref=reads.ref,
            duplicates="samblaster",
            staged_mode=True,
            index_suffixes=bwa_index_suffixes("bwa"),
            expected_reads=280,
            exact_reads=999,
        )
    warning = next(w for w in result.warnings if w.code == "staged_alignment_retained")
    assert str(workspace_path(output)) in warning.message
    assert (workspace_path(output) / "parts.json").is_file()


@needs_tools("bwa", "samtools", "samblaster")
def test_issue1206_stream_resume_ignores_extraction_scratch_paths(tmp_path):
    reads = prepare_short_reads(tmp_path, baseline=True)
    baseline = reads.baseline
    output = str(tmp_path / "streamed.bam")

    aligner = [
        "bwa", "mem", "-p", "-K", "100000000", "-R", read_group("reads"),
        Path(reads.ref), "-",
    ]  # fmt: skip
    stream = {"threads": "1", "memory": "16M", "temp_parent": tmp_path}

    def run(staged_output):
        with paired_fastq_stream(baseline, **stream) as extracted:
            run_staged_alignment(
                [*extracted.stages, aligner],
                output,
                staged_output,
                memory="16M",
                fmt="BAM",
                ref=reads.ref,
                index_suffixes=bwa_index_suffixes("bwa"),
                discarded_fastq=extracted.discarded_fastq,
                expected_reads=280,
                chunk_records=7,
            )

    with pytest.raises(WGSExtractError):
        run(str(tmp_path))
    checkpoint = (workspace_path(output) / "parts.json").read_bytes()
    run(output)
    assert (workspace_path(output) / "parts.json").read_bytes() == checkpoint
    assert len(_samtools("view", output).splitlines()) == 280
    with baseline.open("ab") as bam:
        bam.write(b"\n")
    with pytest.raises(WGSExtractError, match="checkpoint inputs/settings changed"):
        run(output)


@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_owned_fastqs_retire_only_after_validated_alignment(tmp_path):
    reads = prepare_short_reads(tmp_path, baseline=True)
    expected = _samtools("view", reads.baseline)
    owned = (reads.r1, reads.r2)
    with pytest.raises(WGSExtractError):
        run_staged_alignment(
            [["bwa", "mem", str(tmp_path / "missing-reference"), *owned]],
            str(tmp_path / "failed.bam"),
            str(tmp_path / "failed.bam"),
            memory="16M",
            fmt="BAM",
            ref=reads.ref,
            index_suffixes=bwa_index_suffixes("bwa"),
            retire_fastqs=owned,
            expected_reads=280,
        )
    assert all(Path(path).is_file() for path in owned)
    output = str(tmp_path / "owned.bam")
    run_staged_alignment(
        [
            [
                "bwa",
                "mem",
                "-K",
                "100000000",
                "-t",
                "2",
                "-R",
                read_group("reads"),
                reads.ref,
                *owned,
            ]
        ],
        output,
        output,
        memory="16M",
        fmt="BAM",
        ref=reads.ref,
        index_suffixes=bwa_index_suffixes("bwa"),
        retire_fastqs=owned,
        chunk_records=7,
        expected_reads=280,
    )
    assert not any(Path(path).exists() for path in owned)
    assert _samtools("view", output) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cancellation")
@needs_tools("samtools", "samblaster")
def test_issue872_cancelled_staged_worker_reaps_its_sort_child(tmp_path):
    samtools = get_tool_path("samtools")
    assert samtools is not None
    output = str(tmp_path / "resumed.bam")
    workspace = workspace_path(output)
    workspace.mkdir(mode=0o700)
    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "wgsextract_cli.core.staged_alignment",
            "mark",
            "--workspace",
            str(workspace),
            "--samtools",
            samtools,
            "--memory",
            "16M",
            "--chunk-records",
            "1000",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    child_pid = None
    try:
        assert worker.stdin is not None
        worker.stdin.write(
            b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:1000\n@RG\tID:r\tSM:r\n"
            b"read\t4\t*\t0\t0\t*\t*\t0\t0\tA\tF\tRG:Z:r\n"
        )
        worker.stdin.flush()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            children = psutil.Process(worker.pid).children()
            if children:
                child_pid = children[0].pid
                break
            if worker.poll() is not None:
                break
            time.sleep(0.01)
        assert child_pid is not None
        with pytest.raises(WGSExtractError, match="waiting for lock"):
            run_staged_alignment(
                [], output, output, memory="16M", fmt="BAM", ref="",
                index_suffixes=(), expected_reads=1,
            )  # fmt: skip
        os.killpg(worker.pid, signal.SIGTERM)
        worker.wait(timeout=10)
        assert not psutil.pid_exists(child_pid)
    finally:
        if worker.poll() is None:
            os.killpg(worker.pid, signal.SIGKILL)
            worker.wait()
        if child_pid and psutil.pid_exists(child_pid):
            psutil.Process(child_pid).kill()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cancellation")
@needs_tools("samtools")
def test_issue872_event_cancellation_reaps_staged_sort_child(tmp_path):
    samtools = get_tool_path("samtools")
    assert samtools
    header = tmp_path / "input.sam"
    header.write_text(
        "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:1000\n@RG\tID:r\tSM:r\n"
        "read\t4\t*\t0\t0\t*\t*\t0\t0\tA\tF\tRG:Z:r\n",
        encoding="utf-8",
        newline="\n",
    )
    cancel = threading.Event()
    observed = []
    done = threading.Event()

    def watch():
        while not done.wait(0.01):
            for child in psutil.Process().children(recursive=True):
                try:
                    if (
                        child.name().startswith("samtools")
                        and "sort" in child.cmdline()
                    ):
                        observed.append(child.pid)
                        cancel.set()
                        return
                except psutil.Error:
                    pass

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        with (
            header.open("rb") as source,
            pytest.raises(WGSExtractError, match="cancelled"),
        ):
            run_pipeline(
                [
                    [
                        sys.executable,
                        "-c",
                        "import sys,time;sys.stdout.buffer.write(sys.stdin.buffer.read());"
                        "sys.stdout.buffer.flush();time.sleep(20)",
                    ],
                    [
                        sys.executable,
                        "-m",
                        "wgsextract_cli.core.staged_alignment",
                        "mark",
                        "--workspace",
                        tmp_path,
                        "--samtools",
                        samtools,
                        "--memory",
                        "16M",
                        "--chunk-records",
                        "1000",
                    ],
                ],
                stdin=source,
                cancel_event=cancel,
                stderr_dir=tmp_path,
            )
        assert observed
        assert all(not psutil.pid_exists(pid) for pid in observed)
    finally:
        done.set()
        thread.join(timeout=2)
