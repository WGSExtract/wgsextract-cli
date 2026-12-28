"""Regression tests for invalidation and cancellation of chunked realignment (#1208)."""

import gzip
import json
import os
import platform
import random
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import time
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fakes.spawn_hooks import (
    install_tool_spawn_hooks as install_spawn_hooks,
)
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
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
from tests.vcf_pipeline_helpers import fast_run_wgsextract as run_wgsextract
from wgsextract_cli.api import Cancelled, CancelToken
from wgsextract_cli.core import execution_context, paths, step_identity
from wgsextract_cli.core.alignment._chunk_groups import binary_group_splitter_available
from wgsextract_cli.core.alignment.splice import BGZF_EOF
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
    committed = list(workdir.glob("group-*/chunk-0000[01].bam"))
    assert committed and all(path.stat().st_size for path in committed)
    assert not list(workdir.glob("group-*/chunk-*.cram"))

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
    from tests.fakes.spawn_hooks import _ChunkGroupsThreadProcess

    (tmp_path / "group-000").mkdir()
    (tmp_path / "group-001").mkdir()
    manifest = tmp_path / "split-groups.json"
    manifest.write_text('[["chr1"], ["chr2", "*"]]', encoding="utf-8")

    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chr1", "LN": 100}, {"SN": "chr2", "LN": 100}],
    }
    bgzf_eof = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC"
        b"\x02\x00\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    )
    seed_bam = tmp_path / "seed-group0.bam"
    with pysam.AlignmentFile(str(seed_bam), "wbu", header=header) as out:
        # Write enough uncompressed BAM bytes (>1 KiB for htslib format
        # detection, <4 KiB so os.write never blocks on any OS pipe buffer).
        for i in range(50):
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
    seed_bytes = seed_bam.read_bytes()
    assert seed_bytes.endswith(bgzf_eof)
    first_block = seed_bytes[: -len(bgzf_eof)]
    assert 1024 < len(first_block) < 4096

    read_fd, write_fd = os.pipe()
    os.write(write_fd, first_block)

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
        try:
            os.write(write_fd, bgzf_eof)
        except BrokenPipeError:
            pass
        os.close(write_fd)

    rc = proc.wait(timeout=10)
    assert rc == -signal.SIGTERM
    assert not proc._thread.is_alive()
    assert not (tmp_path / "group-001/chunk-00001.bam").exists()


def _fail_second_chunk_mapper(tmp_path: Path) -> str:
    """Wrap minimap2 so the second chunk alignment fails once after chunk 0 commits."""
    minimap2 = get_tool_path("minimap2")
    assert minimap2 is not None
    counter = tmp_path / "chunk-map-calls"
    arm = tmp_path / "fail-second-chunk"
    arm.write_text("1", encoding="utf-8")
    wrapper = tmp_path / "fail_second_chunk_mapper.py"
    wrapper.write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args != ['--version'] and '-d' not in args:\n"
        f"    counter = Path({str(counter)!r})\n"
        f"    arm = Path({str(arm)!r})\n"
        "    calls = int(counter.read_text(encoding='utf-8')) + 1 if counter.exists() else 1\n"
        "    counter.write_text(str(calls), encoding='utf-8')\n"
        "    if calls == 2 and arm.exists():\n"
        "        arm.unlink()\n"
        "        sys.exit(1)\n"
        f"sys.exit(subprocess.call({_tool_command_parts(minimap2)!r} + args))\n",
        encoding="utf-8",
    )
    quote = subprocess.list2cmdline if os.name == "nt" else shlex.join
    return quote([sys.executable, str(wrapper)])


def _two_contig_genome(seed: int = 2637, length: int = 20_000) -> dict[str, str]:
    rng = random.Random(seed)
    return {
        "chr1": "".join(rng.choices("ACGT", k=length)),
        "chr2": "".join(rng.choices("ACGT", k=length)),
    }


def _two_chunk_bam(
    path: Path, genome: dict[str, str], reads: list[tuple[str, str, int, int]]
) -> str:
    header = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{name}\tLN:{len(seq)}" for name, seq in genome.items()),
        "@RG\tID:r\tPL:ONT\tSM:S1",
    ]
    records = []
    for qname, contig, pos, length in reads:
        seq = genome[contig][pos - 1 : pos - 1 + length]
        records.append(
            f"{qname}\t0\t{contig}\t{pos}\t60\t{length}M\t*\t0\t0\t{seq}\t{'I' * length}\tRG:Z:r"
        )
    return sam_to_bam([*header, *records], path)


