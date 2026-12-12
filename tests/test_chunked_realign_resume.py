"""Regression tests for invalidation and cancellation of chunked realignment (#1208)."""

import json
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fakes.in_process_cli import install_spawn_hooks
from tests.htslib_helpers import needs_tools, run_wgsextract
from tests.test_chunked_realign import (
    GROUP_SORT,
    MAPPING,
    _chunk_size,
    _dying_tools,
    _realign_cli,
    _records,
    _view,
)
from tests.test_chunked_realign import ont as ont
from tests.test_chunked_realign import whole_realign as whole_realign
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.api import Cancelled, CancelToken
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.alignment._chunk_groups import binary_group_splitter_available
from wgsextract_cli.core.chunked_alignment import ChunkedAlignment, Region
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import WGSExtractError, run_command


@pytest.fixture(autouse=True)
def _fast_chunked_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    install_spawn_hooks(
        monkeypatch, cache_minimap2_index=True, in_process_chunk_groups=True
    )


@pytest.mark.skipif(
    platform.system() == "Windows" or not binary_group_splitter_available(),
    reason="requires a Bash shim and the binary chunk splitter",
)
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("fmt", ["BAM", "CRAM"], ids=["bam", "older-cram-groups"])
def test_1125_killed_during_sorted_stream_keeps_committed_chunks(
    tmp_path, ont, whole_realign, fmt, caplog, monkeypatch
):
    install_tool_version_cache(monkeypatch)
    out = tmp_path / "out"
    ext = fmt.lower()
    argv = [
        "--input", ont["cram"], "--ref", ont["ref"], "--outdir", str(out),
        "--platform", "ont", "--threads", "2", "--memory", "256M",
        "--chunk-size", _chunk_size(ont["cram"]), "--format", fmt, "--no-preflight",
    ]  # fmt: skip
    shims, _ = _dying_tools(tmp_path, r"^samtools sort .*chunk-[0-9]+\.sort -u ", 3)
    assert _realign_cli(tmp_path, shims, argv, die=True).returncode != 0
    workdir = out / f"x_aligned.{ext}.chunks"
    state = json.loads((workdir / "state.json").read_text(encoding="utf-8"))
    assert set(state["chunks"]) == {"0", "1"}
    assert not list(workdir.glob("chunk-*.bam*"))
    committed = list(workdir.glob(f"group-*/chunk-0000[01].{ext}"))
    assert committed and all(path.stat().st_size for path in committed)

    if fmt == "CRAM":
        # Simulate committed groups from a samtools that defaulted to CRAM 3.0.
        for number, sizes in state["chunks"].items():
            for group in range(len(sizes)):
                path = workdir / f"group-{group:03d}/chunk-{int(number):05d}.cram"
                old = path.with_suffix(".old.cram")
                run_command(
                    [
                        "samtools", "view", "--no-PG", "-C", "-T", ont["ref"],
                        "--output-fmt-option", "version=3.0", "-o", old, path,
                    ]
                )  # fmt: skip
                old.replace(path)
                sizes[group] = path.stat().st_size
        (workdir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    with caplog.at_level("INFO"):
        run_wgsextract("reads", "realign", *argv)
    assert "Resuming the chunked alignment: 2 of " in caplog.text
    assert _records(str(out / f"x_aligned.{ext}"), ont["ref"]) == whole_realign[fmt][0]
    assert not workdir.exists()


@pytest.fixture
def chunked_run(tmp_path, ont):
    return ChunkedAlignment(
        input=ont["cram"],
        output=str(tmp_path / "realigned.bam"),
        chunks=[[Region("chr1", 1, 100_000)]],
        reference=ont["ref"],
        format="BAM",
        threads="1",
        memory="256M",
        mapper=["minimap2", "-ax", "map-ont", "-t", "1", "-y"],
        indexer=["minimap2", "-x", "map-ont", "-t", "1"],
        reads=["samtools", "fastq", "-n", "-T", "MM,ML", "-"],
        decode=["-T", ont["ref"]],
        resume=True,
    )


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("setting", ["decode", "reads"])
def test_1208_resume_rebuilds_chunks_after_extraction_options_change(
    tmp_path, chunked_run, setting, caplog
):
    with caplog.at_level("INFO"):
        chunked_run.run()
        caplog.clear()
        chunked_run.run()
        assert "Resuming the chunked alignment" in caplog.text

        if setting == "decode":
            decoder_reference = shutil.copyfile(
                chunked_run.reference, tmp_path / "decode.fa"
            )
            changed = replace(chunked_run, decode=["-T", str(decoder_reference)])
        else:
            changed = replace(chunked_run, reads=["samtools", "fastq", "-n", "-"])
        caplog.clear()
        changed.run()

    assert "Resuming the chunked alignment" not in caplog.text
    assert "Aligning chunk" in caplog.text
    records = _view("view", changed.output)
    assert records
    assert ("ML:B:" in records) == (setting == "decode")


@pytest.fixture
def wrapped_mapper(tmp_path, chunked_run):
    minimap2 = get_tool_path("minimap2")
    assert minimap2 is not None
    version = tmp_path / "version"
    version.write_text(
        run_command(["minimap2", "--version"], capture_output=True).stdout,
        encoding="utf-8",
    )
    wrapper = tmp_path / "mapper wrapper.py"
    wrapper.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    if Path(__file__).with_name('pause-probe').exists():\n"
        "        Path(__file__).with_name('stage-started').touch()\n"
        "        time.sleep(5)\n"
        "    print(Path(__file__).with_name('version').read_text().strip())\n"
        "else:\n"
        f"    sys.exit(subprocess.call({_tool_command_parts(minimap2)!r} + sys.argv[1:]))\n",
        encoding="utf-8",
    )
    quote = subprocess.list2cmdline if os.name == "nt" else shlex.join
    return replace(
        chunked_run,
        mapper=[quote([sys.executable, str(wrapper)]), *chunked_run.mapper[1:]],
    )


