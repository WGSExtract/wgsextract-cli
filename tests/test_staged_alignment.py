import argparse
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.htslib_helpers import needs_tools, write_fasta
from tests.prepared_data import sparse_truncate
from tests.realign_fixtures import (
    prepare_short_reads,
    realign_session_cache_root,
)
from tests.realign_fixtures import (
    reuse_realign_tool_versions as reuse_realign_tool_versions,
)
from tests.test_alignment_commands import _samtools, _short_reads
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli import api
from wgsextract_cli.commands._extract_helpers import paired_fastq_stream
from wgsextract_cli.commands.alignment.short_reads import bwa_index_suffixes
from wgsextract_cli.commands.reads.align import read_group, run_streamed_alignment
from wgsextract_cli.core import native_aligners, process_registry, results
from wgsextract_cli.core import staged_alignment as staged_alignment_mod
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.alignment.memory import bwa_gpu_memory, estimate_mapping_memory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_tools import is_pixi_tool_command
from wgsextract_cli.core.resource_estimates import estimate_resources
from wgsextract_cli.core.staged_alignment import run_staged_alignment, workspace_path
from wgsextract_cli.core.utils import WGSExtractError, run_pipeline

pytestmark = pytest.mark.usefixtures("reuse_realign_tool_versions")

GIB = 1024**3


_REAL_PYTHON = Path(sys.executable).resolve()


class _InProcessWorkerProcess:
    """Popen-compatible handle running staged_alignment mark/merge in a thread.

    Never registered with OS process-group cleanup; cancellation is cooperative
    via ``_cancel_event`` and every thread is joined before fixture teardown.
    """

    def __init__(
        self,
        args: list[str],
        argv: list[str],
        *,
        stdin_fd: int | None,
        stderr_target: object,
    ) -> None:
        self.args = args
        # Positive PID so progress.process_cpu_seconds() works without
        # ValueError; safe_terminate_trees intercepts _InProcessWorkerProcess
        # before any OS process-group cleanup can inspect self.pid.
        self.pid = os.getpid()
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._stderr_target = stderr_target
        self._cancel_event = threading.Event()
        self._registry = process_registry.ProcessRegistry()
        self._thread = threading.Thread(
            target=self._run, args=(argv, stdin_fd), daemon=True
        )
        self._thread.start()

    def _run(self, argv: list[str], stdin_fd: int | None) -> None:
        handed_off = False
        try:
            options = staged_alignment_mod._parse_worker_args(argv)
            handed_off = True
            staged_alignment_mod._run_worker_action(
                options,
                input_fd=stdin_fd,
                cancel_event=self._cancel_event,
                registry=self._registry,
            )
            self.returncode = 0
        except BaseException as exc:
            self.returncode = 1
            msg = f"{exc}\n".encode("utf-8", errors="replace")
            target: Any = self._stderr_target
            if hasattr(target, "write"):
                try:
                    target.write(msg)
                    if hasattr(target, "flush"):
                        target.flush()
                except OSError:
                    pass
        finally:
            if stdin_fd is not None and not handed_off:
                try:
                    os.close(stdin_fd)
                except OSError:
                    pass

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: object, **_kwargs: object) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self._cancel_event.set()
        self._registry.cancel()

    def kill(self) -> None:
        self._cancel_event.set()
        self._registry.cancel()


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)


