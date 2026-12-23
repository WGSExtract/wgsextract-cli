import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.prepared_data import sparse_truncate
from tests.test_alignment_commands import _samtools
from tests.test_native_aligners import _prepared_short_reads
from tests.test_staged_alignment import (
    _REAL_PYTHON,
    _align,
    _InProcessWorkerProcess,
    _stage_reads,
)
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.commands._extract_helpers import paired_fastq_stream
from wgsextract_cli.commands.alignment.short_reads import bwa_index_suffixes
from wgsextract_cli.commands.reads.align import read_group, run_streamed_alignment
from wgsextract_cli.core import process_registry, results
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.resource_estimates import estimate_resources
from wgsextract_cli.core.staged_alignment import (
    run_staged_alignment,
    staged_output_directory,
    workspace_path,
)
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)


@pytest.fixture
def _in_process_staged_worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Opt-in threaded staged worker for tests that don't exercise real worker subprocess lifecycle."""
    real_spawn = process_registry.ProcessRegistry.spawn
    real_terminate_trees = process_registry.terminate_trees
    active_workers: list[_InProcessWorkerProcess] = []

    def safe_terminate_trees(processes: Sequence[Any]) -> None:
        fakes = [p for p in processes if isinstance(p, _InProcessWorkerProcess)]
        real = [p for p in processes if not isinstance(p, _InProcessWorkerProcess)]
        for worker in fakes:
            worker.terminate()
        if real:
            real_terminate_trees(real)
        for worker in fakes:
            worker._thread.join(timeout=10)

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[object],
        **kwargs: Any,
    ) -> Any:
        if (
            not kwargs.get("shell")
            and isinstance(command, (list, tuple))
            and len(command) >= 4
        ):
            parts = [str(part) for part in command]
            if kwargs.get("env") is not None and not os.path.isabs(parts[0]):
                return real_spawn(self, key, command, **kwargs)
            if (
                parts[1:3] == ["-m", "wgsextract_cli.core.staged_alignment"]
                and "--worker-ticket" in parts
            ):
                try:
                    is_python = Path(parts[0]).resolve() == _REAL_PYTHON
                except OSError:
                    is_python = False
                if is_python:
                    stdin_obj: Any = kwargs.get("stdin")
                    stdin_fd: int | None = None
                    if stdin_obj is not None and hasattr(stdin_obj, "fileno"):
                        stdin_fd = os.dup(stdin_obj.fileno())
                    elif isinstance(stdin_obj, int) and stdin_obj >= 0:
                        stdin_fd = os.dup(stdin_obj)
                    worker = _InProcessWorkerProcess(
                        parts,
                        parts[3:],
                        stdin_fd=stdin_fd,
                        stderr_target=kwargs.get("stderr"),
                    )
                    active_workers.append(worker)
                    return worker
        return real_spawn(self, key, command, **kwargs)

    monkeypatch.setattr(process_registry, "terminate_trees", safe_terminate_trees)
    monkeypatch.setattr(core_utils, "terminate_trees", safe_terminate_trees)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)
    try:
        yield
    finally:
        for worker in active_workers:
            if worker._thread.is_alive():
                worker.terminate()
            worker._thread.join(timeout=10)
            assert not worker._thread.is_alive()


@pytest.fixture(scope="module")
def _staged_bwa_baseline(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "staged-recovery-baseline")
    root = cache_dir / "v1"
    records_file = root / "records.sam"
    header_file = root / "with_header.sam"
    ready = root / "complete"
    if not ready.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"v1.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not ready.is_file():
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                try:
                    with pytest.MonkeyPatch.context() as mp:
                        install_tool_version_cache(mp)
                        reads = _prepared_short_reads(staging, index_bwa=True)
                        baseline, _ = _align(reads, reads.ref, staging / "baseline")
                    (staging / "records.sam").write_text(
                        _samtools("view", baseline), encoding="utf-8"
                    )
                    (staging / "with_header.sam").write_text(
                        _samtools("view", "-h", baseline), encoding="utf-8"
                    )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
    return (
        records_file.read_text(encoding="utf-8"),
        header_file.read_text(encoding="utf-8"),
    )


