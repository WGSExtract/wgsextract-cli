"""Focused realign resources regressions."""

import gzip
import json
import logging
import platform
import re
from pathlib import Path

import pytest

from tests.disk_volumes import GIB, Volumes
from tests.htslib_helpers import needs_tools, write_fasta, write_read_pairs
from tests.http_server import serving
from tests.prepared_data import sparse_truncate
from tests.realign_fixtures import (
    _BWA_INDEX_SUFFIXES,
    _old_alignment_lines,
    atomic_prepared_dir,
    copy_prepared_tree,
    prepare_realign_sample,
    realign_genome,
)
from tests.realign_fixtures import (
    reuse_realign_tool_versions as reuse_realign_tool_versions,
)
from tests.session_probe_cache import install_session_probe_cache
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
from wgsextract_cli.api.reads import realign as realign_api
from wgsextract_cli.commands import _extract_helpers, realign
from wgsextract_cli.commands.alignment import short_reads
from wgsextract_cli.commands.realignment import mapping as realign_mapping
from wgsextract_cli.commands.realignment import preparation as realign_preparation
from wgsextract_cli.commands.realignment import resources as realign_resources
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.core.alignment.memory import MappingMemory
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_realign_tool_versions")


@pytest.fixture(autouse=True)
def _reuse_session_probes(
    reuse_realign_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    del reuse_realign_tool_versions
    install_session_probe_cache(monkeypatch, tmp_path_factory)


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
        records.append(_view("view", str(output)))
    assert records[0] == records[1]


def _prepare_uncompressed_padded_alignment(dest: Path) -> tuple[str, str]:
    """Build a ~28 MB uncompressed BGZF BAM large enough that 4x2M collation
    exceeds the 64-bucket floor (while 8x2M would clamp to 64), without paying
    zlib decompression on incompressible random padding."""
    genome = realign_genome()
    names = (
        "new/ref.fa",
        "new/ref.fa.fai",
        *(f"new/ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES),
        "old/padded.bam",
        "old/padded.bam.bai",
    )

    def build(root: Path) -> None:
        (root / "old").mkdir(parents=True, exist_ok=True)
        (root / "new").mkdir(parents=True, exist_ok=True)
        ref = write_fasta(root / "new" / "ref.fa", {"chr1": genome})
        padding = "A" * 92_000
        raw_lines = _old_alignment_lines(genome)
        sam = root / "old" / "padded.sam"
        with sam.open("w", encoding="utf-8") as handle:
            for row in raw_lines:
                if row.startswith("@"):
                    handle.write(row + "\n")
                    continue
                fields = row.split("\t")
                first = int(fields[1]) & 64
                fields[3], fields[7], fields[8] = (
                    ("101", "301", "300") if first else ("301", "101", "-300")
                )
                fields[9] = genome[100:200] if first else genome[300:400]
                handle.write("\t".join([*fields, f"ZZ:Z:{padding}"]) + "\n")
        bam = root / "old" / "padded.bam"
        run_command(["samtools", "sort", "-l", "0", "-o", str(bam), str(sam)])
        sam.unlink()
        run_command(["samtools", "index", str(bam)])
        run_command(["bwa", "index", str(ref)])

    cached = atomic_prepared_dir(
        [b"realign-padded-uncompressed-v1"],
        ["samtools", "bwa"],
        names,
        build,
    )
    if cached is not None:
        copy_prepared_tree(cached, dest)
    else:
        build(dest)
    bam_path = str(dest / "old" / "padded.bam")
    assert _extract_helpers._collate_buckets(bam_path, "4", "2M") > 64
    assert _extract_helpers._collate_buckets(
        bam_path, "8", "2M"
    ) < _extract_helpers._collate_buckets(bam_path, "4", "2M")
    return bam_path, str(dest / "new" / "ref.fa")


@pytest.fixture(scope="module")
def padded_alignment(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    root = tmp_path_factory.mktemp("padded-realign")
    return _prepare_uncompressed_padded_alignment(root)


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
        outputs.append(_view("view", str(out / "padded_aligned.bam")))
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


@pytest.mark.parametrize("no_preflight", [False, True])
@pytest.mark.parametrize("reads", [800_000_000, None])
def test_ultima_realign_counts_index_once_and_passes_through_unknown_counts(
    tmp_path, monkeypatch, source, no_preflight, reads, roomy_disk, caplog
):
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
    # The count sizes the disk check; unknown, the 4-byte input's size does.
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
