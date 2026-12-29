"""Focused realign resources regressions."""

import gzip
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.disk_volumes import GIB, Volumes
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_tools, write_read_pairs
from tests.http_server import serving
from tests.prepared_data import cacheable_tool, sparse_truncate
from tests.realign_fixtures import (
    atomic_prepared_dir,
    copy_prepared_tree,
    prepare_realign_sample,
    realign_session_cache_root,
)
from tests.realign_fixtures import (
    reuse_realign_tool_versions as reuse_realign_tool_versions,
)
from tests.test_chunked_realign import _chunk_size
from tests.test_chunked_realign import ont as ont
from tests.test_realign import (
    _DISK as _DISK,
)
from tests.test_realign import (
    _args as _args,
)
from tests.test_realign import (
    _disk_needs as _disk_needs,
)
from tests.test_realign import (
    _Fakes as _Fakes,
)
from tests.test_realign import (
    _preflight_gib as _preflight_gib,
)
from tests.test_realign import (
    _view as _view,
)
from tests.test_realign import (
    _write_alignment as _write_alignment,
)
from tests.test_realign import (
    genome_and_ref as genome_and_ref,
)
from tests.test_realign import (
    roomy_disk as roomy_disk,
)
from tests.test_realign import (
    source as source,
)
from tests.vcf_pipeline_helpers import install_cached_build_parser
from wgsextract_cli.api.reads import realign as realign_api
from wgsextract_cli.commands.alignment import short_reads
from wgsextract_cli.commands.reads import realign
from wgsextract_cli.commands.realignment import mapping as realign_mapping
from wgsextract_cli.commands.realignment import preparation as realign_preparation
from wgsextract_cli.commands.realignment import resources as realign_resources
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.commands.realignment.stage_plan import (
    index_allowance,
    long_read_index_lengths,
    new_alignment,
)
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.alignment.memory import MappingMemory
from wgsextract_cli.core.chunked_alignment import ChunkPlan
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.resource_estimates import (
    alignment_index_bytes,
    estimate_resources,
    long_read_index_bytes,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.main import main

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_realign_tool_versions")

_SAMTOOLS_LOCK = threading.Lock()
_BWA_INDEX_SUFFIXES = (".amb", ".ann", ".bwt", ".pac", ".sa")


def _resolve_cacheable_samtools() -> Path | None:
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_samtools(exe: str, expected: Path | None, env: Any = None) -> bool:
    if expected is None:
        return False
    if env is not None and not os.path.isabs(exe):
        return False
    try:
        candidate = shutil.which(exe) if os.sep not in exe and "/" not in exe else exe
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _run_pysam_samtools_query(
    cmd: list[str], expected_samtools: Path | None, env: Any = None
) -> tuple[int, str, str] | None:
    if (
        _pysam is None
        or len(cmd) < 3
        or not _matches_samtools(cmd[0], expected_samtools, env)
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
def _fast_realign_resources_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)

    if _pysam is None:
        return
    expected_samtools = _resolve_cacheable_samtools()
    if expected_samtools is None:
        return
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if not isinstance(proc, _CompletedProcess)
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if same_cwd and stdin in (None, subprocess.DEVNULL):
            result = _run_pysam_samtools_query(
                cmd_list, expected_samtools, kwargs.get("env")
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
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


def _alignment_records(path: Path) -> str:
    if _pysam is None:
        return _view("view", str(path))
    with _SAMTOOLS_LOCK:
        prev = _pysam.set_verbosity(0)
        try:
            with _pysam.AlignmentFile(str(path), "rb") as af:
                return "\n".join(record.to_string() for record in af)
        finally:
            _pysam.set_verbosity(prev)


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize("mode", ["stream", "keep-fastq", "low-ram"])
def test_1728_realign_dry_run_assigns_remaining_space_to_each_volume(
    tmp_path, monkeypatch, mode
):
    _, ref, source, _ = prepare_realign_sample(tmp_path, bwa_index=False)
    out, scratch = tmp_path / "out", tmp_path / "scratch"
    out.mkdir()
    scratch.mkdir()
    previous = out / "x_aligned.bam"
    previous.write_bytes(b"last good result")
    volumes = Volumes(monkeypatch)
    volumes.free.update({out: 30, scratch: 25})
    volumes.sizes.update({Path(source): 10 * GIB, previous: 12 * GIB})
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    monkeypatch.setitem(settings, "atomic_outputs", True)
    # #1846: The disk plan scenarios should not depend on free RAM on the host.
    available_ram = 1 if mode == "low-ram" else 8 * GIB
    monkeypatch.setattr(realign_steps, "available_memory", lambda: available_ram)
    monkeypatch.setattr(short_reads, "available_memory", lambda: available_ram)
    result = realign_api(
        _args(
            source,
            ref=ref,
            outdir=out,
            dry_run=True,
            keep_fastq=mode == "keep-fastq",
            aligner="bwa",
            native_aligners="off",
        )
    )

    plan = result.details["stage_plan"]
    stages = {s["stage"]: s for s in plan["stages"]}
    align = stages["align"]
    if mode == "stream":
        assert "extract" not in stages and "extract" in align["fused"]
        assert "no standalone extract boundary" in result.text
    else:
        assert stages["extract"]["action"] == "run" and "extract" not in align["fused"]
    if mode == "low-ram":
        assert any(
            "RAM" in note and "require file extraction" in note
            for note in plan["notes"]
        )
    final = next(v for v in align["volumes"] if str(previous) in v["paths"])
    assert final["atomic_replacement_bytes"] == 12 * GIB
    assert final["free_bytes"] == 30 * GIB
    assert final["new_result_bytes"] == 10 * GIB + 107_374_183
    assert final["remaining_bytes"] == final["new_result_bytes"] + (
        10 * GIB if mode == "keep-fastq" else 0
    )
    scratch_peak = next(
        v
        for v in plan["volumes"]
        if any(Path(p).is_relative_to(scratch) for p in v["paths"])
    )
    assert scratch_peak["remaining_bytes"] == (34 if mode == "low-ram" else 24) * GIB
    assert scratch_peak["free_bytes"] == 25 * GIB
    assert scratch_peak["fits"] == (mode != "low-ram")
    assert previous.read_bytes() == b"last good result"
    assert not list(out.glob("*.steps.json"))


@needs_tools("bwa", "samtools")
def test_1728_realign_dry_run_only_needs_new_index_after_journal_reuse(tmp_path):
    _, ref, source, _ = prepare_realign_sample(tmp_path)
    out = tmp_path / "out"
    options = {"ref": ref, "outdir": out, "aligner": "bwa", "native_aligners": "off"}
    realign_api(_args(source, **options))
    previous = out / "x_aligned.bam"
    index = out / "x_aligned.bam.bai"
    index.unlink()

    result = realign_api(_args(source, **options, dry_run=True))

    align_stage, index_stage = result.details["stage_plan"]["stages"]
    assert align_stage["action"] == "reuse"
    assert align_stage["volumes"][0]["retained_bytes"] == previous.stat().st_size
    assert align_stage["volumes"][0]["remaining_bytes"] == 0
    index_volume = index_stage["volumes"][0]
    assert index_stage["action"] == "run"
    assert index_volume["input_bytes"] == previous.stat().st_size
    assert index_volume["remaining_bytes"] == index_volume["new_result_bytes"] > 0
    assert not index.exists()


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize("atomic", [False, True])
def test_1728_realign_dry_run_budgets_replacing_a_symlink_on_its_own_volume(
    tmp_path, monkeypatch, atomic
):
    _, ref, source, _ = prepare_realign_sample(tmp_path, bwa_index=False)
    out, archive = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    archive.mkdir()
    prior = archive / "previous.bam"
    prior.write_bytes(b"previous output")
    link = out / "x_aligned.bam"
    try:
        link.symlink_to(prior)
    except OSError:
        pytest.skip("symlinks are not available")
    volumes = Volumes(monkeypatch)
    volumes.free.update({out: 5, archive: 100})
    volumes.sizes[Path(source)] = 10 * GIB
    monkeypatch.setitem(settings, "atomic_outputs", atomic)

    result = realign_api(
        _args(
            source,
            ref=ref,
            outdir=out,
            aligner="bwa",
            native_aligners="off",
            dry_run=True,
        )
    )

    alignment = next(
        stage
        for stage in result.details["stage_plan"]["stages"]
        if stage["stage"] == "align"
    )
    old_volume = next(v for v in alignment["volumes"] if str(link) in v["paths"])
    if atomic:
        target_volume = next(v for v in alignment["volumes"] if str(out) in v["paths"])
        assert (
            target_volume["new_result_bytes"] > target_volume["free_bytes"] == 5 * GIB
        )
        assert old_volume["remaining_bytes"] == 0
        assert old_volume["atomic_replacement_bytes"] == prior.stat().st_size
    else:
        assert old_volume["free_bytes"] == 100 * GIB
        assert old_volume["new_result_bytes"] == 10 * GIB
        assert old_volume["atomic_replacement_bytes"] == 0
    assert link.is_symlink()


@needs_tools("bwa", "samtools")
def test_1728_realign_dry_run_sizes_a_different_fastq_input(tmp_path):
    genome, ref, source, _ = prepare_realign_sample(tmp_path, bwa_index=False)
    r1, r2 = tmp_path / "reads_R1.fq", tmp_path / "reads_R2.fq"
    needs = []
    for pairs in (10, 100):
        write_read_pairs(genome, r1, r2, range(pairs))
        result = realign_api(
            _args(
                source,
                ref=ref,
                r1=r1,
                r2=r2,
                outdir=tmp_path / "out",
                aligner="bwa",
                native_aligners="off",
                dry_run=True,
            )
        )
        stage = result.details["stage_plan"]["stages"][0]
        assert stage["stage"] == "align" and "extract" not in stage["fused"]
        needs.append(stage["volumes"][0]["remaining_bytes"])
    assert 0 < needs[0] < needs[1]


@needs_tools("samtools", "minimap2")
def test_1728_realign_dry_run_shows_chunk_and_assembly_space(tmp_path, ont, capsys):
    source, ref = ont["bam"], ont["ref"]
    main([
        "reads", "realign", "--input", source, "--ref", ref, "--outdir", str(tmp_path),
        "--platform", "ont", "--dry-run", "--json",
        "--chunk-size", _chunk_size(source), "--format", "CRAM",
    ])  # fmt: skip

    plan = json.loads(capsys.readouterr().out)["details"]["stage_plan"]
    chunks, assemble, index = plan["stages"]
    assert chunks["stage"] == "align_chunks" and "extract" in chunks["fused"]
    assert chunks["backend"] == "minimap2"
    assert chunks["volumes"][0]["input_bytes"] >= Path(source).stat().st_size
    assert chunks["volumes"][0]["temporary_bytes"] > 0
    assert chunks["volumes"][0]["new_result_bytes"] == 0
    assert assemble["stage"] == "assemble"
    assert assemble["volumes"][0]["new_result_bytes"] > 0
    assert index["stage"] == "index" and index["volumes"][0]["remaining_bytes"] > 0
    assert not list(tmp_path.glob("*.cram*"))


@needs_tools("samtools")
def test_1728_realign_dry_run_does_not_query_remote_alignment(tmp_path, ont, capsys):
    with serving(Path(ont["bam"]).read_bytes()) as server:
        main([
            "reads", "realign", "--input", server.url_for("x.bam"), "--ref", ont["ref"],
            "--outdir", str(tmp_path), "--platform", "ont", "--dry-run", "--json",
        ])  # fmt: skip
        assert not server.requests

    plan = json.loads(capsys.readouterr().out)["details"]["stage_plan"]
    assert plan["stages"][0]["volumes"][0]["input_bytes"] is None
    assert "extract" in plan["stages"][0]["fused"]


@needs_tools("bwa", "samtools")
def test_968_realign_auto_plan_survives_extraction_and_matches_explicit_threads(
    tmp_path, monkeypatch
):
    from tests.test_alignment_commands import _m1_core_levels

    _m1_core_levels(monkeypatch)
    monkeypatch.setitem(settings, "cpu_threads", "auto")
    _, ref, source, _ = prepare_realign_sample(tmp_path)
    records = []
    for threads, alignment, sort in ((None, 8, 4), (2, 2, 2)):
        result = realign_api(
            _args(
                source,
                threads=threads,
                ref=ref,
                outdir=tmp_path / str(threads),
                aligner="bwa",
                native_aligners="off",
            )
        )
        plan = result.provenance.params["thread_plan"]
        assert plan["alignment"] == alignment
        assert plan["sort"] == sort
        (output,) = (tmp_path / str(threads)).glob("*_aligned.bam")
        records.append(_alignment_records(output))
    assert records[0] == records[1]


def _prepare_fast_padded_alignment(
    dest: Path, *, cache_root: Path | None = None
) -> tuple[str, str]:
    """Build a ~30 MB uncompressed-BGZF padded BAM (> 64 collate buckets at 8M
    budget, < 200 cap, while buggy 16M budget clamps to 64) with compressible
    padding so samtools view/collate avoid spending seconds compressing random
    tags."""
    names = (
        "new/ref.fa",
        "new/ref.fa.fai",
        *(f"new/ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES),
        "old/padded.bam",
        "old/padded.bam.bai",
    )

    def build(root: Path) -> None:
        genome, _ref, raw, _ = prepare_realign_sample(root, bwa_index=True)
        padded = root / "old" / "padded.bam"
        padding = "A" * 100_000
        if _pysam is not None:
            with _SAMTOOLS_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(raw, "rb") as src:
                        header = src.header
                        first_mates = []
                        second_mates = []
                        for rec in src:
                            qual = rec.query_qualities
                            if rec.is_read1:
                                rec.reference_start = 100
                                rec.next_reference_start = 300
                                rec.template_length = 300
                                rec.query_sequence = genome[100:200]
                                rec.query_qualities = qual
                                rec.set_tag("ZZ", padding)
                                first_mates.append(rec)
                            else:
                                rec.reference_start = 300
                                rec.next_reference_start = 100
                                rec.template_length = -300
                                rec.query_sequence = genome[300:400]
                                rec.query_qualities = qual
                                rec.set_tag("ZZ", padding)
                                second_mates.append(rec)
                    with _pysam.AlignmentFile(str(padded), "wb0", header=header) as dst:
                        for rec in first_mates:
                            dst.write(rec)
                        for rec in second_mates:
                            dst.write(rec)
                    _pysam.index(str(padded))
                finally:
                    _pysam.set_verbosity(prev)
        else:
            header_lines = run_command(
                ["samtools", "view", "-H", raw], capture_output=True
            ).stdout.splitlines()
            body = run_command(
                ["samtools", "view", raw], capture_output=True
            ).stdout.splitlines()
            first_lines, second_lines = [], []
            for row in body:
                fields = row.split("\t")
                first = int(fields[1]) & 64
                fields[3], fields[7], fields[8] = (
                    ("101", "301", "300") if first else ("301", "101", "-300")
                )
                fields[9] = genome[100:200] if first else genome[300:400]
                line = "\t".join([*fields, f"ZZ:Z:{padding}"])
                (first_lines if first else second_lines).append(line)
            sam_path = root / "old" / "padded.sam"
            sam_path.write_text(
                "\n".join([*header_lines, *first_lines, *second_lines]) + "\n",
                encoding="utf-8",
            )
            run_command(["samtools", "view", "-u", "-o", str(padded), str(sam_path)])
            run_command(["samtools", "index", str(padded)])
            sam_path.unlink(missing_ok=True)
        for leftover in (Path(raw), Path(raw + ".bai")):
            leftover.unlink(missing_ok=True)

    cached = atomic_prepared_dir(
        [b"realign-fast-padded-v2"],
        ["samtools", "bwa"],
        names,
        build,
        cache_root=cache_root,
    )
    if cached is not None:
        copy_prepared_tree(cached, dest)
    else:
        build(dest)
    return str(dest / "old" / "padded.bam"), str(dest / "new" / "ref.fa")


@pytest.fixture(scope="module")
def padded_alignment(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    root = tmp_path_factory.mktemp("padded-realign")
    return _prepare_fast_padded_alignment(
        root, cache_root=realign_session_cache_root(tmp_path_factory)
    )


@needs_tools("bwa", "samtools", "samblaster")
@pytest.mark.parametrize("keep_fastq", [False, True], ids=["stream", "files"])
def test_997_codec_workers_do_not_expand_realign_collation_budget(
    tmp_path, padded_alignment, monkeypatch, ram, keep_fastq
):
    from tests.test_alignment_commands import _m1_core_levels

    _m1_core_levels(monkeypatch)
    # #1934: Live free RAM can make just one run fall back to file extraction.
    ram(8 * GIB)
    monkeypatch.setitem(settings, "cpu_threads", "auto")
    source, ref = padded_alignment
    outputs, requirements, fastqs = [], [], []
    # Equal 8M sort budgets: auto is 4 x 2M, explicit is 8 x 1M.
    for name, threads, memory in (("auto", None, "2M"), ("explicit", 8, "1M")):
        out = tmp_path / name
        result = realign_api(
            _args(
                source,
                ref=ref,
                outdir=out,
                threads=threads,
                memory=memory,
                aligner="bwa",
                native_aligners="off",
                keep_fastq=keep_fastq,
            )
        )
        outputs.append(_alignment_records(out / "padded_aligned.bam"))
        if not keep_fastq:
            requirements.append(result.details["host_requirement"]["memory_bytes"])
        else:
            fastqs.append(
                tuple(
                    gzip.decompress(path.read_bytes())
                    for path in sorted(out.glob("*.fastq.gz"))
                )
            )
    assert outputs[0] == outputs[1]
    if keep_fastq:
        assert fastqs[0] and fastqs[0] == fastqs[1]
    else:
        assert requirements[0] == requirements[1]


@pytest.mark.parametrize(("extract", "needed"), [(True, 10), (False, 5)])
def test_preflight_needs_room_for_the_extraction_only_when_extracting(
    tmp_path, monkeypatch, source, extract, needed
):
    fakes = _Fakes(monkeypatch)
    estimates = {"Name": (10, 4), "Coord": (3, 2)}  # (temp GB, final GB)
    monkeypatch.setattr(
        realign_resources,
        "get_free_space_needed",
        lambda _size, sort_type, **_k: estimates[sort_type],
    )
    Volumes(monkeypatch).free[tmp_path] = 0
    reads = tmp_path / "reads.fq"
    reads.write_text("", encoding="utf-8")
    args = _args(
        source,
        no_preflight=False,
        r1=None if extract else str(reads),
        keep_fastq=extract,
    )

    # Extraction's temp space is freed before alignment; its FASTQs are not:
    # max(10, 4 + 3 + 2) when extracting, 3 + 2 when not.
    with pytest.raises(
        WGSExtractError,
        match=f"~{needed} GiB disk on {re.escape(str(tmp_path))},.*--no-preflight",
    ):
        realign.run(args)
    assert fakes.extracted == [] and fakes.aligned == []


def test_stream_preflight_drops_only_the_fastqs_between_collate_and_sort(
    tmp_path,
    monkeypatch,
    source,
):
    estimates = {"Name": (10, 8), "Coord": (3, 2)}  # (temp GB, final GB)
    monkeypatch.setattr(
        realign_resources,
        "get_free_space_needed",
        lambda _size, sort_type, **_k: estimates[sort_type],
    )
    asked = [
        realign._disk_requirements(
            str(source), str(tmp_path), not streaming, 100, streaming=streaming
        )
        for streaming in (False, True)
    ]
    # Files: max(10, 8 + 3 + 2). Streaming: collate's spills drain as the
    # sorter's grow, so max(10, 3 + 2).
    assert asked == [[(str(tmp_path), 13 * GIB)], [(str(tmp_path), 10 * GIB)]]


@pytest.mark.parametrize("requested", ["bwa", "bwa-mem2", "auto"])
def test_stream_overlap_without_ram_uses_files_without_changing_aligner(
    tmp_path, monkeypatch, source, requested
):
    fakes = _Fakes(monkeypatch)
    ref = tmp_path / "ref.fa"
    ref.write_text(">c\nA\n", encoding="utf-8")
    monkeypatch.setattr(realign.bwa_mem2, "check_index", lambda *_a: None)
    monkeypatch.setattr(realign.bwa_mem2, "has_index", lambda *_a: True)
    monkeypatch.setattr(
        realign.bwa_mem2,
        "can_map",
        lambda *_a, **kw: kw.get("additional_ram_bytes", 0) == 0,
    )
    monkeypatch.setattr(short_reads, "get_tool_path", lambda *_a: "tool")
    monkeypatch.setattr(short_reads, "available_memory", lambda: 8 * 1024**3)
    monkeypatch.setattr(
        short_reads,
        "estimate_mapping_memory",
        lambda *_a, **_kw: MappingMemory(8 * 1024**3 - 32 * 1024**2, 0, 0, 0, 0),
    )
    checked = []
    monkeypatch.setattr(
        realign_steps,
        "check_mapping_memory",
        lambda *_a, **kw: checked.append(kw["additional_ram_bytes"]),
    )
    chosen = []

    def align_files(args, *, before_write):
        fakes.align(args, before_write=before_write)
        chosen.append(
            realign.align_cmd.short_read_aligner(
                args.aligner, str(ref), reads=args.read_count
            )
        )

    monkeypatch.setattr(realign.align_cmd, "run", align_files)
    realign.run(_args(source, ref=str(ref), aligner=requested))
    assert len(fakes.extracted) == 1 and not fakes.streamed
    assert chosen == ["bwa" if requested == "bwa" else "bwa-mem2"]
    assert all(extra == 0 for extra in checked)


def test_stream_reserves_the_estimated_collate_bucket_for_reporting_and_mapping(
    tmp_path, monkeypatch, source, caplog
):
    fakes = _Fakes(monkeypatch)
    monkeypatch.setattr(realign_mapping, "indexed_read_count", lambda *_a: 1_000_000)
    monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_a: 1_000_000)
    estimates, disk = [], []
    for ram in (1024**4, 1):  # the bucket fits beside alignment, then doesn't
        monkeypatch.setattr(realign_steps, "available_memory", lambda ram=ram: ram)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            realign.run(_args(source, aligner="bwa"))
        estimates.append(_preflight_gib(caplog, "memory"))
        disk.append(_preflight_gib(caplog, "disk"))
        (tmp_path / "x_aligned.bam").unlink()
    expected = realign.collate_working_memory(
        source, "2", "100M", records=1_000_000, max_record_bytes=400
    )
    assert len(fakes.streamed) == 1 and len(fakes.extracted) == 1
    assert fakes.streamed[0]["additional_ram_bytes"] == expected
    assert estimates[0] - estimates[1] == pytest.approx(expected / 1024**3, abs=0.01)
    assert disk[0] < disk[1]  # a stream writes no FASTQ files


@pytest.mark.parametrize("gib", [64, 2])
def test_whole_genome_input_streams_when_its_collate_bucket_fits_ram(
    tmp_path, monkeypatch, source, gib
):
    fakes = _Fakes(monkeypatch)
    sparse_truncate(source, 40 * 1024**3)
    monkeypatch.setattr(realign_mapping, "indexed_read_count", lambda *_a: 800_000_000)
    monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_a: 800_000_000)
    monkeypatch.setattr(realign, "calculate_bam_md5", lambda *_a: None)
    monkeypatch.setattr(realign_preparation, "calculate_bam_md5", lambda *_a: None)
    monkeypatch.setattr(realign, "resolve_reference", lambda *_a: None)
    monkeypatch.setattr(realign_preparation, "resolve_reference", lambda *_a: None)
    monkeypatch.setattr(short_reads, "available_memory", lambda: gib * 1024**3)
    monkeypatch.setattr(realign_steps, "available_memory", lambda: gib * 1024**3)
    realign.run(_args(source, aligner="bwa", threads=8, memory="2G"))
    if gib == 64:
        assert fakes.streamed and not fakes.extracted
    else:
        assert len(fakes.extracted) == 1 and not fakes.streamed
    assert len(fakes.aligned) == 1


def test_ample_disk_space_is_not_reported_as_a_warning(
    tmp_path, monkeypatch, source, roomy_disk, ram, caplog
):
    """Issue #549: every realign warned "~N GB free space required" though
    the disk had room; only a shortfall is worth a warning."""
    ram(128 * GIB)
    _Fakes(monkeypatch)
    monkeypatch.setattr(realign_mapping, "indexed_read_count", lambda *_a: 800_000_000)
    monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_a: 800_000_000)
    with caplog.at_level(logging.INFO):
        realign.run(_args(source, aligner="bwa", no_preflight=False))
    disk = [r for r in caplog.records if _DISK.search(r.getMessage())]
    assert disk and all(r.levelno < logging.WARNING for r in disk)


def test_late_stream_memory_change_retries_file_extraction(
    tmp_path, monkeypatch, source, roomy_disk, caplog
):
    caplog.set_level(logging.INFO)
    fakes = _Fakes(monkeypatch)
    monkeypatch.setattr(realign_mapping, "indexed_read_count", lambda *_a: 800_000_000)
    monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_a: 800_000_000)

    def unavailable(*_a, **_kw):
        raise realign.align_cmd.StreamingMemoryUnavailable("RAM changed")

    monkeypatch.setattr(realign.align_cmd, "align_bwa", unavailable)
    realign.run(_args(source, aligner="bwa", no_preflight=False))
    # Rechecked for FASTQ files kept until alignment, which streaming has none of.
    streamed, extracted = _disk_needs(caplog)
    assert extracted > streamed
    assert len(fakes.extracted) == 1 and len(fakes.aligned) == 1
    assert not list(tmp_path.glob(".collate_*"))