@needs_tools("samtools", "minimap2")
def test_2637_resume_invalidates_stale_chunks_when_input_replaced_at_same_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    genome = _two_contig_genome()
    ref = write_fasta(tmp_path / "ref.fa", genome)
    input_a = _two_chunk_bam(
        tmp_path / "input_a.bam",
        genome,
        [("readA_chr1", "chr1", 1001, 1500), ("readA_chr2", "chr2", 1001, 1500)],
    )
    input_b = _two_chunk_bam(
        tmp_path / "input_b.bam",
        genome,
        [("readB_chr1", "chr1", 2001, 1500), ("readB_chr2", "chr2", 2001, 1500)],
    )
    active_input = tmp_path / "sample.bam"
    shutil.copyfile(input_a, active_input)
    shutil.copyfile(f"{input_a}.bai", f"{active_input}.bai")

    mapper = _fail_second_chunk_mapper(tmp_path)
    job = ChunkedAlignment(
        input=str(active_input),
        output=str(tmp_path / "realigned.bam"),
        chunks=[(Region("chr1", 1, 20_000),), (Region("chr2", 1, 20_000),)],
        reference=str(ref),
        format="BAM",
        threads="1",
        memory="256M",
        mapper=[mapper, "-ax", "map-ont", "-t", "1", "-y"],
        indexer=["minimap2", "-x", "map-ont", "-t", "1"],
        reads=["samtools", "fastq", "-n", "-"],
        decode=[],
        resume=True,
    )
    with pytest.raises(WGSExtractError, match="Alignment of chunk 2 of 2"):
        job.run()
    state = json.loads((job.workdir / "state.json").read_text(encoding="utf-8"))
    assert set(state["chunks"]) == {"0"}

    # Replace the input BAM and its index at the exact same path before resuming.
    shutil.copyfile(input_b, active_input)
    shutil.copyfile(f"{input_b}.bai", f"{active_input}.bai")

    with caplog.at_level("INFO"):
        job.run()

    assert "Resuming the chunked alignment" not in caplog.text
    assert "Aligning chunk 1 of 2" in caplog.text
    assert "Aligning chunk 2 of 2" in caplog.text
    qnames = {
        line.split("\t")[0] for line in _view("view", job.output).splitlines() if line
    }
    assert qnames == {"readB_chr1", "readB_chr2"}


@needs_tools("samtools", "minimap2")
def test_2637_resume_invalidates_stale_chunks_when_reference_replaced_at_same_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    genome_a = _two_contig_genome()
    # Keep identical contig names and lengths while shifting chr1 sequence by 5 kb.
    genome_b = {
        "chr1": genome_a["chr1"][5000:] + genome_a["chr1"][:5000],
        "chr2": genome_a["chr2"],
    }
    ref_path = tmp_path / "ref.fa"
    write_fasta(ref_path, genome_a)
    sample_bam = _two_chunk_bam(
        tmp_path / "sample.bam",
        genome_a,
        [("read_chr1", "chr1", 1001, 1500), ("read_chr2", "chr2", 1001, 1500)],
    )

    mapper = _fail_second_chunk_mapper(tmp_path)
    job = ChunkedAlignment(
        input=sample_bam,
        output=str(tmp_path / "realigned.bam"),
        chunks=[(Region("chr1", 1, 20_000),), (Region("chr2", 1, 20_000),)],
        reference=str(ref_path),
        format="BAM",
        threads="1",
        memory="256M",
        mapper=[mapper, "-ax", "map-ont", "-t", "1", "-y"],
        indexer=["minimap2", "-x", "map-ont", "-t", "1"],
        reads=["samtools", "fastq", "-n", "-"],
        decode=[],
        resume=True,
    )
    with pytest.raises(WGSExtractError, match="Alignment of chunk 2 of 2"):
        job.run()
    state = json.loads((job.workdir / "state.json").read_text(encoding="utf-8"))
    assert set(state["chunks"]) == {"0"}

    # Replace the reference FASTA in place with same-length contigs before resuming.
    write_fasta(ref_path, genome_b)

    with caplog.at_level("INFO"):
        job.run()

    assert "Resuming the chunked alignment" not in caplog.text
    assert "Aligning chunk 1 of 2" in caplog.text
    assert "Aligning chunk 2 of 2" in caplog.text
    positions = {
        fields[0]: (fields[2], int(fields[3]))
        for line in _view("view", job.output).splitlines()
        if (fields := line.split("\t")) and not (int(fields[1]) & 0x900)
    }
    assert positions["read_chr1"] == ("chr1", 16001)
    assert positions["read_chr2"] == ("chr2", 1001)