@needs_tools("samtools", "minimap2")
def test_1208_resume_detects_a_changed_version_behind_a_mapper_wrapper(
    tmp_path, wrapped_mapper, caplog
):
    with caplog.at_level("INFO"):
        wrapped_mapper.run()
        (tmp_path / "version").write_text("3.0-r1\n", encoding="utf-8")
        caplog.clear()
        wrapped_mapper.run()
    assert "Resuming the chunked alignment" not in caplog.text
    assert "Aligning chunk" in caplog.text
    _view("quickcheck", wrapped_mapper.output)


def _cancel_when_started(started: Path, token: CancelToken) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if started.exists():
            token.cancel()
            return
        time.sleep(0.01)


@needs_tools("samtools", "minimap2")
def test_1208_cancelled_version_probe_leaves_saved_resume_state(
    tmp_path, wrapped_mapper, caplog
):
    wrapped_mapper.run()
    (tmp_path / "pause-probe").touch()
    token = CancelToken()
    scope = object()
    disconnect = token.on_cancel(lambda: proc_registry.cancel(scope))
    thread = execution_context.context_thread(
        _cancel_when_started, args=(tmp_path / "stage-started", token), daemon=True
    )
    thread.start()
    try:
        with execution_context.bound(cancel=token, process_scope=scope):
            with pytest.raises(Cancelled):
                wrapped_mapper.run()
    finally:
        thread.join()
        disconnect()
        proc_registry.accept_new(scope)

    (tmp_path / "pause-probe").unlink()
    with caplog.at_level("INFO"):
        wrapped_mapper.run()
    assert "Resuming the chunked alignment" in caplog.text


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize(
    ("tool", "active_stage", "description"),
    [
        ("minimap2", MAPPING, "Alignment of chunk"),
        ("samtools", GROUP_SORT, "Merge of output group"),
    ],
    ids=["align", "assemble"],
)
def test_1208_cancel_token_interrupts_active_chunk_pipeline(
    tmp_path, chunked_run, monkeypatch, tool, active_stage, description
):
    real_tool = get_tool_path(tool)
    assert real_tool is not None
    started = tmp_path / "stage-started"
    finished = tmp_path / "stage-finished"
    slow_stage = (
        "from pathlib import Path; import time; "
        f"Path({str(started)!r}).touch(); time.sleep(5); "
        f"Path({str(finished)!r}).touch()"
    )
    shim = tmp_path / tool
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f"stage={shlex.quote(active_stage)}\n"
        f'if [[ "{tool} $*" =~ $stage ]]; then\n'
        f"  exec {shlex.join([sys.executable, '-c', slow_stage])}\n"
        "fi\n"
        f'exec {shlex.join(_tool_command_parts(real_tool))} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    token = CancelToken()

    thread = execution_context.context_thread(
        _cancel_when_started, args=(started, token), daemon=True
    )
    thread.start()
    try:
        with (
            execution_context.bound(cancel=token),
            pytest.raises(WGSExtractError, match=rf"{description} \d+.* cancelled"),
        ):
            chunked_run.run()
    finally:
        thread.join()
    assert not finished.exists()
    assert not Path(chunked_run.output).exists()