@pytest.mark.parametrize("provided_fastqs", [False, True])
def test_realign_uses_actual_input_count_before_extraction_for_memory_and_disk(
    tmp_path, monkeypatch, source, provided_fastqs, roomy_disk, ram, caplog
):
    caplog.set_level(logging.INFO)
    ram(128 * GIB)
    _Fakes(monkeypatch)
    ref = tmp_path / "ref.fa"
    ref.write_text(">c\nA\n", encoding="utf-8")
    Path(str(ref) + ".fai").write_text("c\t1\t3\t1\t2\n", encoding="utf-8")
    monkeypatch.setattr(realign.bwa_mem2, "check_index", lambda *_: None)

    def indexed_count(*_args):
        assert not provided_fastqs
        return 800_000_000

    monkeypatch.setattr(realign_mapping, "indexed_read_count", indexed_count)
    monkeypatch.setattr(realign_steps, "indexed_read_count", indexed_count)
    budgets = []
    monkeypatch.setattr(
        realign_steps,
        "check_mapping_memory",
        lambda *_a, **kwargs: budgets.append(("memory", kwargs["reads"])),
    )

    def align(args, *, before_write=None, **_kwargs):
        if before_write is not None:
            before_write()
        budgets.append(("align", args.read_count))
        _write_alignment(args)

    monkeypatch.setattr(realign.align_cmd, "run", align)
    monkeypatch.setattr(realign.align_cmd, "align_bwa", align)
    overrides = {}
    if provided_fastqs:
        for mate in ("r1", "r2"):
            fastq = tmp_path / f"{mate}.fq"
            fastq.write_text("@r\nA\n+\nI\n", encoding="utf-8")
            overrides[mate] = str(fastq)
    realign.run(
        _args(source, ref=str(ref), aligner="bwa-mem2", no_preflight=False, **overrides)
    )
    expected = 2 if provided_fastqs else 800_000_000
    assert budgets == [("memory", expected), ("align", expected)]
    # 800 million reads need room on disk; two reads in a 4-byte input don't.
    (needed,) = _disk_needs(caplog)
    assert (needed > 0) == (not provided_fastqs)