def test_2637_key_uses_fast_file_identity_and_guards_online_only_and_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "sample.bam"
    index = tmp_path / "sample.bam.bai"
    reference = tmp_path / "ref.fa"
    decode_ref = tmp_path / "decode.fa"
    sample.write_bytes(b"A" * 64)
    index.write_bytes(b"I" * 32)
    reference.write_bytes(b"R" * 64)
    decode_ref.write_bytes(b"D" * 32)

    groups: list[tuple[Region, ...]] = [(Region("chr1", 1, 1000),), (Region("*"),)]
    job = ChunkedAlignment(
        input=str(sample),
        output=str(tmp_path / "out.bam"),
        chunks=[(Region("chr1", 1, 1000),)],
        reference=str(reference),
        format="BAM",
        threads="1",
        memory="256M",
        mapper=["nonexistent-aligner", "-ax", "map-ont", "-t", "1"],
        indexer=["nonexistent-aligner", "-x", "map-ont", "-t", "1"],
        reads=["samtools", "fastq", "-n", "-"],
        decode=["--reference", str(decode_ref)],
        resume=True,
    )

    # Exercise the sampled (> FULL_DIGEST_LIMIT) path without creating a >64 MiB file.
    monkeypatch.setattr(step_identity, "FULL_DIGEST_LIMIT", 16)
    baseline = job._key(groups)
    assert baseline == job._key(groups)

    # Replacing the input at the same path (even preserving size & mtime) changes the key.
    old_stat = sample.stat()
    sample.write_bytes(b"B" * 64)
    os.utime(sample, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    after_input = job._key(groups)
    assert after_input != baseline

    # Replacing the companion index or CRAM decode reference changes the key too.
    index.write_bytes(b"J" * 32)
    after_index = job._key(groups)
    assert after_index != after_input

    decode_ref.write_bytes(b"E" * 32)
    after_decode = job._key(groups)
    assert after_decode != after_index

    # Non-local URLs and missing files are handled cleanly without raising.
    remote_job = replace(
        job,
        input="https://example.invalid/sample.cram",
        reference=str(tmp_path / "missing.fa"),
        decode=[],
    )
    remote_key = remote_job._key(groups)
    assert len(remote_key) == 64

    # Online-only placeholders must not be opened or passed to file_identity().
    def _must_not_read(path: Path) -> dict[str, object]:
        raise AssertionError(f"triggered cloud recall by reading {path}")

    monkeypatch.setattr(paths, "is_cloud_offline", lambda _info: True)
    monkeypatch.setattr(step_identity, "file_identity", _must_not_read)
    offline_key = job._key(groups)
    assert len(offline_key) == 64
    assert offline_key != after_decode


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("start_saved", [True, False])
def test_chunk_resume_crosses_index_forms(
    tmp_path, chunked_run, monkeypatch, start_saved, caplog
):
    from wgsextract_cli import api
    from wgsextract_cli.core import chunked_alignment
    from wgsextract_cli.core.alignment.minimap2_index import select_index
    from wgsextract_cli.core.results import CommandResult, collecting

    ref = tmp_path / "target.fa"
    shutil.copyfile(chunked_run.reference, ref)
    run_command(["samtools", "faidx", ref])

    def saved():
        api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
        return select_index(str(ref), "map-ont")

    first = replace(
        chunked_run,
        reference=str(ref),
        chunks=[[Region("chr1", 1, 50000)], [Region("chr1", 50001, 100000)]],
        saved_index=saved() if start_saved else None,
    )
    run = chunked_alignment.run_pipeline

    def stop(stages, **kwargs):
        if kwargs.get("description") == "Alignment of chunk 2 of 2":
            raise WGSExtractError("interrupted")
        run(stages, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(chunked_alignment, "run_pipeline", stop)
        with pytest.raises(WGSExtractError, match="interrupted"):
            first.run()
    state_path = first.workdir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert list(state["chunks"]) == ["0"]
    if not start_saved:
        # Released versions always built a private MMI and recorded no form.
        state.pop("index_forms", None)
        state_path.write_text(json.dumps(state), encoding="utf-8")
    else:
        first.saved_index.path.unlink()
    second = replace(first, saved_index=None if start_saved else saved())
    result = CommandResult("realign")
    with collecting(result), caplog.at_level("INFO"):
        second.run()
    assert "Resuming the chunked alignment: 1 of 2 chunks" in caplog.text
    assert result.provenance.params["minimap2_chunk_indexes"] == (
        ["saved", "private"] if start_saved else ["private", "saved"]
    )


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("change", ["fai", "index"])
def test_chunk_index_reverified_before_checkpoint(
    tmp_path, chunked_run, monkeypatch, change
):
    from wgsextract_cli import api
    from wgsextract_cli.core import chunked_alignment
    from wgsextract_cli.core.alignment.minimap2_index import select_index

    ref = tmp_path / "target.fa"
    shutil.copyfile(chunked_run.reference, ref)
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    saved = select_index(str(ref), "map-ont")
    job = replace(
        chunked_run,
        reference=str(ref),
        chunks=[[Region("chr1", 1, 50000)], [Region("chr1", 50001, 100000)]],
        saved_index=saved,
    )
    run = chunked_alignment.run_pipeline

    def alter(stages, **kwargs):
        run(stages, **kwargs)
        if kwargs.get("description") == "Alignment of chunk 1 of 2":
            if change == "fai":
                api.ref.index(
                    api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-hifi")
                )
            else:
                saved.path.write_bytes(b"bad")

    monkeypatch.setattr(chunked_alignment, "run_pipeline", alter)
    if change == "fai":
        job.run()
        assert Path(job.output).is_file()
    else:
        with pytest.raises(WGSExtractError, match="index or reference changed"):
            job.run()
        state = json.loads((job.workdir / "state.json").read_text(encoding="utf-8"))
        assert state["chunks"] == {}


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("resume", [True, False])
def test_older_chunk_format_requires_explicit_restart(chunked_run, resume):
    job = replace(chunked_run, resume=resume)
    job.workdir.mkdir()
    state = {
        "schema": "wgsextract.chunked-alignment/3",
        "chunks": {"0": [], "1": []},
        "merged": [0],
    }
    path = job.workdir / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(
        WGSExtractError, match="2 completed chunks, 1 merged output group.*--force"
    ):
        job.run()
    assert json.loads(path.read_text(encoding="utf-8")) == state
    replace(job, restart=True).run()
    assert (
        json.loads(path.read_text(encoding="utf-8"))["schema"]
        == "wgsextract.chunked-alignment/4"
    )


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("repeat", [False, True])
def test_same_content_rewrite_retries_only_affected_chunk(
    tmp_path, chunked_run, monkeypatch, repeat, caplog
):
    from wgsextract_cli import api
    from wgsextract_cli.core import chunked_alignment
    from wgsextract_cli.core.alignment.minimap2_index import select_index

    ref = tmp_path / "target.fa"
    shutil.copyfile(chunked_run.reference, ref)
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    saved = select_index(str(ref), "map-ont")
    job = replace(
        chunked_run,
        reference=str(ref),
        chunks=[[Region("chr1", 1, 50000)], [Region("chr1", 50001, 100000)]],
        saved_index=saved,
    )
    baseline = replace(job, output=str(tmp_path / "uninterrupted.bam"))
    baseline.run()
    expected_records = _view("view", baseline.output)
    run = chunked_alignment.run_pipeline
    attempts = []
    readers = ExitStack()

    def alter(stages, **kwargs):
        run(stages, **kwargs)
        desc = kwargs["description"]
        if desc.startswith("Alignment of chunk "):
            attempts.append(desc)
            if len(attempts) == 2 or repeat and len(attempts) > 2:
                if os.name == "nt":
                    # A live Windows reader may forbid replacement, but permits
                    # a writer sharing the existing file to change its contents.
                    from wgsextract_cli.core.ref_library.index_retirement import (
                        VerifiedFile,
                        digest_cache_key,
                        remove_verified_indexes,
                    )

                    tmp = tmp_path / "same.mmi"
                    shutil.copyfile(saved.path, tmp)
                    with pytest.raises(PermissionError) as refused:
                        tmp.replace(saved.path)
                    assert refused.value.winerror == 5
                    metadata = Path(f"{saved.path}.json")
                    pair = tuple(
                        VerifiedFile(path, digest_cache_key(path))
                        for path in (saved.path, metadata)
                    )
                    # The mapping pin shares deletion; an ordinary external
                    # reader can forbid it. Retirement must explain that refusal.
                    readers.enter_context(saved.path.open("rb"))
                    assert remove_verified_indexes([pair]) == {}
                    assert f"Could not safely retire {saved.path}:" in caplog.text
                    assert "[WinError 32]" in caplog.text
                    content = saved.path.read_bytes()
                    with saved.path.open("r+b") as stream:
                        stream.write(content)
                else:
                    tmp = tmp_path / "same.mmi"
                    shutil.copyfile(saved.path, tmp)
                    tmp.replace(saved.path)

    monkeypatch.setattr(chunked_alignment, "run_pipeline", alter)
    with readers:
        if repeat:
            with pytest.raises(WGSExtractError, match="changed"):
                job.run()
            state = json.loads((job.workdir / "state.json").read_text(encoding="utf-8"))
            assert list(state["chunks"]) == ["0"]
            assert list(job.workdir.rglob("chunk-00001.bam*")) == []
            assert not Path(job.output).exists()
        else:
            job.run()
            assert _view("view", job.output) == expected_records
    assert attempts == [
        "Alignment of chunk 1 of 2",
        "Alignment of chunk 2 of 2",
        "Alignment of chunk 2 of 2",
    ]


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("cancel", [False, True])
def test_saved_index_mapping_releases_handles_after_run_or_cancel(
    tmp_path, chunked_run, monkeypatch, cancel
):
    from wgsextract_cli import api
    from wgsextract_cli.core import chunked_alignment
    from wgsextract_cli.core.alignment.minimap2_index import select_index

    ref = tmp_path / "target.fa"
    shutil.copyfile(chunked_run.reference, ref)
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    saved = select_index(str(ref), "map-ont")
    job = replace(chunked_run, reference=str(ref), saved_index=saved)
    run = chunked_alignment.run_pipeline

    def interrupt(stages, **kwargs):
        run(stages, **kwargs)
        if cancel and kwargs["description"].startswith("Alignment of chunk "):
            raise Cancelled("Cancelled during mapping")

    monkeypatch.setattr(chunked_alignment, "run_pipeline", interrupt)
    if cancel:
        with pytest.raises(Cancelled, match="Cancelled during mapping"):
            job.run()
    else:
        job.run()
        assert Path(job.output).is_file()
    replacement = tmp_path / "replacement.mmi"
    shutil.copyfile(saved.path, replacement)
    replacement.replace(saved.path)
    saved.path.unlink()
    assert not saved.path.exists()


@contextmanager
def _deny_index_reads(path):
    if os.name != "nt":
        mode = path.stat().st_mode
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(mode)
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # GENERIC_READ, no sharing, OPEN_EXISTING: a scanner excluding other readers.
    handle = create(str(path), 0x80000000, 0, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        assert close(handle)


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("change", ["unlink-rename", "deny-read"])
def test_chunked_saved_index_replacement_and_private_fallback(
    tmp_path, chunked_run, monkeypatch, change
):
    from wgsextract_cli import api
    from wgsextract_cli.core import chunked_alignment
    from wgsextract_cli.core.alignment.minimap2_index import select_index

    ref = tmp_path / "target.fa"
    shutil.copyfile(chunked_run.reference, ref)
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    saved = select_index(str(ref), "map-ont")
    prepared = []
    job = replace(
        chunked_run,
        reference=str(ref),
        saved_index=saved,
        prepare_private_index=prepared.append,
    )
    baseline = replace(job, output=str(tmp_path / "uninterrupted.bam"))
    baseline.run()
    expected_records = _view("view", baseline.output)
    run = chunked_alignment.run_pipeline
    indexes = []

    def replace_pinned(stages, **kwargs):
        run(stages, **kwargs)
        if kwargs["description"].startswith("Alignment of chunk "):
            indexes.append(stages[2][-2])
            if change == "unlink-rename" and len(indexes) == 1:
                replacement = tmp_path / "replacement.mmi"
                shutil.copyfile(saved.path, replacement)
                saved.path.unlink()
                replacement.rename(saved.path)

    monkeypatch.setattr(chunked_alignment, "run_pipeline", replace_pinned)
    with ExitStack() as readers:
        if change == "deny-read":
            readers.enter_context(_deny_index_reads(saved.path))
            try:
                saved.path.read_bytes()
            except PermissionError:
                pass
            else:
                if os.name != "nt" and os.geteuid() == 0:
                    pytest.skip("root bypasses read permissions")
                pytest.fail("the deny-read fixture did not deny index reads")
        job.run()
        assert _view("view", job.output) == expected_records
    state = json.loads((job.workdir / "state.json").read_text(encoding="utf-8"))
    if change == "deny-read":
        assert prepared == [0]
        assert indexes == [str(job.workdir / "reference.mmi")]
        assert state["index_forms"] == {"0": "private"}
    else:
        assert prepared == []
        assert indexes == [str(saved.path), str(saved.path)]
        assert state["index_forms"] == {"0": "saved"}


@pytest.mark.skipif(os.name == "nt", reason="Mac package layout and executable names")
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("change", ["new-package", "moved", "missing"])
def test_resume_keeps_finished_chunks_across_mac_package_changes(
    tmp_path, chunked_run, caplog, monkeypatch, change
):
    from wgsextract_cli.core import chunked_alignment

    installed = tmp_path / "libexec" / "wgse-aligners" / "wgse-minimap2"
    installed.parent.mkdir(parents=True)
    upstream = shutil.which("minimap2")
    assert upstream is not None
    installed.symlink_to(upstream)
    original = replace(
        chunked_run,
        chunks=[[Region("chr1", 1, 50000)], [Region("chr1", 50001, 100000)]],
    )

    def packaged(path):
        return replace(
            original,
            mapper=[str(path), *original.mapper[1:]],
            indexer=[str(path), *original.indexer[1:]],
        )

    first = original if change == "new-package" else packaged(installed)
    run = chunked_alignment.run_pipeline

    def stop(stages, **kwargs):
        if kwargs.get("description") == "Alignment of chunk 2 of 2":
            raise WGSExtractError("interrupted")
        run(stages, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(chunked_alignment, "run_pipeline", stop)
        with pytest.raises(WGSExtractError, match="interrupted"):
            first.run()
    state = first.workdir / "state.json"
    before = state.read_bytes()
    if change == "missing":
        installed.unlink()
        with pytest.raises(WGSExtractError, match="completed chunks.*--force"):
            original.run()
        assert state.read_bytes() == before
        return
    if change == "moved":
        installed = installed.rename(tmp_path / "wgse-minimap2")
    with caplog.at_level("INFO"):
        resumed = packaged(installed).for_resume()
        assert resumed.mapper[0] == (
            "minimap2" if change == "new-package" else str(installed)
        )
        resumed.run()
    assert "Resuming the chunked alignment: 1 of 2" in caplog.text
    _view("quickcheck", resumed.output)


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("name", ["minimap2", "minimap2.exe", "wgse-minimap2.EXE"])
def test_unpublished_assembly_survives_a_mapper_change(chunked_run, name):
    # Windows resolves the native build to a path with its extension.
    chunked_run = replace(
        chunked_run,
        mapper=[str(Path("tools", name)), *chunked_run.mapper[1:]],
    )
    work = chunked_run.workdir
    work.mkdir()
    assembly = work / "assembly.bam"
    assembly.write_bytes(b"finished but not yet indexed")
    state = {
        "schema": "wgsextract.chunked-alignment/4",
        "done": True,
        "chunks": {"0": []},
        "key": "previous",
    }
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="cannot confirm.*--force"):
        chunked_run.run()
    assert assembly.read_bytes() == b"finished but not yet indexed"


def _replace_with_same_size_bam(path: Path) -> None:
    """Keep only the first record, padding the header to the same file size."""
    data = gzip.decompress(path.read_bytes())
    text_end = 8 + struct.unpack_from("<i", data, 4)[0]
    offset = text_end + 4
    for _ in range(struct.unpack_from("<i", data, text_end)[0]):
        offset += 8 + struct.unpack_from("<i", data, offset)[0]
    first_end = offset + 4 + struct.unpack_from("<i", data, offset)[0]
    # Stored BGZF blocks add 31 bytes each, so the final size is exact.
    space = path.stat().st_size - len(BGZF_EOF)
    blocks = -(-space // 60_000)
    padding = space - 31 * blocks - first_end
    comment = b"@CO\t" + b"x" * (padding - 5) + b"\n"
    text = data[8:text_end] + comment
    raw = b"BAM\1" + struct.pack("<i", len(text)) + text + data[text_end:first_end]
    step = -(-len(raw) // blocks)
    with path.open("wb") as output:
        for start in range(0, len(raw), step):
            part = raw[start : start + step]
            output.write(BGZF_EOF[:16] + struct.pack("<H", len(part) + 30))
            output.write(b"\1" + struct.pack("<HH", len(part), len(part) ^ 0xFFFF))
            output.write(part + struct.pack("<II", zlib.crc32(part), len(part)))
        output.write(BGZF_EOF)


@pytest.fixture(scope="module")
def publication_input(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    root = tmp_path_factory.mktemp("publication-input")
    genome = _two_contig_genome()
    ref = write_fasta(root / "ref.fa", genome)
    # A BAI measures compressed blocks; each contig must span a BGZF boundary.
    bam = _two_chunk_bam(
        root / "x.bam",
        genome,
        [
            (f"{chrom}_{i}", chrom, 1 + 500 * i, 1500)
            for chrom in genome
            for i in range(36)
        ],
    )
    return bam, str(ref)


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize(
    ("fmt", "published", "change", "restart"),
    [
        ("BAM", True, "minimap2", ("--force",)),
        ("CRAM", True, "samtools", ("--force-step", "align")),
        ("BAM", False, "samtools", ()),
        ("CRAM", False, "minimap2", ()),
        ("BAM", True, "input", ()),
        ("BAM", True, "output", ()),
        ("BAM", True, "older-checkpoint", ("--force-step", "align")),
        ("CRAM", True, "older-checkpoint", ()),
        ("BAM", False, "older-checkpoint", ("--force",)),
        ("BAM", True, "older-same-size", ("--force-step", "align")),
        ("BAM", True, "older-replaced", ("--no-resume",)),
        ("BAM", True, "unverified", ()),
        ("BAM", True, "one-pass", ("--force-step", "align")),
        ("BAM", True, "fastq", ("--force",)),
        ("BAM", True, "unchanged", ()),
    ],
)
def test_interrupted_publication(
    tmp_path: Path,
    publication_input: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fmt: str,
    published: bool,
    change: str,
    restart: tuple[str, ...],
) -> None:
    from wgsextract_cli.commands.alignment import backends
    from wgsextract_cli.core import chunked_alignment, tool_versions

    original_bam, ref = publication_input
    source = tmp_path / "x.bam"
    shutil.copyfile(original_bam, source)
    shutil.copyfile(f"{original_bam}.bai", f"{source}.bai")
    # A tiny nonzero budget still forces separate chunks for the two contigs.
    argv = [
        "reads", "realign", "--input", str(source), "--ref", ref,
        "--outdir", str(tmp_path), "--platform", "ont", "--format", fmt,
        "--threads", "1", "--memory", "64M", "--native-aligners", "off",
        "--chunk-size", "1",
    ]  # fmt: skip
    output = tmp_path / f"x_aligned.{fmt.lower()}"
    work = Path(f"{output}.chunks")
    assembly = work / f"assembly.{fmt.lower()}"
    journal = Path(f"{output}.steps.json")
    checkpoint = work / "state.json"

    def interrupt(*args: object, **kwargs: object) -> None:
        raise WGSExtractError("simulated interruption")

    with monkeypatch.context() as patch:
        if published:
            patch.setattr(backends, "record_alignment", interrupt)
        else:
            patch.setattr(chunked_alignment, "publish_alignment", interrupt)
        with pytest.raises(WGSExtractError, match="simulated interruption"):
            run_wgsextract(*argv)
    assert output.exists() is published
    assert assembly.exists() is not published
    assert json.loads(journal.read_bytes())["steps"]["align"]["status"] == "running"
    if change in {"minimap2", "samtools"}:
        version = tool_versions.tool_version
        monkeypatch.setattr(
            tool_versions,
            "tool_version",
            lambda name: "99.0" if name == change else version(name),
        )
    elif change == "input":
        run_command(["samtools", "view", "-b", "-o", source, original_bam, "chr1"])
        run_command(["samtools", "index", source])
    elif change == "output":
        data = output.read_bytes()
        output.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    elif change in {
        "older-checkpoint",
        "older-replaced",
        "older-same-size",
        "unverified",
    }:
        state = json.loads(checkpoint.read_bytes())
        if change == "unverified":
            state["publication"] = {}
        else:
            state.pop("publication")
        checkpoint.write_text(json.dumps(state), encoding="utf-8")
        if change == "older-replaced":
            shutil.copyfile(original_bam, output)
        elif change == "older-same-size":
            original = _view("view", str(output))
            size = output.stat().st_size
            _replace_with_same_size_bam(output)
            assert output.stat().st_size == size
            run_command(["samtools", "quickcheck", output])
            assert _view("view", str(output)) != original
    elif change == "one-pass":
        argv[-1] = "0"
    elif change == "fastq":
        reads = tmp_path / "x.fastq"
        reads.write_bytes(b"@one\nACGT\n+\nIIII\n")
        argv.extend(("--r1", str(reads)))

    alignment = output if published else assembly
    index = Path(f"{alignment}.{'bai' if fmt == 'BAM' else 'crai'}")
    before = {p: p.read_bytes() for p in (alignment, index, checkpoint, journal)}
    caplog.set_level("INFO")
    caplog.clear()
    if change == "unchanged":
        run_wgsextract(*argv)
        assert "Aligning chunk" not in caplog.text
        assert output.read_bytes() == before[output]
        assert not work.exists()
        assert (
            json.loads(journal.read_bytes())["steps"]["align"]["status"] == "complete"
        )
        return
    message = ""
    try:
        run_wgsextract(*argv)
    except WGSExtractError as exc:
        message = str(exc)
    assert "Aligning chunk" not in caplog.text
    assert "--force-step align" in message
    assert all(p.exists() and p.read_bytes() == data for p, data in before.items())
    if change in {"one-pass", "fastq"}:
        usage = shutil.disk_usage(tmp_path)._replace(free=0)
        with monkeypatch.context() as patch:
            patch.setattr(shutil, "disk_usage", lambda _: usage)
            with pytest.raises(WGSExtractError, match="requirement"):
                run_wgsextract(*argv, *restart)
        assert all(p.read_bytes() == data for p, data in before.items())
    if restart:
        run_wgsextract(*argv, *restart)
        if change not in {"one-pass", "fastq"}:
            assert "Aligning chunk" in caplog.text
        assert not work.exists()
        run_command(["samtools", "quickcheck", output])
    if change.startswith("older-") or change == "unverified":
        assert f"Found a {fmt} at {alignment}, but cannot confirm" in message
        assert f"The {fmt} was left unchanged" in message
        assert ("saved only the file's size" in message) is (change != "unverified")
        assert "Restore" not in message
        return
    assert f"finished {fmt} is kept at {alignment}" in message
    if change == "output":
        assert "published file changed" in message
        assert "Restore the original input" not in message
    else:
        assert "settings changed" in message


@pytest.mark.parametrize("linked", [False, True])
def test_discard_chunk_workspace_leaves_unrelated_folders_alone(
    tmp_path: Path, linked: bool
) -> None:
    from wgsextract_cli.core.chunked_alignment import discard_chunk_workspace

    output = tmp_path / "sample.bam"
    work = tmp_path / "sample.bam.chunks"
    folder = tmp_path / "other" if linked else work
    folder.mkdir()
    if linked:
        try:
            work.symlink_to(folder, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks not available")
    schema = "wgsextract.chunked-alignment/4" if linked else "another-application/1"
    marker = folder / "state.json"
    marker.write_text(json.dumps({"schema": schema}), encoding="utf-8")
    discard_chunk_workspace(output)
    assert json.loads(marker.read_bytes())["schema"] == schema
    assert work.is_dir()


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_older_format_without_finished_chunks_starts_over(tmp_path, schema):
    from wgsextract_cli.core.chunked_alignment import read_chunk_checkpoint

    state = {
        "schema": f"wgsextract.chunked-alignment/{schema}",
        "chunks": {},
        "merged": [],
    }
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    assert read_chunk_checkpoint(tmp_path) is None