@pytest.fixture(autouse=True)
def _in_process_staged_worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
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
        parts = [str(part) for part in command]
        if (
            len(parts) >= 4
            and parts[1:3] == ["-m", "wgsextract_cli.core.staged_alignment"]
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


def _copy_and_rebase_workspace(
    source: Path, dest: Path, old_ref: str, new_ref: str
) -> None:
    shutil.copytree(source, dest)
    if os.name == "posix":
        dest.chmod(0o700)
    state_path = dest / "alignment.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract"]["indexes"] = {
        (new_ref + key[len(old_ref) :] if key.startswith(old_ref) else key): value
        for key, value in state["contract"]["indexes"].items()
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")


@pytest.fixture(scope="module")
def _short_reads_baseline(tmp_path_factory: pytest.TempPathFactory):
    root = realign_session_cache_root(tmp_path_factory) / "staged-short-reads-baseline"
    marker = root / ".complete"
    if not marker.is_file():
        root.parent.mkdir(parents=True, exist_ok=True)
        with build_lock(str(root) + ".lock"):
            if not marker.is_file():
                staging = root.with_name(".staged-short-reads-baseline.staging")
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(root, ignore_errors=True)
                staging.mkdir(parents=True)
                try:
                    with pytest.MonkeyPatch.context() as mp:
                        install_tool_version_cache(mp)
                        reads = prepare_short_reads(staging, baseline=True)
                    expected = _samtools("view", reads.baseline)
                    (staging / ".expected.sam").write_text(expected, encoding="utf-8")
                    (staging / ".genome.txt").write_text(reads.genome, encoding="utf-8")
                    (staging / ".complete").write_text("ok\n", encoding="utf-8")
                    os.replace(staging, root)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
    reads = argparse.Namespace(
        genome=(root / ".genome.txt").read_text(encoding="utf-8"),
        ref=str(root / "ref" / "ref.fa"),
        r1=str(root / "reads_R1.fq"),
        r2=str(root / "reads_R2.fq"),
        baseline=root / "baseline" / "reads_aligned.bam",
    )
    expected = (root / ".expected.sam").read_text(encoding="utf-8")
    return reads, expected


def _copy_short_reads(base_reads, dest: Path):
    r1 = dest / "reads_R1.fq"
    r2 = dest / "reads_R2.fq"
    shutil.copy2(base_reads.r1, r1)
    shutil.copy2(base_reads.r2, r2)
    baseline = None
    if base_reads.baseline is not None:
        baseline = dest / Path(base_reads.baseline).name
        shutil.copy2(base_reads.baseline, baseline)
        bai = Path(f"{base_reads.baseline}.bai")
        if bai.is_file():
            shutil.copy2(bai, Path(f"{baseline}.bai"))
    return type(base_reads)(
        genome=base_reads.genome,
        ref=base_reads.ref,
        r1=str(r1),
        r2=str(r2),
        baseline=baseline,
    )


@pytest.fixture(scope="module")
def _staged_index_checkpoints(tmp_path_factory: pytest.TempPathFactory):
    root = realign_session_cache_root(tmp_path_factory) / "staged-index-checkpoints"
    cache: dict[str, tuple[Path, Any, Path]] = {}

    def get(aligner: str):
        if aligner not in cache:
            base = root / aligner
            marker = base / ".complete"
            if not marker.is_file():
                root.mkdir(parents=True, exist_ok=True)
                with build_lock(str(base) + ".lock"):
                    if not marker.is_file():
                        staging = root / f".{aligner}.staging"
                        shutil.rmtree(staging, ignore_errors=True)
                        shutil.rmtree(base, ignore_errors=True)
                        staging.mkdir(parents=True)
                        try:
                            reads = prepare_short_reads(
                                staging,
                                bwa_index=(aligner == "bwa"),
                                mem2_index=(aligner == "bwa-mem2"),
                            )
                            with pytest.raises(WGSExtractError):
                                _stage_reads(
                                    staging,
                                    reads,
                                    aligner=aligner,
                                    staged_output=str(staging),
                                    chunks=100,
                                )
                            ws = workspace_path(str(staging / "staged.bam"))
                            shutil.move(str(ws), str(staging / "workspace"))
                            old_ref = reads.ref
                            new_ref = str(base / "ref" / "ref.fa")
                            state_path = staging / "workspace" / "alignment.json"
                            state = json.loads(state_path.read_text(encoding="utf-8"))
                            state["contract"]["indexes"] = {
                                (
                                    new_ref + key[len(old_ref) :]
                                    if key.startswith(old_ref)
                                    else key
                                ): value
                                for key, value in state["contract"]["indexes"].items()
                            }
                            state_path.write_text(json.dumps(state), encoding="utf-8")
                            (staging / ".genome.txt").write_text(
                                reads.genome, encoding="utf-8"
                            )
                            (staging / ".complete").write_text("ok\n", encoding="utf-8")
                            os.replace(staging, base)
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            reads = argparse.Namespace(
                genome=(base / ".genome.txt").read_text(encoding="utf-8"),
                ref=str(base / "ref" / "ref.fa"),
                r1=str(base / "reads_R1.fq"),
                r2=str(base / "reads_R2.fq"),
            )
            cache[aligner] = (base, reads, base / "workspace")
        return cache[aligner]

    return get


@pytest.fixture(scope="module")
def _duplicated_reads_baseline(tmp_path_factory: pytest.TempPathFactory):
    root = realign_session_cache_root(tmp_path_factory) / "staged-duplicated-reads"
    base = root / "base"
    base_marker = base / ".complete"
    if not base_marker.is_file():
        root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(base) + ".lock"):
            if not base_marker.is_file():
                staging = root / ".base.staging"
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(base, ignore_errors=True)
                staging.mkdir(parents=True)
                try:
                    with pytest.MonkeyPatch.context() as mp:
                        install_tool_version_cache(mp)
                        reads = prepare_short_reads(staging, bwa_index=False)
                        ref = str(
                            write_fasta(
                                staging / "ref/duplicated.fa",
                                {"chr1": reads.genome, "chr2": reads.genome},
                            )
                        )
                        ordinary, _ = _align(reads, ref, staging / "ordinary")
                    expected = _samtools("view", ordinary)
                    (staging / ".expected.sam").write_text(expected, encoding="utf-8")
                    (staging / ".genome.txt").write_text(reads.genome, encoding="utf-8")
                    (staging / ".complete").write_text("ok\n", encoding="utf-8")
                    os.replace(staging, base)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
    reads = argparse.Namespace(
        genome=(base / ".genome.txt").read_text(encoding="utf-8"),
        ref=str(base / "ref" / "ref.fa"),
        r1=str(base / "reads_R1.fq"),
        r2=str(base / "reads_R2.fq"),
    )
    ref = str(base / "ref" / "duplicated.fa")
    expected = (base / ".expected.sam").read_text(encoding="utf-8")
    workspaces: dict[tuple[str, str], Path] = {}

    def marked_workspace(threads: str, compression_threads: str) -> Path:
        key = (threads, compression_threads)
        if key not in workspaces:
            ws_dir = root / f"stage-{threads}-{compression_threads}"
            marker = ws_dir / ".complete"
            if not marker.is_file():
                with build_lock(str(ws_dir) + ".lock"):
                    if not marker.is_file():
                        staging = (
                            root / f".stage-{threads}-{compression_threads}.staging"
                        )
                        shutil.rmtree(staging, ignore_errors=True)
                        shutil.rmtree(ws_dir, ignore_errors=True)
                        staging.mkdir(parents=True)
                        try:
                            staged = str(staging / "parts.bam")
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
                                    str(staging),
                                    memory="16M",
                                    fmt="BAM",
                                    ref=ref,
                                    index_suffixes=bwa_index_suffixes("bwa"),
                                    threads=threads,
                                    compression_threads=compression_threads,
                                    chunk_records=40,
                                    expected_reads=280,
                                )
                            ws = workspace_path(staged)
                            shutil.move(str(ws), str(staging / "workspace"))
                            (staging / ".complete").write_text("ok\n", encoding="utf-8")
                            os.replace(staging, ws_dir)
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            workspaces[key] = ws_dir / "workspace"
        return workspaces[key]

    return reads, ref, expected, marked_workspace