@pytest.mark.parametrize(
    ("replaced", "hardlinks", "different_case"),
    [
        (False, True, False),
        (True, True, False),
        (False, False, False),
        (True, False, False),
        pytest.param(False, True, True, id="case-distinct-recovery"),
    ],
)
def test_issue1724_reclaims_abandoned_publish_files_without_touching_live_runs(
    tmp_path: Path,
    replaced: bool,
    hardlinks: bool,
    different_case: bool,
) -> None:
    output = tmp_path / "aligned.bam"
    output.write_bytes(b"previous alignment")
    retry = output.with_name("Aligned.bam") if different_case else output
    if different_case:
        if retry.exists():
            pytest.skip("requires a case-sensitive filesystem")
        retry.write_bytes(b"another alignment")
    index = Path(f"{output}.bai")
    index.write_bytes(b"previous index")
    parts = workspace_path(str(output))
    parts.mkdir()
    checkpoint = parts / "parts.json"
    checkpoint.write_text("validated checkpoint", encoding="utf-8")
    script = """
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.staged_alignment import staged_output_directory

target = Path(sys.argv[1])
replace = os.replace
with staged_output_directory(target) as work:
    def interrupt(source, destination):
        if Path(destination) == target:
            if sys.argv[2] == "True":
                replace(source, destination)
            os._exit(0)
        replace(source, destination)
    link = nullcontext() if sys.argv[3] == "True" else patch.object(os, "link", side_effect=OSError)
    with patch.object(os, "replace", interrupt), link:
        with atomic_output(target, staging_directory=work, preserve_permissions=True) as staged:
            partial = Path(staged)
            partial.write_bytes(b"partial output")
            Path(f"{staged}.bai").write_bytes(b"new index")
            print(partial, flush=True)
            sys.stdin.buffer.read(1)
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(output), str(replaced), str(hardlinks)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            path = child.stdout.readline().strip()
            assert path
            partial = Path(path)
            with pytest.raises(WGSExtractError, match="waiting for lock"):
                with staged_output_directory(output):
                    pytest.fail("another run still owns the staging directory")
            with staged_output_directory(tmp_path / "other.bam"):
                assert partial.read_bytes() == b"partial output"
        finally:
            child.stdin.close()
            child.wait(timeout=10)

    assert output.read_bytes() == (
        b"partial output" if replaced else b"previous alignment"
    )
    with staged_output_directory(retry) as work:
        assert not partial.exists()
        assert work != partial.parent
        if replaced:
            assert not index.exists()
        else:
            assert index.read_bytes() == b"previous index"
        assert checkpoint.read_text(encoding="utf-8") == "validated checkpoint"
    if different_case:
        assert retry.read_bytes() == b"another alignment"
    assert not work.exists()


@needs_tools("bwa", "samtools", "samblaster")
@pytest.mark.usefixtures("_in_process_staged_worker")
def test_issue1130_fast_staged_raw_checkpoint_keeps_records_and_budgets_more_disk(
    tmp_path, monkeypatch
):
    # #2075: The 27 GiB unknown-read-count reserve exceeded the 16 GB /tmp tmpfs.
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: usage._replace(free=4 * 1024**3)
    )
    read_count = 280
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    mapper = [
        "bwa", "mem", "-t", "1", "-R", read_group("reads"),
        Path(reads.ref), Path(reads.r1), Path(reads.r2),
    ]  # fmt: skip
    records = []
    raw_sizes: list[int] = []
    disk = []
    for profile in ("default", "fast"):
        output = str(tmp_path / f"{profile}.cram")
        workspace = run_staged_alignment(
            [mapper],
            output,
            output,
            memory="16M",
            fmt="CRAM",
            ref=reads.ref,
            index_suffixes=bwa_index_suffixes("bwa"),
            expected_reads=read_count,
            output_profile=profile,
        )
        alignment = json.loads(
            (workspace / "alignment.json").read_text(encoding="utf-8")
        )
        raw_sizes.append(alignment["output"]["bytes"])
        parts = json.loads((workspace / "parts.json").read_text(encoding="utf-8"))
        assert parts["complete"] and parts["records"] == read_count
        decoded = _samtools("view", "-T", reads.ref, output).splitlines()
        assert len(decoded) == read_count
        records.append(decoded)

        estimate = estimate_resources(
            "align",
            input_paths=[reads.r1, reads.r2],
            output_dir=str(tmp_path),
            reference=reads.ref,
            reads=read_count,
            staged=True,
            output_format="CRAM",
            output_profile=profile,
        )
        needed = next(
            row.estimated_bytes for row in estimate.resources if row.resource == "disk"
        )
        assert needed is not None
        disk.append(needed)

    default_raw, fast_raw = raw_sizes
    assert records[0] == records[1]
    assert default_raw == fast_raw
    assert disk[0] == disk[1]
    assert default_raw <= disk[0]


@needs_tools("bwa", "samtools", "samblaster")
@pytest.mark.usefixtures("_in_process_staged_worker")
def test_issue1206_bwa_resume_ignores_changed_mem2_sidecar(
    tmp_path, _staged_bwa_baseline
):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    baseline_records, _ = _staged_bwa_baseline
    unused = Path(reads.ref + ".0123")
    unused.write_bytes(b"mem2 index")
    with pytest.raises(WGSExtractError):
        _stage_reads(tmp_path, reads, staged_output=str(tmp_path))
    workspace = workspace_path(str(tmp_path / "staged.bam"))
    checkpoint = (workspace / "parts.json").read_bytes()

    unused.write_bytes(b"changed mem2 index")
    _stage_reads(tmp_path, reads)

    assert (workspace / "parts.json").read_bytes() == checkpoint
    assert _samtools("view", tmp_path / "staged.bam") == baseline_records


@pytest.mark.parametrize("index_suffix", [".0123", ".bwt.2bit.64"])
@needs_tools("bwa", "bwa-mem2", "samtools", "samblaster")
@pytest.mark.usefixtures("_in_process_staged_worker")
def test_issue1206_resume_rejects_same_size_edit_outside_sampled_index_blocks(
    tmp_path, index_suffix
):
    reads = _prepared_short_reads(tmp_path, index_mem2=True)
    index = Path(reads.ref + index_suffix)
    # Extend the real index, leaving the part the mapper loads unchanged.
    sparse_truncate(index, 128 * 1024**2)
    with pytest.raises(WGSExtractError):
        _stage_reads(tmp_path, reads, aligner="bwa-mem2", staged_output=str(tmp_path))
    workspace = workspace_path(str(tmp_path / "staged.bam"))
    assert json.loads((workspace / "parts.json").read_text(encoding="utf-8"))[
        "complete"
    ]
    before = index.stat()

    with index.open("r+b") as stream:
        stream.seek(32 * 1024**2)  # In the gap between the first and middle blocks.
        stream.write(b"\xff")
    os.utime(index, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
    assert index.stat().st_size == before.st_size
    with pytest.raises(WGSExtractError, match="checkpoint inputs/settings changed"):
        _stage_reads(tmp_path, reads, aligner="bwa-mem2")


@needs_tools("bwa", "samtools", "samblaster")
def test_issue1206_stream_resume_still_warns_about_discarded_reads(
    tmp_path, _staged_bwa_baseline
):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _, baseline_with_header = _staged_bwa_baseline
    bam = sam_to_bam(
        [
            *baseline_with_header.splitlines(),
            "extra\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII",
        ],
        tmp_path / "mixed.bam",
    )
    output = str(tmp_path / "recovered.bam")
    aligner = ["bwa", "mem", "-p", "-R", read_group("reads"), Path(reads.ref), "-"]

    def run(staged_output):
        with paired_fastq_stream(
            bam, threads="1", memory="16M", temp_parent=tmp_path
        ) as extracted:
            run_staged_alignment(
                [*extracted.stages, aligner],
                output,
                staged_output,
                memory="16M",
                fmt="BAM",
                ref=reads.ref,
                index_suffixes=bwa_index_suffixes("bwa"),
                discarded_fastq=extracted.discarded_fastq,
                expected_reads=281,
            )

    initial = results.CommandResult(command="realign")
    with results.collecting(initial), pytest.raises(WGSExtractError):
        run(str(tmp_path))  # Encoding cannot write BAM to a directory.
    assert not list(tmp_path.glob(".collate_*"))
    workspace = workspace_path(output)
    checkpoint = (workspace / "parts.json").read_bytes()

    result = results.CommandResult(command="realign")
    with results.collecting(result):
        run(output)

    assert (workspace / "parts.json").read_bytes() == checkpoint
    warnings = [w for w in result.warnings if w.code == "paired_fastq_discarded_reads"]
    assert len(warnings) == 1 and warnings[0].details["reads"] == 1
    assert any(w.code == warnings[0].code for w in initial.warnings)
    assert len(_samtools("view", output).splitlines()) == 280

    streamed = results.CommandResult(command="realign")
    with (
        results.collecting(streamed),
        paired_fastq_stream(
            bam, threads="1", memory="16M", temp_parent=tmp_path
        ) as extracted,
    ):
        run_streamed_alignment(
            aligner,
            str(tmp_path / "ordinary.bam"),
            threads="1",
            memory="16M",
            fmt="BAM",
            ref=reads.ref,
            duplicates="samblaster",
            upstream=extracted.stages,
            discarded_fastq=extracted.discarded_fastq,
        )
    assert [
        w.details["reads"] for w in streamed.warnings if w.code == warnings[0].code
    ] == [1]


@pytest.mark.skipif(sys.platform == "win32", reason="Metal workspace uses POSIX files")
def test_cpu_switch_removes_only_owned_partial_under_worker_lock(tmp_path):
    from wgsextract_cli.core.file_lock import exclusive_lock
    from wgsextract_cli.core.staged_alignment import discard_partial_mapping

    workspace = workspace_path(str(tmp_path / "sample.bam"))
    workspace.mkdir(mode=0o700)
    other = workspace / "keep.bam"
    other.write_bytes(b"keep")
    partial = workspace / "unsorted.partial.bam"
    partial.write_bytes(b"unfinished")
    discard_partial_mapping(workspace)
    assert partial.is_file()  # No worker ticket.
    ticket = workspace / "worker-ticket"
    ticket.write_text("0123456789abcdef" * 2, encoding="ascii")
    partial.unlink()
    partial.symlink_to(other)
    discard_partial_mapping(workspace)
    assert partial.is_symlink()
    partial.unlink()
    partial.write_bytes(b"unfinished")
    with exclusive_lock(workspace.with_name(workspace.name + "-worker")):
        with pytest.raises(WGSExtractError, match="lock"):
            discard_partial_mapping(workspace)
        assert partial.is_file()
    discard_partial_mapping(workspace)
    assert not partial.exists()
    assert other.read_bytes() == b"keep" and ticket.is_file()