_CACHED_GATK_TOOL: tuple[str, bool] | None = None


@pytest.mark.parametrize("no_preflight", [False, True])
@pytest.mark.parametrize("reads", [800_000_000, None])
def test_ultima_realign_counts_index_once_and_passes_through_unknown_counts(
    tmp_path, monkeypatch, source, no_preflight, reads, roomy_disk, caplog
):
    global _CACHED_GATK_TOOL
    from wgsextract_cli.core import gatk_engines

    if _CACHED_GATK_TOOL is None:
        _CACHED_GATK_TOOL = gatk_engines.resolve_gatk_tool()
    resolved_gatk = _CACHED_GATK_TOOL
    monkeypatch.setattr(
        gatk_engines, "resolve_gatk_tool", lambda *_a, **_kw: resolved_gatk
    )
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    calls = []

    def count(*_args):
        calls.append("idxstats")
        return reads

    monkeypatch.setattr(realign_mapping, "indexed_read_count", count)
    monkeypatch.setattr(realign_steps, "indexed_read_count", count)

    def align_ultima(args, *_a, before_write):
        before_write()
        calls.append(("align", args.read_count))
        Path(tmp_path, "x_aligned.bam").write_text("aligned", encoding="utf-8")
        Path(tmp_path, "x_aligned.bam.bai").write_text("index", encoding="utf-8")

    monkeypatch.setattr(realign.align_cmd, "align_ultima", align_ultima)
    realign.run(
        _args(source, platform="ultima", aligner="bwa", no_preflight=no_preflight)
    )
    assert calls == ["idxstats", ("align", reads)]
    # The count sizes the disk check; unknown, the small input's size does.
    # --no-preflight still prints the requirement.
    (needed,) = _disk_needs(caplog)
    assert (needed > 0) == (reads is not None)