@pytest.fixture(scope="module")
def _streamed_staged_checkpoint(
    tmp_path_factory: pytest.TempPathFactory, _short_reads_baseline
):
    """Session-shared marked workspace for staged CRAM profile & post-merge checks."""
    reads, expected = _short_reads_baseline
    root = realign_session_cache_root(tmp_path_factory) / "staged-streamed-checkpoint"

    def get() -> tuple[Any, str, Path]:
        marker = root / ".complete"
        if not marker.is_file():
            root.parent.mkdir(parents=True, exist_ok=True)
            with build_lock(str(root) + ".lock"):
                if not marker.is_file():
                    staging = root.with_name(".staged-streamed-checkpoint.staging")
                    shutil.rmtree(staging, ignore_errors=True)
                    shutil.rmtree(root, ignore_errors=True)
                    staging.mkdir(parents=True)
                    try:
                        staged = str(staging / "staged.cram")
                        with pytest.raises(WGSExtractError):
                            run_staged_alignment(
                                [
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
                                    ]
                                ],
                                staged,
                                str(staging),
                                memory="16M",
                                fmt="CRAM",
                                ref=reads.ref,
                                index_suffixes=bwa_index_suffixes("bwa"),
                                threads="2",
                                expected_reads=280,
                            )
                        ws = workspace_path(staged)
                        shutil.move(str(ws), str(staging / "workspace"))
                        (staging / ".complete").write_text("ok\n", encoding="utf-8")
                        os.replace(staging, root)
                    except BaseException:
                        shutil.rmtree(staging, ignore_errors=True)
                        raise
        return reads, expected, root / "workspace"

    return get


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