def test_in_process_chunk_groups_terminate_stops_and_joins_worker(
    tmp_path: Path,
) -> None:
    """Terminating the threaded chunk splitter stops it cooperatively and joins it."""
    pysam = pytest.importorskip("pysam")
    from tests.fakes.in_process_cli import _ChunkGroupsThreadProcess

    (tmp_path / "group-000").mkdir()
    (tmp_path / "group-001").mkdir()
    manifest = tmp_path / "split-groups.json"
    manifest.write_text('[["chr1"], ["chr2", "*"]]', encoding="utf-8")

    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chr1", "LN": 100}, {"SN": "chr2", "LN": 100}],
    }
    read_fd, write_fd = os.pipe()
    release_second_group = threading.Event()
    writer_errors: list[BaseException] = []

    def feed_bam() -> None:
        try:
            with os.fdopen(write_fd, "wb") as stream:
                with pysam.AlignmentFile(stream, "wbu", header=header) as out:
                    for i in range(10):
                        rec = pysam.AlignedSegment(out.header)
                        rec.query_name = f"r1-{i}"
                        rec.flag = 0
                        rec.reference_id = 0
                        rec.reference_start = i
                        rec.mapping_quality = 60
                        rec.cigarstring = "4M"
                        rec.query_sequence = "ACGT"
                        rec.query_qualities = pysam.qualitystring_to_array("IIII")
                        out.write(rec)
                    stream.flush()
                    release_second_group.wait(timeout=10)
                    rec2 = pysam.AlignedSegment(out.header)
                    rec2.query_name = "r2-0"
                    rec2.flag = 0
                    rec2.reference_id = 1
                    rec2.reference_start = 5
                    rec2.mapping_quality = 60
                    rec2.cigarstring = "4M"
                    rec2.query_sequence = "ACGT"
                    rec2.query_qualities = pysam.qualitystring_to_array("IIII")
                    out.write(rec2)
        except BaseException as exc:
            writer_errors.append(exc)

    writer = threading.Thread(target=feed_bam, daemon=True)
    writer.start()
    proc = _ChunkGroupsThreadProcess(
        ["python", "-m", "wgsextract_cli.core.alignment._chunk_groups"],
        read_fd,
        None,
        manifest,
        1,
        "",
        "BAM",
        [],
        1,
    )
    try:
        group0 = tmp_path / "group-000/chunk-00001.bam"
        deadline = time.monotonic() + 10
        while not group0.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert group0.exists()

        proc.terminate()
    finally:
        release_second_group.set()
        writer.join(timeout=10)

    rc = proc.wait(timeout=10)
    assert rc == -signal.SIGTERM
    assert not proc._thread.is_alive()
    assert not (tmp_path / "group-001/chunk-00001.bam").exists()
    assert not writer_errors