def test_2642_streamed_realign_passes_non_oversubscribed_shares_to_mapper_and_sorter(
    tmp_path, monkeypatch, source, roomy_disk, ram
):
    ram(128 * GIB)
    _Fakes(monkeypatch)
    seen: list[tuple[int | None, int | None, list[list[str]]]] = []

    def capture_align(args, *, upstream=(), before_write=None, **_kwargs):
        if before_write is not None:
            before_write()
        seen.append(
            (
                args.alignment_threads,
                args.sort_threads,
                [[str(tok) for tok in stage] for stage in upstream],
            )
        )
        _write_alignment(args)

    monkeypatch.setattr(realign.align_cmd, "align_bwa", capture_align)
    realign.run(_args(source, aligner="bwa", threads=8))

    assert len(seen) == 1
    mapper_t, sort_t, upstream = seen[0]
    assert mapper_t is not None and sort_t is not None
    assert mapper_t < 8
    upstream_eff = sum(
        1 + int(stage[stage.index("-@") + 1]) if "-@" in stage else 1
        for stage in upstream
    )
    duplicates = realign.align_cmd.duplicate_marker(paired=True)
    extra_stage = 1 if duplicates == "samblaster" else 0
    assert upstream_eff + mapper_t + sort_t + extra_stage <= 8