def _stage_reads(tmp_path, reads, *, aligner="bwa", staged_output=None, chunks=40):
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
def test_issue1206_pixi_wrapped_samtools_writes_indexed_bam(
    tmp_path, _short_reads_baseline, monkeypatch
):
    pixi = shutil.which("pixi")
    if not pixi:
        pytest.skip("Pixi required to test the tool fallback")
    bwa = get_tool_path("bwa")
    reads, expected = _short_reads_baseline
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
def test_issue1206_resume_ignores_file_named_like_thread_count(
    tmp_path, _short_reads_baseline, _staged_index_checkpoints, monkeypatch
):
    _, expected = _short_reads_baseline
    base_dir, base_reads, base_workspace = _staged_index_checkpoints("bwa")
    shutil.copytree(base_dir / "ref", tmp_path / "ref")
    shutil.copy2(base_dir / "reads_R1.fq", tmp_path / "reads_R1.fq")
    shutil.copy2(base_dir / "reads_R2.fq", tmp_path / "reads_R2.fq")
    reads = argparse.Namespace(
        genome=base_reads.genome,
        ref=str(tmp_path / "ref" / "ref.fa"),
        r1=str(tmp_path / "reads_R1.fq"),
        r2=str(tmp_path / "reads_R2.fq"),
    )
    workspace = workspace_path(str(tmp_path / "staged.bam"))
    _copy_and_rebase_workspace(base_workspace, workspace, base_reads.ref, reads.ref)
    checkpoint = (workspace / "parts.json").read_bytes()

    monkeypatch.chdir(tmp_path)
    Path("1").write_text("not a pipeline input", encoding="utf-8")
    _stage_reads(tmp_path, reads, chunks=100)

    assert (workspace / "parts.json").read_bytes() == checkpoint
    assert _samtools("view", tmp_path / "staged.bam") == expected

    # The same resume must reject changes to a real FASTQ argument.
    with Path(reads.r1).open("a", encoding="utf-8") as fastq:
        fastq.write("\n")
    with pytest.raises(WGSExtractError, match="checkpoint inputs/settings changed"):
        _stage_reads(tmp_path, reads, chunks=100)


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
    _copy_and_rebase_workspace(base_workspace, workspace, base_reads.ref, reads.ref)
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
        _stage_reads(tmp_path, reads, aligner=aligner, chunks=100)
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
            chunk_records=40,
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
    assert len(checkpoint["parts"]) >= 4
    assert checkpoint["records"] == len(expected.splitlines())
    assert result.metrics["alignment_mode"] == "staged_metal"


@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_intermediate_merge_consolidates_parts_above_fan_in(
    tmp_path, _duplicated_reads_baseline, monkeypatch
):
    reads, ref, expected, marked_workspace = _duplicated_reads_baseline
    output = str(tmp_path / "parts.bam")
    workspace = workspace_path(output)
    shutil.copytree(marked_workspace("1", "1"), workspace)
    if os.name == "posix":
        workspace.chmod(0o700)
    original_parts = [
        p["name"]
        for p in json.loads((workspace / "parts.json").read_text(encoding="utf-8"))[
            "parts"
        ]
    ]
    assert len(original_parts) >= 4
    monkeypatch.setattr(staged_alignment_mod, "samtools_merge_budget", lambda: 3)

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
        fmt="BAM",
        ref=ref,
        index_suffixes=bwa_index_suffixes("bwa"),
        threads="1",
        compression_threads="1",
        chunk_records=40,
        expected_reads=280,
    )

    checkpoint = json.loads((workspace / "parts.json").read_text(encoding="utf-8"))
    consolidated = [p["name"] for p in checkpoint["parts"]]
    assert consolidated and all(name.startswith("merge-") for name in consolidated)
    assert all(not (workspace / old).exists() for old in original_parts)
    actual = _samtools("view", output)
    assert actual == expected
    assert "\tzI:" not in actual