# #2783 review: chunked groups are level-1 BAM whatever the final format. A
# 108 GB input CRAM's synthetic sizes: groups 108e9 x 2.75 x 125/108 =
# 343.75e9 B; final CRAM 194.4e9 and BAM 297e9 B; whole-run spills 324e9 B plus
# 33 x 0.65 x 100 MiB merging; a 54e9 B chunk's spills 162e9 B plus the same.
_2783_INPUT_BYTES = 108_000_000_000
_2783_GROUPS = 343_750_000_000
_2783_INDEX = 7_200  # 2.4 bytes per base of the 3,000-base reference
_2783_SPILL = 326_249_195_520
_2783_CHUNK_SPILL = 164_249_195_520
# #2898: the largest group's 2/3 of the input sorts with the whole merge
# allowance, which doesn't shrink with the group.
_2783_GROUP_SPILL = 218_249_195_520
# chr1's group holds 2/3 of the input, chr2's 1/3, the unplaced reads none.
_2783_PLAN = ChunkPlan(
    [], [54_000_000_000] * 2, {"chr1": 72_000_000_000, "chr2": 36_000_000_000}
)


def _2783_chunked_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    output_format: str = "CRAM",
    split_scratch: bool = False,
    chunked: bool = True,
    done_bytes: int = 0,
) -> tuple[Path, Path, list[tuple[str, int]]]:
    out, scratch = tmp_path / "out", tmp_path / "scratch"
    out.mkdir()
    scratch.mkdir()
    source = out / "in.cram"
    source.touch()
    reference = tmp_path / "ref.fa"
    (tmp_path / "ref.fa.fai").write_text(
        "chr1\t2000\t6\t60\t61\nchr2\t1000\t2046\t60\t61\n", encoding="utf-8"
    )
    volumes = Volumes(monkeypatch)
    volumes.free.update({out: 1024, scratch: 1024} if split_scratch else {out: 1024})
    volumes.sizes[source] = _2783_INPUT_BYTES
    monkeypatch.setitem(
        settings, "temp_directory", str(scratch) if split_scratch else None
    )
    disk = realign_resources._long_read_disk_requirements(
        str(source),
        str(out),
        output_format=output_format,
        extract=False,
        threads="1",
        memory="100M",
        plan=_2783_PLAN if chunked else None,
        reference=str(reference) if chunked else None,
        done_bytes=done_bytes,
    )
    return out, scratch, disk