def test_mark_worker_closes_input_fd_on_stale_ticket(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    staged_alignment_mod._worker_ticket_path(workspace).write_text(
        "current-ticket", encoding="ascii", newline="\n"
    )
    options = staged_alignment_mod._parse_worker_args(
        [
            "mark",
            "--workspace",
            str(workspace),
            "--samtools",
            "samtools",
            "--worker-ticket",
            "stale-ticket",
        ]
    )
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(WGSExtractError, match="ownership changed"):
            staged_alignment_mod._run_worker_action(options, input_fd=read_fd)
        with pytest.raises(OSError) as fstat_exc:
            os.fstat(read_fd)
        assert fstat_exc.value.errno == errno.EBADF
        with pytest.raises((BrokenPipeError, OSError)) as write_exc:
            os.write(write_fd, b"x")
        assert write_exc.value.errno in (errno.EPIPE, errno.EINVAL)
    finally:
        os.close(write_fd)


@needs_tools("samtools")
def test_real_mark_subprocess_streams_multiple_chunks(tmp_path: Path) -> None:
    """Real `staged_alignment mark` subprocess must keep stdin open across chunk seals."""
    samtools = get_tool_path("samtools")
    assert samtools is not None
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    sam_input = (
        b"@HD\tVN:1.6\n"
        b"@SQ\tSN:chr1\tLN:1000\n"
        b"@RG\tID:r\tSM:r\n"
        b"read1\t0\tchr1\t10\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:r\n"
        b"read2\t0\tchr1\t20\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:r\n"
        b"read3\t0\tchr1\t30\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:r\n"
    )
    # Omit --worker-ticket so this runs the real CLI subprocess, never the in-process fake.
    proc = subprocess.run(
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
            "1",
        ],
        input=sam_input,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    manifest = json.loads((workspace / "parts.json").read_text(encoding="utf-8"))
    assert manifest["records"] == 3
    assert len(manifest["parts"]) == 3
    for part in manifest["parts"]:
        part_file = workspace / part["name"]
        assert part_file.is_file()
        assert part["records"] == 1
        assert len(_samtools("view", part_file).splitlines()) == 1


def test_in_process_merge_worker_cancellation_kills_blocked_child(
    tmp_path: Path,
) -> None:
    """Cancelling an in-process merge worker whose child holds stdout open
    without writing must kill the child process and join cleanly."""
    from wgsextract_cli.core.pixi_tools import _join_command

    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "parts").mkdir()
    part_path = workspace / "parts" / "000000.bam"
    part_path.write_bytes(b"placeholder")
    (workspace / "parts.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "complete": True,
                "records": 1,
                "parts": [
                    {
                        "name": "parts/000000.bam",
                        "bytes": 11,
                        "records": 1,
                        "sha256": "0" * 64,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ticket = "merge-cancel-ticket"
    staged_alignment_mod._worker_ticket_path(workspace).write_text(
        ticket, encoding="ascii", newline="\n"
    )
    pid_file = tmp_path / "merge_child.pid"
    fake_samtools = tmp_path / "blocking_samtools.py"
    fake_samtools.write_text(
        "import os, pathlib, sys, time\n"
        f"if len(sys.argv) > 1 and sys.argv[1] == 'merge':\n"
        f"    p = pathlib.Path({str(pid_file)!r})\n"
        "    tmp = p.with_suffix('.tmp')\n"
        "    tmp.write_text(str(os.getpid()), encoding='ascii')\n"
        "    tmp.replace(p)\n"
        "    time.sleep(60)\n"
        "else:\n"
        "    sys.stdin.buffer.read()\n",
        encoding="utf-8",
    )
    samtools_cmd = _join_command([sys.executable, str(fake_samtools)])
    worker = process_registry.proc_registry.spawn(
        "staged-merge-test",
        [
            sys.executable,
            "-m",
            "wgsextract_cli.core.staged_alignment",
            "--threads",
            "1",
            "--compression-threads",
            "1",
            "--worker-ticket",
            ticket,
            "merge",
            "--workspace",
            str(workspace),
            "--samtools",
            samtools_cmd,
            "--output",
            str(tmp_path / "out.bam"),
            "--format",
            "BAM",
            "--reference",
            "",
        ],
    )
    assert isinstance(worker, _InProcessWorkerProcess)
    deadline = time.monotonic() + 10
    while not pid_file.is_file():
        assert time.monotonic() < deadline and worker.poll() is None
        time.sleep(0.01)
    child_pid = int(pid_file.read_text(encoding="ascii"))

    core_utils.terminate_trees([worker])

    assert worker.wait(timeout=5) != 0
    assert not worker._thread.is_alive()
    try:
        proc = psutil.Process(child_pid)
        try:
            proc.wait(timeout=2)
            child_gone = True
        except psutil.TimeoutExpired:
            child_gone = proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        child_gone = True
    assert child_gone


@pytest.mark.parametrize(
    "profile,version",
    [("archive", b"\x03\x01"), ("calling", b"\x03\x00"), ("fast", b"\x03\x01")],
)
@needs_tools("bwa", "samtools", "samblaster")
def test_issue872_staged_merge_honours_lossless_output_profile(
    tmp_path, _streamed_staged_checkpoint, profile, version
):
    reads, expected, base_workspace = _streamed_staged_checkpoint()
    output = str(tmp_path / "staged.cram")
    workspace = workspace_path(output)
    shutil.copytree(base_workspace, workspace)
    if os.name == "posix":
        workspace.chmod(0o700)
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
def test_issue872_failed_encoding_resumes_validated_parts_without_remapping(
    tmp_path, _short_reads_baseline
):
    reads, expected = _short_reads_baseline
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
            chunk_records=40,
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
            chunk_records=40,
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
        chunk_records=40,
        expected_reads=280,
    )
    assert (workspace / "parts.json").read_bytes() == checkpoint
    assert _samtools("view", output) == expected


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
def test_issue872_staged_disk_estimate_does_not_double_count_phase_storage(
    tmp_path, _short_reads_baseline
):
    reads, _ = _short_reads_baseline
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
    tmp_path, _short_reads_baseline
):
    reads, _ = _short_reads_baseline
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
def test_issue872_post_merge_validation_reports_retained_workspace(
    tmp_path, _streamed_staged_checkpoint
):
    reads, _, base_workspace = _streamed_staged_checkpoint()
    output = str(tmp_path / "invalid-count.bam")
    workspace = workspace_path(output)
    shutil.copytree(base_workspace, workspace)
    if os.name == "posix":
        workspace.chmod(0o700)
    result = results.CommandResult(command="align")
    with (
        results.collecting(result),
        pytest.raises(
            WGSExtractError,
            match=r"Alignment read count mismatch: 999 input reads, 280 primary output records",
        ),
    ):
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
def test_issue1206_stream_resume_ignores_extraction_scratch_paths(
    tmp_path, _short_reads_baseline
):
    base_reads, _ = _short_reads_baseline
    reads = _copy_short_reads(base_reads, tmp_path)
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
                chunk_records=40,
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
def test_issue872_owned_fastqs_retire_only_after_validated_alignment(
    tmp_path, _short_reads_baseline
):
    base_reads, expected = _short_reads_baseline
    reads = _copy_short_reads(base_reads, tmp_path)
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
        chunk_records=40,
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
        process_registry.safe_killpg(worker.pid, signal.SIGTERM)
        worker.wait(timeout=10)
        assert not psutil.pid_exists(child_pid)
    finally:
        if worker.poll() is None:
            process_registry.safe_killpg(worker.pid, signal.SIGKILL)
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


@needs_tools("bwa", "samtools", "samblaster")
@pytest.mark.usefixtures("_in_process_staged_worker")
def test_cli15_staged_checkpoint_uses_level1_and_threaded_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: usage._replace(free=4 * 1024**3)
    )
    reads = prepare_short_reads(tmp_path)
    mapper = [
        "bwa", "mem", "-t", "1", "-R", read_group("reads"),
        Path(reads.ref), Path(reads.r1), Path(reads.r2),
    ]  # fmt: skip
    seen: dict[str, list[list[str]]] = {}
    real_pipeline = staged_alignment_mod.run_pipeline

    def spy_pipeline(stages: Sequence[Any], **kwargs: Any) -> None:
        desc = str(kwargs.get("description", ""))
        seen[desc] = [[str(a) for a in stage] for stage in stages]
        return real_pipeline(stages, **kwargs)

    monkeypatch.setattr(staged_alignment_mod, "run_pipeline", spy_pipeline)
    output = str(tmp_path / "out.cram")
    run_staged_alignment(
        [mapper],
        output,
        output,
        threads="3",
        compression_threads="3",
        memory="16M",
        fmt="CRAM",
        ref=reads.ref,
        index_suffixes=bwa_index_suffixes("bwa"),
        expected_reads=280,
        output_profile="default",
    )

    write_stage = seen["Staged Metal alignment"][-1]
    assert "--output-fmt-option" in write_stage
    assert write_stage[write_stage.index("--output-fmt-option") + 1] == "level=1"

    decode_stage = seen["Staged duplicate marking/sorting"][0]
    assert "-@" in decode_stage
    assert decode_stage[decode_stage.index("-@") + 1] == "2"