@pytest.mark.parametrize(
    ("output_format", "assembling"),
    [
        # Merging the first group: every level-1 group plus 2/3 of the output.
        ("CRAM", _2783_GROUPS + 129_600_000_000),
        ("BAM", _2783_GROUPS + 198_000_000_000),
    ],
)
def test_2783_chunked_disk_budgets_level1_bam_groups_beside_the_output(
    tmp_path, monkeypatch, output_format, assembling
):
    out, _, disk = _2783_chunked_disk(
        tmp_path, monkeypatch, output_format=output_format
    )
    assert disk == [(str(out), _2783_GROUP_SPILL + assembling)]

    phases = realign_resources._long_read_disk(
        str(out / "in.cram"),
        output_format=output_format,
        threads="1",
        memory="100M",
        plan=_2783_PLAN,
        sequences=[("chr1", 2000), ("chr2", 1000)],
    ).chunk_phases
    assert phases == (
        (_2783_GROUPS + _2783_INDEX, _2783_CHUNK_SPILL),
        (assembling, _2783_GROUP_SPILL),
    )


def test_2783_split_volume_chunked_disk_keeps_groups_on_the_output_volume(
    tmp_path, monkeypatch
):
    """The scratch volume holds only sort spills, so the output volume alone
    must hold the level-1 groups; an interrupted run's work directory is
    credited against them."""
    out, scratch, disk = _2783_chunked_disk(
        tmp_path, monkeypatch, split_scratch=True, done_bytes=100_000_000_000
    )
    assert disk == [
        (str(out), _2783_GROUPS + 129_600_000_000 - 100_000_000_000),
        (str(scratch), _2783_GROUP_SPILL),
    ]


@pytest.mark.parametrize("split_scratch", [False, True])
def test_2783_unchunked_long_read_disk_keeps_its_cram_output_estimate(
    tmp_path, monkeypatch, split_scratch
):
    out, scratch, disk = _2783_chunked_disk(
        tmp_path, monkeypatch, split_scratch=split_scratch, chunked=False
    )
    cram = 194_400_000_000
    assert disk == (
        [(str(out), cram), (str(scratch), _2783_SPILL)]
        if split_scratch
        else [(str(out), _2783_SPILL + cram)]
    )


def test_long_read_new_alignment_uses_the_long_read_index_allowance_2870(tmp_path):
    out = str(tmp_path / "x_aligned.bam")
    output = 3 * 10**10
    lengths = (248_956_422,)
    _, long_read = new_alignment(out, output, atomic=False, long_read_lengths=lengths)
    _, short_read = new_alignment(out, output, atomic=False)
    assert long_read.bytes == long_read_index_bytes(output, lengths) == 6 * 10**7
    assert short_read.bytes == alignment_index_bytes(output) == 3 * 10**8


@pytest.mark.parametrize(
    ("preset", "output_format"),
    [("map-ont", "BAM"), ("sr", "BAM"), ("map-ont", "CRAM")],
)
def test_dry_run_index_allowance_matches_the_estimator_2870(
    tmp_path, preset, output_format
):
    """#2870 review: the dry-run chose the long-read index allowance by
    platform, so --platform ont --preset sr planned 1/500 while the estimator
    kept 1/100. Both now select by aligner, preset and output format."""
    reads = tmp_path / "ont.cram"
    with reads.open("wb") as handle:
        handle.truncate(10**9)
    ref = tmp_path / "ref.fa"
    ref.write_bytes(b"")
    Path(f"{ref}.fai").write_text("chr1\t248956422\t0\t60\t61\n", encoding="utf-8")
    estimate = estimate_resources(
        "realign", input_paths=[str(reads)], output_dir=str(tmp_path),
        reference=str(ref), aligner="minimap2", preset=preset,
        output_format=output_format,
    )  # fmt: skip
    [disk] = [disk for disk in estimate.resources[1:] if disk.paths]
    output = disk.components["output"]
    lengths = long_read_index_lengths("minimap2", preset, output_format, str(ref))
    assert index_allowance(output, lengths) == disk.components["indexes"]
    assert (lengths is not None) == (preset != "sr" and output_format == "BAM")


# Upper margins over measured assembly and mapping spills: the larger observed
# estimate/measured ratio of #2838's HG002 slice (assembly 1.41x) and #2870's
# HG003 slice (assembly 3.37x, mapping 2.98x), plus about 1% slack.
_ASSEMBLY_SPILL_MARGIN = 3.4
_MAPPING_SPILL_MARGIN = 3.0
# #2838's largest level-1 group held 369,774,049 of 3,188,073,744 group bytes
# (saved group sizes; its plan.contigs wasn't archived, so the input share is
# approximated by the group share). Each contig here is a group of its own.
_2898_LARGEST_GROUP = 369_774_049
_2898_PLAN = ChunkPlan(
    [],
    [1],
    {
        "c0": _2898_LARGEST_GROUP,
        **{f"c{n}": (3_188_073_744 - _2898_LARGEST_GROUP) // 9 for n in range(1, 10)},
    },
)


@pytest.mark.parametrize(
    ("input_name", "input_bytes"),
    [("slice.bam", 2_080_508_963), ("slice.cram", 1_150_647_117)],
)
def test_2898_assembly_reserves_the_measured_largest_group_spill(
    tmp_path, monkeypatch, input_name, input_bytes
):
    # #2838 source: wt-2838-final/out/2838/representative/assemble-disk.json
    # and comparison.json: 547,480,474 B of assembly spills (50 ms samples,
    # samtools sort -@1 -m16M). Scaling the whole slice's spill, merge
    # allowance included, by the group's share reserved about 0.44-0.45 GB.
    source = tmp_path / input_name
    source.touch()
    Volumes(monkeypatch).sizes[source] = input_bytes
    _, (_, assembly_spill) = realign_resources._long_read_disk(
        str(source),
        output_format="BAM",
        threads="1",
        memory="16M",
        plan=_2898_PLAN,
        sequences=[(f"c{n}", 100) for n in range(10)],
    ).chunk_phases
    measured = 547_480_474
    assert measured <= assembly_spill <= measured * _ASSEMBLY_SPILL_MARGIN


# #2870's HG003 ONT verification: ten 500 kb windows on chr2, chr6, chr11,
# chr17 and chrX streamed into a 167,941,209 B BAM; plan.contigs as planned.
_HG003_PLAN = ChunkPlan(
    [],
    [56_338_162, 59_888_940, 51_703_646],
    {
        "chr2": 38_771_901,
        "chr6": 35_119_201,
        "chr11": 37_649_441,
        "chr17": 37_254_529,
        "chrX": 19_135_676,
    },
)
_GRCH38_PRIMARY = (
    ("chr1", 248_956_422), ("chr2", 242_193_529), ("chr3", 198_295_559),
    ("chr4", 190_214_555), ("chr5", 181_538_259), ("chr6", 170_805_979),
    ("chr7", 159_345_973), ("chr8", 145_138_636), ("chr9", 138_394_717),
    ("chr10", 133_797_422), ("chr11", 135_086_622), ("chr12", 133_275_309),
    ("chr13", 114_364_328), ("chr14", 107_043_718), ("chr15", 101_991_189),
    ("chr16", 90_338_345), ("chr17", 83_257_441), ("chr18", 80_373_285),
    ("chr19", 58_617_616), ("chr20", 64_444_167), ("chr21", 46_709_983),
    ("chr22", 50_818_468), ("chrX", 156_040_895), ("chrY", 57_227_415),
)  # fmt: skip


def test_2898_assembly_and_mapping_spills_bound_the_hg003_slice(tmp_path, monkeypatch):
    # #2870 source: out/2870/verify-hg003/{plan.json,peaks.json,comparison.json}
    # (50 ms samples, samtools sort -@1 -m16M, at 59c3ae91c). The largest
    # group, chr2's (input share 0.23088), spilled 39,253,510 B; the largest
    # group spill was chr11's 39,283,545 B; chunk 1 spilled 68,558,392 B.
    # The whole input's spill is below the merge cap here, so the per-group
    # reservation equals the pre-#2898 share-scaled one.
    source = tmp_path / "slice.bam"
    source.touch()
    Volumes(monkeypatch).sizes[source] = 167_941_209
    (_, mapping_spill), (_, assembly_spill) = realign_resources._long_read_disk(
        str(source),
        output_format="BAM",
        threads="1",
        memory="16M",
        plan=_HG003_PLAN,
        sequences=list(_GRCH38_PRIMARY),
    ).chunk_phases
    assert 39_283_545 <= assembly_spill <= 39_253_510 * _ASSEMBLY_SPILL_MARGIN
    assert 68_558_392 <= mapping_spill <= 68_558_392 * _MAPPING_SPILL_MARGIN


def test_direct_disk_fallback_recomputes_bwa_memory_floor(tmp_path, monkeypatch):
    from tests.htslib_helpers import write_fasta
    from wgsextract_cli.core.native_aligners import AlignerCommand, NativeAligner

    ref = str(tmp_path / "ref.fa")
    write_fasta(Path(ref), {"chr1": "ACGT" * 100})
    source = tmp_path / "reads.bam"
    source.write_bytes(b"reads")
    job = realign_preparation.RealignJob(input=str(source), threads=1)
    native = NativeAligner(
        "bwa-mem3", "wgse-bwa-mem3-compact", "compact", "compact", "1", "1", False
    )
    staged = AlignerCommand("bwa", native, staged=True, options=("--compat=bwa-mem",))
    monkeypatch.setattr(
        realign_resources.align_cmd,
        "short_read_command",
        lambda *args, **kwargs: (staged, "64M"),
    )
    monkeypatch.setattr(
        realign_resources, "preflight_resources", lambda estimate: estimate()
    )
    monkeypatch.setattr(
        realign_resources,
        "try_direct_realign",
        lambda job, reported, workspace, **kwargs: short_reads.DiskFallback(
            AlignerCommand("bwa"), "64M", reported
        ),
    )
    observed = []
    real_floor = realign_resources.least_mapping_memory

    def floor(reference, tool, **kwargs):
        observed.append(tool)
        return real_floor(reference, tool, **kwargs)

    monkeypatch.setattr(realign_resources, "least_mapping_memory", floor)
    realign_resources._report_resource_estimates(
        job,
        ref,
        str(tmp_path / "out"),
        "1",
        "64M",
        100,
        input_paths=[str(source)],
        need_extract=True,
        paired=True,
        read_length=100,
    )
    assert observed == ["bwa"]
