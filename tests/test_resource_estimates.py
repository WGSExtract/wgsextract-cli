import argparse
import array
import gzip
import json
import logging
import math
import platform as host_platform
import random
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.prepared_data import sparse_truncate
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.cli.registration.call import cmd_small
from wgsextract_cli.commands.alignment import common, preparation
from wgsextract_cli.commands.call import bcftools, contig_calling, gatk
from wgsextract_cli.commands.call.setup import CallerSetup
from wgsextract_cli.commands.reads import align, realign
from wgsextract_cli.commands.reads import files as bam
from wgsextract_cli.commands.realignment import long_reads as realign_long_reads
from wgsextract_cli.commands.realignment import mapping as realign_mapping
from wgsextract_cli.commands.realignment import preparation as realign_preparation
from wgsextract_cli.commands.realignment import resources as realign_resources
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.core import _resource_pipeline as pipeline
from wgsextract_cli.core import resource_estimates as resources
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.alignment.metadata import get_bam_header

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()


GIB = 1024**3
H2_READS = 679_639_896


@pytest.mark.parametrize(
    ("available", "budget", "status"),
    [(7, 8, "LOW"), (8, 8, "OK"), (10, 8, "OK"), (12, 12, "OK")],
)
def test_3041_vep_preflight_matches_the_selected_build(
    tmp_path, monkeypatch, available, budget, status
):
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: available * GIB)
    monkeypatch.setattr(
        alignment_memory,
        "windows_commit_limits",
        lambda: alignment_memory.WindowsCommitLimits(None),
    )
    estimate = resources.estimate_vep_download(str(tmp_path), variations=True)
    disk, memory = estimate.resources
    assert (memory.estimated_bytes, memory.status) == (budget * GIB, status)
    assert estimate.build_in_batches == (available < 12)
    assert disk.components["cache"] == resources.VEP_RS_CACHE_BYTES[True]


@pytest.mark.parametrize(
    ("limits", "available", "status"),
    [
        (alignment_memory.WindowsCommitLimits(10 * GIB), 10, "OK"),
        (alignment_memory.WindowsCommitLimits(None, job=8 * GIB), 8, "OK"),
        (alignment_memory.WindowsCommitLimits(18 * GIB, process=7 * GIB), 7, "LOW"),
    ],
)
def test_3041_vep_batches_when_windows_commit_is_tighter_than_ram(
    tmp_path, monkeypatch, limits, available, status
):
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 16 * GIB)
    monkeypatch.setattr(alignment_memory, "windows_commit_limits", lambda: limits)
    estimate = resources.estimate_vep_download(str(tmp_path), variations=True)
    assert estimate.build_in_batches
    memory = estimate.resources[1]
    assert (memory.available_bytes, memory.status) == (available * GIB, status)


@pytest.mark.parametrize(
    "options",
    [{"variations": False}, {"assembly": "GRCh37"}, {"species": "mus_musculus"}],
)
def test_3041_other_vep_builds_keep_the_single_pass_budget(
    tmp_path, monkeypatch, options
):
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * GIB)
    estimate = resources.estimate_vep_download(
        str(tmp_path), **{"variations": True, **options}
    )
    assert not estimate.build_in_batches
    assert estimate.resources[1].status == "LOW"


def test_arm_deepvariant_inference_floor_survives_fewer_shards_and_small_regions(
    source, tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 24 * GIB)
    options = {
        "input_paths": [str(source)],
        "output_dir": str(tmp_path),
        "region": "chr20:1-1000",
    }
    one = resources.estimate_resources("deepvariant", threads="1", **options)
    sixteen = resources.estimate_resources("deepvariant", threads="16", **options)
    assert one.resources[0].estimated_bytes == sixteen.resources[0].estimated_bytes
    assert one.resources[0].status == "LOW"
    with caplog.at_level(logging.INFO):
        resources.report_resources(one)
    assert "LOW" in caplog.text
    assert "inference memory floor" in caplog.text
    many = resources.estimate_resources("deepvariant", threads="32", **options)
    assert many.resources[0].estimated_bytes > sixteen.resources[0].estimated_bytes
    mitigated = resources.estimate_resources(
        "deepvariant", threads="8", inference_batch_size=256, **options
    )
    assert mitigated.resources[0].estimated_bytes < one.resources[0].estimated_bytes
    assert mitigated.resources[0].status == "OK"


@pytest.mark.parametrize(
    ("batch", "shards", "fits"),
    [
        (256, "3", False),
        (128, "3", True),
        (128, "4", False),
        (64, "4", False),
    ],
)
def test_3043_arm_deepvariant_batch_and_shards_both_bound_an_8_gib_run(
    source, tmp_path, monkeypatch, batch, shards, fits
):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * GIB)
    estimate = resources.estimate_resources(
        "deepvariant",
        input_paths=[str(source)],
        output_dir=str(tmp_path),
        region="chr20:1-1000",
        threads=shards,
        inference_batch_size=batch,
    )
    assert (estimate.resources[0].status == "OK") is fits


# hs38DH: GRCh38's primary contigs, then 3,341 alt/decoy/HLA contigs (one here).
HS38_PRIMARY = {
    "chr1": 248956422, "chr2": 242193529, "chr3": 198295559, "chr4": 190214555,
    "chr5": 181538259, "chr6": 170805979, "chr7": 159345973, "chr8": 145138636,
    "chr9": 138394717, "chr10": 133797422, "chr11": 135086622,
    "chr12": 133275309, "chr13": 114364328, "chr14": 107043718,
    "chr15": 101991189, "chr16": 90338345, "chr17": 83257441, "chr18": 80373285,
    "chr19": 58617616, "chr20": 64444167, "chr21": 46709983, "chr22": 50818468,
    "chrX": 156040895, "chrY": 57227415, "chrM": 16569,
}  # fmt: skip
HS38DH = {**HS38_PRIMARY, "decoys": 129060516}


def _whole_genome(tmp_path):
    ref = tmp_path / "hs38DH.fa"
    ref.write_text(">x\n", encoding="utf-8")
    Path(f"{ref}.fai").write_text(
        "".join(f"{name}\t{length}\t0\t60\t61\n" for name, length in HS38DH.items()), encoding='utf-8'
    )  # fmt: skip
    return resources.dv_calling_regions(HS38DH, None), ref


def test_native_ont_deepvariant_budgets_the_read_phase_merge_739(tmp_path, monkeypatch):
    """#739: wgse-deepvariant's ONT postprocess first merges every read's
    phase, about 4.2 GiB for HG002's 81 GB whole-genome ONT CRAM."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)
    cram = tmp_path / "PAO83395.cram"
    sparse_truncate(cram, 81_375_294_252)
    _regions, ref = _whole_genome(tmp_path)
    options = {
        "input_paths": [str(cram)],
        "output_dir": str(tmp_path),
        "reference": str(ref),
        "threads": "4",
        "inference_batch_size": 256,
        "deepvariant_native": True,
    }

    def stage(model):
        estimate = resources.estimate_resources(
            "deepvariant", deepvariant_model=model, **options
        )
        return estimate.resources[0].components["largest_sequential_stage"]

    assert stage("ONT_R104") > stage("WGS")
    assert stage("ONT_R104") > 4.2 * GIB + GIB


def test_dv_partitions_reproduce_the_173_whole_genome_run(tmp_path):
    regions, _ref = _whole_genome(tmp_path)
    # postprocess_variants' logged partitions: chr1-3, 4-7, 8-12, 13-20, chr21+.
    assert resources.dv_partition_bases(regions, 5) == [
        689445510, 701904766, 685692706, 700430089, 439873846
    ]  # fmt: skip
    assert resources.dv_partition_bases([("chr1", 0, 3)], 4) is None


def test_whole_genome_deepvariant_budgets_postprocess_on_x86(
    source, tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)
    _regions, ref = _whole_genome(tmp_path)
    options = {
        "input_paths": [str(source)],
        "output_dir": str(tmp_path),
        "reference": str(ref),
        "threads": "5",
    }
    estimate = resources.estimate_resources("deepvariant", **options)
    stage = estimate.resources[0].components["largest_sequential_stage"]
    # #173 measured 25-30 GB; workers were killed before their peaks.
    assert 30 * GIB < stage < 40 * GIB
    assert any("5 workers over 5 partitions" in note for note in estimate.notes)
    regional = resources.estimate_resources("deepvariant", region="chr20", **options)
    assert regional.resources[0].components["largest_sequential_stage"] == 16 * GIB
    exome = resources.estimate_resources(
        "deepvariant", deepvariant_model="WES", **options
    )
    assert exome.resources[0].components["largest_sequential_stage"] == 16 * GIB


@pytest.mark.parametrize(
    ("threads", "available", "cpus", "partitions"),
    [
        (5, None, 5, 5),  # Unknown RAM: DeepVariant's default.
        (5, 64 * GIB, 5, 5),
        (5, 16 * GIB, 5, 19),  # More, smaller partitions keep every worker.
        (16, 12 * GIB, 10, 118),  # Fewer workers once partitions stop shrinking.
    ],
)
def test_postprocess_plan_fits_available_memory(
    tmp_path, threads, available, cpus, partitions
):
    regions, _ref = _whole_genome(tmp_path)
    plan = resources.plan_dv_postprocess(regions, threads, available)
    assert (plan.cpus, plan.partitions) == (cpus, partitions)
    assert plan.fits is (None if available is None else True)
    if available is not None:
        assert plan.peak_bytes <= available - GIB


def test_postprocess_plan_without_num_partitions_only_lowers_workers(tmp_path):
    regions, _ref = _whole_genome(tmp_path)
    # Fewer workers sort bigger partitions, so whole-genome RAM barely drops.
    plans = [
        resources.plan_dv_postprocess(regions, 5, gib * GIB, partitions=False)
        for gib in (16, 32, 40)
    ]
    assert [(p.cpus, p.partitions, p.fits) for p in plans] == [
        (1, 1, False),
        (1, 1, True),
        (5, 5, True),
    ]


def test_postprocess_plan_reports_when_one_worker_cannot_fit(tmp_path):
    regions, _ref = _whole_genome(tmp_path)
    plan = resources.plan_dv_postprocess(regions, 8, 1 * GIB)
    assert (plan.cpus, plan.fits) == (1, False)
    assert plan.worker_bytes > resources.DV_WORKER_BASE_BYTES


def test_realign_staged_fastqs_are_budgeted_on_the_temporary_volume(
    tmp_path, source, monkeypatch
):
    out = str(tmp_path / "out")
    spill = str(tmp_path / "spill")
    monkeypatch.setattr(pipeline, "_disk_space", lambda path: (path, 100 * GIB))
    estimate = resources.estimate_resources(
        "realign",
        input_paths=[str(source)],
        output_dir=out,
        temp_dir=spill,
        fastq_dir=spill,
        extract_fastq=True,
        reads=1000,
    )
    disks = {
        row.paths[0]: row
        for row in estimate.resources
        if row.resource == "disk" and row.paths
    }
    assert "extracted_fastqs" in disks[spill].components
    assert "extracted_fastqs" not in disks[out].components


def test_regional_gatk_and_scatter_artifacts_are_budgeted_on_the_selected_volume(
    monkeypatch,
):
    monkeypatch.setattr(pipeline, "_input_size", lambda _: 100 * 1024**2)
    monkeypatch.setattr(pipeline, "_disk_space", lambda path: (path, 100 * GIB))
    estimate = resources.estimate_resources(
        "gatk",
        input_paths=["input.cram"],
        output_dir="output",
        temp_dir="scratch",
        gatk_staging_dir="scratch",
        region="chrM",
        gatk_workers=2,
    )
    disks = {
        row.paths[0]: row
        for row in estimate.resources
        if row.resource == "disk" and row.paths
    }
    expected = {"regional_bam", "scatter_parts", "scatter_indexes"}
    assert expected <= disks["scratch"].components.keys()
    assert not expected & disks["output"].components.keys()


# A CRAM holds the same reads in about 12/80 of the BAM's bytes.
@pytest.mark.parametrize(
    "name,size", [("chr20.bam", 1_093_938_924), ("chr20.cram", 164_090_839)]
)
def test_gatk_gvcf_disk_is_budgeted_beside_the_vcf_863(tmp_path, name, size):
    """Issue #863: `call small --caller gatk --reference-evidence gvcf` keeps the partitions'
    gVCF parts, their gathered copy and the published gVCF on the output
    volume; HG002's 1.09 GB chr20 BAM gave a 28.3 MB gVCF (GQ bands
    10,20,30,60), and three copies of it must fit the budget. #1009 review:
    the gVCF doesn't shrink with CRAM compression, so the same reads as a
    CRAM get the same budget."""
    alignment = tmp_path / name
    with open(alignment, "wb") as sparse:
        sparse.truncate(size)

    def disk(gvcf):
        estimate = resources.estimate_resources(
            "gatk", input_paths=[str(alignment)], output_dir=str(tmp_path),
            reference_evidence=gvcf,
        )  # fmt: skip
        return {
            name: value
            for row in estimate.resources
            if row.resource == "disk"
            for name, value in row.components.items()
        }

    assert "reference_evidence" not in disk(False)
    assert sum(value for name, value in disk(True).items() if name.startswith("reference_evidence")) >= 3 * 28_320_658  # fmt: skip


def _tiny_bam(tmp_path: Path) -> tuple[Path, Path]:
    """A one-read BAM on a 100 bp chr1, and its reference."""
    seq = "ACGT" * 25
    ref = tmp_path / "ref.fa"
    ref.write_bytes(f">chr1\n{seq}\n".encode("ascii"))
    Path(f"{ref}.fai").write_bytes(b"chr1\t100\t6\t100\t101\n")
    bam_path = tmp_path / "tiny.bam"
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 100}],
        }
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            seg = _pysam.AlignedSegment(out.header)
            seg.query_name = "r1"
            seg.flag = 0
            seg.reference_id = 0
            seg.reference_start = 0
            seg.mapping_quality = 60
            seg.cigartuples = [(0, 20)]
            seg.query_sequence = seq[:20]
            seg.query_qualities = _pysam.qualitystring_to_array("I" * 20)
            out.write(seg)
        _pysam.index(str(bam_path))
    else:
        ref = write_fasta(ref, {"chr1": seq})
        read = f"r1\t0\tchr1\t1\t60\t20M\t*\t0\t0\t{seq[:20]}\t{'I' * 20}"
        sam_to_bam(
            ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:100", read], bam_path
        )
    return bam_path, ref


@pytest.fixture
def source(tmp_path):
    source = tmp_path / "input.cram"
    source.write_bytes(b"x" * 1200)
    return source


def test_streamed_collation_spill_drains_within_the_temporary_sort_estimate(
    tmp_path, source, monkeypatch
):
    output, scratch = str(tmp_path / "output"), str(tmp_path / "scratch")
    monkeypatch.setattr(pipeline, "_disk_space", lambda path: (path, 100 * GIB))
    estimate = resources.estimate_resources(
        "realign",
        input_paths=[str(source)],
        output_dir=output,
        temp_dir=scratch,
        reads=1000,
        additional_ram_bytes=64 * 1024**2,
    )
    disks = {
        row.paths[0]: row
        for row in estimate.resources
        if row.resource == "disk" and row.paths
    }
    # Collate's buckets are deleted as they drain while the sorter's spills grow.
    assert set(disks[scratch].components) == {"temporary"}
    assert "temporary" not in disks[output].components


def test_h2_envelope_reuses_memory_model_and_scales_disk_by_input_reads(
    tmp_path, source, monkeypatch
):
    reference = tmp_path / "ref.fa"
    reference.write_text(">chr1\nA\n", encoding="utf-8")
    Path(str(reference) + ".fai").write_text("chr1\t3217346917\t0\t1\t2\n", encoding="utf-8")  # fmt: skip
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)
    monkeypatch.setattr(
        alignment_memory,
        "windows_commit_limits",
        lambda: alignment_memory.WindowsCommitLimits(64 * GIB, 20 * GIB),
    )
    monkeypatch.setattr(pipeline, "_disk_space", lambda _: ("same", 500 * GIB))
    options = {
        "input_paths": [str(source)],
        "output_dir": str(tmp_path),
        "reference": str(reference),
        "reads": H2_READS,
        "threads": "6",
        "memory": "256M",
        "output_format": "CRAM",
    }
    estimate = resources.estimate_resources("align", **options)
    doubled = resources.estimate_resources(
        "align", **{**options, "reads": H2_READS * 2}
    )
    expected = alignment_memory.estimate_mapping_memory(
        str(reference), "bwa", threads="6", memory="256M", reads=H2_READS
    )
    if sys.platform == "win32":
        memory, disk, commit = estimate.resources
        assert commit.resource == "commit"
        assert commit.estimated_bytes == expected.total
        assert commit.status == "OK"
        assert doubled.resources[2].status == "LOW"
    else:
        memory, disk = estimate.resources
    assert memory.estimated_bytes == expected.total
    assert 18 * GIB < expected.total < 19 * GIB
    assert 70e9 < disk.components["temporary"] < 90e9
    assert 16e9 < disk.components["output"] < 20e9
    assert (
        doubled.resources[1].components["temporary"] == disk.components["temporary"] * 2
    )
    assert doubled.resources[1].components["output"] == disk.components["output"] * 2
    assert doubled.resources[0].estimated_bytes > expected.total
    assert disk.components["reference_indexes"] > 0


def test_shared_volume_is_compared_to_combined_temp_output_and_index_need(
    tmp_path, source, monkeypatch, caplog
):
    monkeypatch.setattr(pipeline, "_disk_space", lambda _: ("C:", 90 * GIB))
    monkeypatch.setattr(
        alignment_memory,
        "windows_commit_limits",
        lambda: alignment_memory.WindowsCommitLimits(64 * GIB, process=6 * GIB),
    )
    estimate = resources.estimate_resources(
        "align",
        input_paths=[str(source)],
        output_dir=str(tmp_path / "output"),
        temp_dir=str(tmp_path / "spill"),
        reads=H2_READS,
        output_format="CRAM",
    )
    if sys.platform == "win32":
        memory, disk, commit, process, unknown = estimate.resources
        assert commit.resource == "commit" and commit.status == "OK"
        assert process.resource == "process commit" and process.status == "LOW"
    else:
        memory, disk, unknown = estimate.resources
    assert unknown.status == "UNKNOWN" and not unknown.paths
    assert disk.components["temporary"] < 90 * GIB
    assert disk.components["output"] < 90 * GIB
    assert disk.status == "LOW"
    with caplog.at_level(logging.INFO):
        resources.report_resources(estimate)
    assert "Preflight disk   LOW" in caplog.text
    assert str(tmp_path / "spill") in caplog.text
    assert memory.resource == "memory"


def test_separate_volumes_are_budgeted_independently(tmp_path, source, monkeypatch):
    out = str(tmp_path / "output")
    spill = str(tmp_path / "spill")
    monkeypatch.setattr(
        pipeline,
        "_disk_space",
        lambda path: ("C:", 20 * GIB) if path == out else ("E:", 80 * GIB),
    )
    estimate = resources.estimate_resources(
        "align",
        input_paths=[str(source)],
        output_dir=out,
        temp_dir=spill,
        reads=H2_READS,
        output_format="CRAM",
    )
    disks = [row for row in estimate.resources if row.resource == "disk" and row.paths]
    assert len(disks) == 2 and all(row.status == "OK" for row in disks)
    assert {tuple(row.components) for row in disks} == {
        ("output", "indexes"),
        ("temporary",),
    }


def test_gui_api_is_json_serializable_and_does_not_create_output_directories(
    source, tmp_path, monkeypatch
):
    asked = []
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: asked.append(path) or SimpleNamespace(free=100 * GIB),
    )
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 2 * GIB)
    output = tmp_path / "missing" / "nested"
    estimate = resources.estimate_resources(
        "to-bam",
        input_paths=[str(source)],
        output_dir=str(output),
        threads="2",
    )
    encoded = json.loads(json.dumps(estimate.to_dict()))
    assert encoded["resources"][1]["components"]["output"] == 10_000
    assert encoded["resources"][0]["status"] == "OK"
    assert asked == [tmp_path.resolve(), tmp_path.resolve()]
    assert not output.exists()


def test_unavailable_measurements_are_unknown_not_false_ok(tmp_path, monkeypatch):
    def unreadable(_path):
        raise OSError("unavailable")

    monkeypatch.setattr(shutil, "disk_usage", unreadable)
    estimate = resources.estimate_resources(
        "sort", input_paths=[str(tmp_path / "missing.cram")], output_dir=str(tmp_path)
    )
    assert estimate.resources[1].status == "UNKNOWN"
    assert estimate.resources[1].estimated_bytes is None
    assert estimate.resources[1].available_bytes is None


def test_unresolved_reference_has_a_structured_unknown_disk_row(tmp_path, source):
    estimate = resources.estimate_resources(
        "align", input_paths=[str(source)], output_dir=str(tmp_path), reads=100
    )
    unknown = [
        row for row in estimate.resources if row.resource == "disk" and not row.paths
    ]
    assert len(unknown) == 1
    assert unknown[0].status == "UNKNOWN"
    assert unknown[0].estimated_bytes is None
    assert unknown[0].available_bytes is None


@pytest.mark.parametrize("operation", ["align", "realign"])
def test_gatk_duplicate_marking_budgets_two_retained_bams(
    tmp_path, source, monkeypatch, operation
):
    reads = 1_000_000
    monkeypatch.setattr(pipeline, "_disk_space", lambda _: ("same", 180_000_000))
    estimate = resources.estimate_resources(
        operation,
        input_paths=[str(source)],
        output_dir=str(tmp_path),
        reads=reads,
        output_format="CRAM",
        samblaster=False,
        duplicate_marking="gatk-flow",
    )
    disk = estimate.resources[1]
    assert disk.components["temporary"] >= reads * resources.BAM_BYTES_PER_READ * 2
    assert disk.status == "LOW"


@pytest.mark.parametrize(
    "options", [{"threads": "bad"}, {"memory": "bad"}, {"reads": -1}]
)
def test_gui_estimator_remains_strict(tmp_path, source, options):
    with pytest.raises(ValueError):
        resources.estimate_resources(
            "sort", input_paths=[str(source)], output_dir=str(tmp_path), **options
        )


@needs_tools("samtools")
@pytest.mark.parametrize(
    "error",
    [
        ValueError("invalid estimate"),
        OSError("metadata unavailable"),
        subprocess.CalledProcessError(1, ["metadata"]),
    ],
)
def test_command_proceeds_when_advisory_estimation_fails(
    tmp_path, monkeypatch, caplog, error
):
    source, ref = _tiny_bam(tmp_path)

    def failed(*_a, **_k):
        raise error

    monkeypatch.setattr(bam, "estimate_resources", failed)
    outdir = tmp_path / "out"
    result = api.reads.convert(
        api.ReadsConvertParams(
            to="cram", input=source, ref=ref, outdir=outdir, cram_version="3.1"
        )
    )
    assert result.status == "ok"
    assert (outdir / "tiny.cram").stat().st_size > 0
    assert "resource estimate unavailable:" in caplog.text


def test_realign_includes_extracted_fastqs_only_when_needed(tmp_path, source):
    options = {
        "input_paths": [str(source)],
        "output_dir": str(tmp_path),
        "reads": 100_000,
        "output_format": "CRAM",
    }
    extract = resources.estimate_resources("realign", **options, extract_fastq=True)
    reuse = resources.estimate_resources("realign", **options)
    assert (
        extract.resources[1].estimated_bytes - reuse.resources[1].estimated_bytes
        == extract.resources[1].components["extracted_fastqs"]
    )
    assert extract.resources[0].estimated_bytes == reuse.resources[0].estimated_bytes


def test_disk_fallback_grows_with_input_bytes_for_the_same_reference(tmp_path, source):
    options = {"input_paths": [str(source)], "output_dir": str(tmp_path)}
    small = resources.estimate_resources("sort", **options)
    source.write_bytes(source.read_bytes() * 2)
    large = resources.estimate_resources("sort", **options)
    for component in ("temporary", "output"):
        assert (
            large.resources[1].components[component]
            == small.resources[1].components[component] * 2
        )
    assert large.resources[0].estimated_bytes == small.resources[0].estimated_bytes


_HS38_AUTOSOMES = (
    248956422, 242193529, 198295559, 190214555, 181538259, 170805979, 159345973,
    145138636, 138394717, 133797422, 135086622, 133275309, 114364328, 107043718,
    101991189, 90338345, 83257441, 80373285, 58617616, 64444167, 46709983, 50818468,
)  # fmt: skip


@pytest.mark.parametrize(
    ("available_gib", "status", "fits"),
    [(8, "OK", 8), (3, "OK", 6), (0.5, "LOW", 1)],
)
def test_bcftools_ram_follows_contig_size_and_fits_the_ram_available(
    tmp_path, source, available_gib, status, fits
):
    reference = tmp_path / "hs38.fa"
    contigs = {f"chr{i}": size for i, size in enumerate(_HS38_AUTOSOMES, 1)}
    Path(f"{reference}.fai").write_text(
        "".join(f"{name}\t{size}\t0\t60\t61\n" for name, size in contigs.items()),
        encoding="utf-8",
    )
    estimate = resources.estimate_resources(
        "snp",
        input_paths=[str(source)],
        output_dir=str(tmp_path),
        reference=str(reference),
        threads="8",
        parallel=True,
        available_ram=int(available_gib * GIB),
    )
    memory = estimate.resources[0]
    assert memory.status == status
    # Measured for #2976: each worker's sequence plus up to 138 MiB.
    measured = sum(_HS38_AUTOSOMES[:fits]) + fits * 138 * 1024**2
    assert memory.components["callers"] >= measured
    # One stream crosses from chr1 into chr2 with both sequences loaded.
    assert memory.components["callers"] >= sum(_HS38_AUTOSOMES[:2]) + 51 * 1024**2
    if fits > 1:
        allowance = sum(_HS38_AUTOSOMES[:fits]) + fits * GIB // 4
        assert memory.components["callers"] == allowance


def test_variant_worker_memory_and_regional_gatk_conversion(tmp_path, source):
    reference = tmp_path / "ref.fa"
    reference.write_text(">chr1\nA\n", encoding="utf-8")
    Path(str(reference) + ".fai").write_text("chr1\t10\t0\t1\t2\nchr2\t10\t0\t1\t2\n", encoding="utf-8")  # fmt: skip
    options = {
        "input_paths": [str(source)],
        "output_dir": str(tmp_path),
        "reference": str(reference),
        "threads": "6",
    }
    serial = resources.estimate_resources("snp", **options)
    full = resources.estimate_resources(
        "snp", **options, parallel=True, available_ram=GIB
    )
    region = resources.estimate_resources("indel", **options, region="chr1:1-10")
    assert full.resources[0].components["callers"] == GIB // 2 + 20
    assert serial.resources[0].components["callers"] == GIB // 4 + 20
    assert region.resources[0].components["callers"] == GIB // 4 + 20
    gatk = resources.estimate_resources("gatk", **options, region="chr1:1-10")
    assert gatk.resources[1].components["regional_bam"] > 0
    assert any("whole input" in note for note in gatk.notes)


@pytest.fixture
def hg002_slice_metadata(tmp_path):
    source = tmp_path / "hg002.bam"
    # #722's measured BAM size; the read-only estimator needs only file metadata.
    sparse_truncate(source, 670_545_706)
    _, reference = _whole_genome(tmp_path)
    with Path(f"{reference}.fai").open("a", encoding="utf-8") as stream:
        for number in range(430):
            stream.write(f"alt{number}\t1000\t0\t60\t61\n")
    return source, reference


def test_722_extracted_fastq_budget_covers_full_quality_hg002_slice(
    tmp_path, hg002_slice_metadata
):
    source, reference = hg002_slice_metadata
    estimate = resources.estimate_resources(
        "realign",
        input_paths=[str(source)],
        output_dir=str(tmp_path),
        reference=str(reference),
        reads=10_971_483,
        extract_fastq=True,
    )
    disk = next(row for row in estimate.resources if row.resource == "disk")
    # Actual completed R1/R2 outputs retained by the #722 SIGINT run.
    assert disk.components["extracted_fastqs"] >= 460_014_704 + 477_371_236


@pytest.mark.parametrize("operation", ["snp", "indel"])
def test_722_bcftools_preflight_does_not_falsely_report_small_slice_disk_low(
    tmp_path, monkeypatch, hg002_slice_metadata, operation
):
    source, reference = hg002_slice_metadata
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: SimpleNamespace(free=64 * 1024**2)
    )
    estimate = resources.estimate_resources(
        operation,
        input_paths=[str(source)],
        output_dir=str(tmp_path / "out"),
        reference=str(reference),
        threads="4",
        parallel=operation == "indel",
        available_ram=14 * GIB,
    )
    disk = next(row for row in estimate.resources if row.resource == "disk")
    # Serial SNPs and non-replaying indels fit; parallel SNPs also reserve replay.
    assert disk.status == "OK"


@pytest.mark.parametrize("operation", ["snp", "indel"])
@pytest.mark.parametrize(
    "options",
    [
        {"parallel": False, "threads": "4"},
        {"parallel": True, "threads": "1"},
        {"parallel": True, "threads": "4", "region": "chr1:1-10"},
        {"parallel": True, "threads": "4", "bcftools_contigs": {}},
    ],
)
def test_729_serial_calling_does_not_charge_nonexistent_parts(
    tmp_path, monkeypatch, hg002_slice_metadata, operation, options
):
    source, reference = hg002_slice_metadata
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: SimpleNamespace(free=16 * 1024**2)
    )
    estimate = resources.estimate_resources(
        operation,
        input_paths=[str(source)],
        output_dir=str(tmp_path / "out"),
        reference=str(reference),
        temp_dir=str(tmp_path / "unused"),
        **options,
    )
    disk = next(row for row in estimate.resources if row.resource == "disk")
    assert disk.status == "OK"
    assert "temporary" not in disk.components
    assert str(tmp_path / "unused") not in disk.paths


def test_729_unresolved_parallel_plan_does_not_claim_serial_disk_usage(
    tmp_path, source
):
    estimate = resources.estimate_resources(
        "snp",
        input_paths=[str(source)],
        output_dir=str(tmp_path),
        threads="4",
        parallel=True,
    )
    disk = next(row for row in estimate.resources if row.resource == "disk")
    assert disk.status == "UNKNOWN"


@pytest.fixture(scope="module")
def _cached_batched_header_sample(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    def build(root: Path) -> None:
        rng = random.Random(729)
        names = [f"chrSmall{i:04d}_" + "x" * 48 for i in range(600)]
        sequences = {"chrBig": "ACGT" * 25_000}
        sequences.update(
            {
                name: "".join(rng.choice("ACGT") for _ in range(1000)) if i < 2 else "A"
                for i, name in enumerate(names)
            }
        )
        reference = root / "header.fa"
        if _pysam is not None:
            fasta_parts: list[bytes] = []
            fai_parts: list[str] = []
            offset = 0
            for name, seq in sequences.items():
                hdr = f">{name}\n".encode()
                fasta_parts.append(hdr)
                offset += len(hdr)
                seq_bytes = seq.encode()
                seq_len = len(seq_bytes)
                fai_parts.append(
                    f"{name}\t{seq_len}\t{offset}\t{seq_len}\t{seq_len + 1}\n"
                )
                fasta_parts.append(seq_bytes + b"\n")
                offset += seq_len + 1
            reference.write_bytes(b"".join(fasta_parts))
            Path(f"{reference}.fai").write_bytes("".join(fai_parts).encode("ascii"))
            header = {
                "HD": {"VN": "1.6", "SO": "coordinate"},
                "SQ": [{"SN": name, "LN": len(seq)} for name, seq in sequences.items()],
                "RG": [{"ID": "r", "SM": "sample"}],
            }
            bam_path = root / "header.bam"
            small_set = set(names[:2])
            cigar_300 = [(0, 300)]
            next_base = {"A": "C", "C": "G", "G": "T", "T": "A"}
            with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
                for i, (name, seq) in enumerate(sequences.items()):
                    if name in small_set:
                        alt_base = next_base[seq[499]]
                        for start in range(1, 701):
                            window = seq[start - 1 : start + 299]
                            if 201 <= start <= 500 and rng.random() < 0.5:
                                idx = 500 - start
                                window = window[:idx] + alt_base + window[idx + 1 :]
                            seg = _pysam.AlignedSegment(out.header)
                            seg.query_name = f"r{i}_{start}"
                            seg.flag = 0
                            seg.reference_id = i
                            seg.reference_start = start - 1
                            seg.mapping_quality = 60
                            seg.cigartuples = cigar_300
                            seg.query_sequence = window
                            seg.query_qualities = array.array(
                                "B", (rng.randint(15, 40) for _ in range(300))
                            )
                            seg.set_tag("RG", "r")
                            out.write(seg)
                    else:
                        bases = seq[:100]
                        seg = _pysam.AlignedSegment(out.header)
                        seg.query_name = f"r{i}"
                        seg.flag = 0
                        seg.reference_id = i
                        seg.reference_start = 0
                        seg.mapping_quality = 60
                        seg.cigartuples = [(0, len(bases))]
                        seg.query_sequence = bases
                        seg.query_qualities = _pysam.qualitystring_to_array(
                            "I" * len(bases)
                        )
                        seg.set_tag("RG", "r")
                        out.write(seg)
            _pysam.index(str(bam_path))
            return
        write_fasta(reference, sequences)
        lines = ["@HD\tVN:1.6\tSO:coordinate"]
        lines += [f"@SQ\tSN:{name}\tLN:{len(seq)}" for name, seq in sequences.items()]
        lines += ["@RG\tID:r\tSM:sample"]
        for i, (name, seq) in enumerate(sequences.items()):
            if name in names[:2]:
                for start in range(1, 701):
                    bases = list(seq[start - 1 : start + 299])
                    if 201 <= start <= 500 and rng.random() < 0.5:
                        bases[500 - start] = "ACGT"[("ACGT".index(seq[499]) + 1) % 4]
                    quality = "".join(chr(33 + rng.randint(15, 40)) for _ in bases)
                    lines.append(
                        f"r{i}_{start}\t0\t{name}\t{start}\t60\t300M\t*\t0\t0\t"
                        f"{''.join(bases)}\t{quality}\tRG:Z:r"
                    )
            else:
                bases = seq[:100]
                lines.append(
                    f"r{i}\t0\t{name}\t1\t60\t{len(bases)}M\t*\t0\t0\t"
                    f"{bases}\t{'I' * len(bases)}\tRG:Z:r"
                )
        sam_to_bam(lines, root / "header.bam")

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "resource-estimates"),
        b"batched-header-sample-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=("header.fa", "header.fa.fai", "header.bam", "header.bam.bai"),
        build=build,
    )


@pytest.fixture
def batched_header_sample(
    tmp_path: Path, _cached_batched_header_sample: Path
) -> tuple[str, str]:
    for name in ("header.fa", "header.fa.fai", "header.bam", "header.bam.bai"):
        shutil.copy2(_cached_batched_header_sample / name, tmp_path / name)
    return str(tmp_path / "header.bam"), str(tmp_path / "header.fa")


@needs_tools("samtools", "bcftools")
@pytest.mark.parametrize("operation", ["snp", "indel"])
def test_729_batched_headers_cover_real_deep_replay_without_overcharging_indels(
    tmp_path, monkeypatch, batched_header_sample, operation
):
    alignment, reference = batched_header_sample
    selected = contig_calling.calling_contigs(alignment, reference, "2", None, True)
    options = {
        "input_paths": [alignment],
        "output_dir": str(tmp_path),
        "reference": reference,
        "threads": "2",
        "parallel": True,
        "bcftools_contigs": selected,
        "alignment_header": get_bam_header(alignment),
    }
    estimate = resources.estimate_resources(operation, **options)
    disk = next(row for row in estimate.resources if row.resource == "disk")
    original = contig_calling.tempfile.TemporaryDirectory
    observed = {}

    @contextmanager
    def measure_work(*args, **kwargs):
        with original(*args, **kwargs) as work:
            yield work
            if Path(work).name.startswith(".wgse_call_"):
                files = [path for path in Path(work).rglob("*") if path.is_file()]
                observed["bytes"] = sum(path.stat().st_size for path in files)
                observed["raw_parts"] = any(path.suffix == ".vcf" for path in files)

    # OS boundary: inspect real files immediately before temporary cleanup.
    monkeypatch.setattr(contig_calling.tempfile, "TemporaryDirectory", measure_work)
    output = str(tmp_path / f"{operation}.vcf.gz")
    contig_calling.call_small_variants(
        alignment,
        reference,
        output,
        threads="2",
        region=None,
        profile=[],
        call_args=["--ploidy", "2", "-P", "0"],
        contigs=selected,
        indels=operation == "indel",
    )
    assert Path(output).is_file()
    assert disk.components["temporary"] >= observed["bytes"]
    assert not observed["raw_parts"]
    if operation == "indel":
        monkeypatch.setattr(
            shutil, "disk_usage", lambda _: SimpleNamespace(free=8 * 1024**2)
        )
        checked = resources.estimate_resources(operation, **options)
        assert (
            next(row for row in checked.resources if row.resource == "disk").status
            == "OK"
        )


@pytest.mark.parametrize("operation", ["snp", "indel"])
def test_722_vcf_budget_with_known_read_count_is_independent_of_bam_cram_storage(
    tmp_path, hg002_slice_metadata, operation
):
    source, reference = hg002_slice_metadata
    cram = tmp_path / "hg002.cram"
    sparse_truncate(cram, 100_000_000)
    budgets = []
    for alignment in (source, cram):
        estimate = resources.estimate_resources(
            operation,
            input_paths=[str(alignment)],
            output_dir=str(tmp_path),
            reference=str(reference),
            reads=11_140_364,
        )
        disk = next(row for row in estimate.resources if row.resource == "disk")
        budgets.append(disk.components["output"])
    assert budgets[0] == budgets[1]


class Reported(Exception):
    pass


@pytest.mark.parametrize(
    ("module", "command", "operation"),
    [
        pytest.param(bam, bam.cmd_sort, "sort", marks=needs_tools("samtools")),
        pytest.param(bam, bam.cmd_convert, "to-cram", marks=needs_tools("samtools")),
        pytest.param(bam, bam.cmd_convert, "to-bam", marks=needs_tools("samtools")),
        pytest.param(bcftools, cmd_small, "snp", marks=needs_tools("samtools")),
        pytest.param(bcftools, cmd_small, "indel", marks=needs_tools("samtools")),
        (gatk, cmd_small, "gatk"),
    ],
)
def test_commands_report_before_work(
    module, command, operation, tmp_path, source, monkeypatch
):
    monkeypatch.setattr(module, "verify_dependencies", lambda *_: None)
    if operation == "gatk":
        monkeypatch.setattr(module, "require_native_tool", lambda _tool: None)
    monkeypatch.setattr(module, "log_dependency_info", lambda *_: None, raising=False)
    ref = None
    if module in (bam, bcftools, gatk):
        source, ref = _tiny_bam(tmp_path)
    if module is not bam:
        from wgsextract_cli.core.reference_resolver import ReferenceLibrary

        setup = CallerSetup(
            "1",
            str(tmp_path),
            str(ref),
            ReferenceLibrary(str(ref), input_path=str(source)),
            None,
        )
        monkeypatch.setattr(module, "setup_caller", lambda _params: setup)

    def reported(build):
        estimate = build()
        assert estimate.operation == operation
        raise Reported

    monkeypatch.setattr(module, "preflight_resources", reported)
    outdir = tmp_path / "out"
    outdir.mkdir()
    args = argparse.Namespace(
        to="cram"
        if operation == "to-cram"
        else "bam"
        if operation == "to-bam"
        else None,
        input=str(source),
        region=None,
        gpu=False,
        outdir=str(outdir),
        caller="gatk" if operation == "gatk" else "bcftools",
        variants=operation if operation in {"snp", "indel"} else None,
    )
    with pytest.raises(Reported):
        command(args)


@pytest.mark.parametrize("operation", ["align", "realign"])
@pytest.mark.parametrize("platform", ["illumina", "ultima"])
def test_alignment_reports_before_index_building_or_fastq_extraction(
    operation, platform, tmp_path, source, monkeypatch
):
    monkeypatch.setattr(host_platform, "machine", lambda: "x86_64")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nA\n", encoding="utf-8")

    for module in (align, common, preparation):
        monkeypatch.setattr(
            module, "get_tool_path", lambda name: "gatk" if name == "gatk" else None
        )

    def reported(build):
        estimate = build()
        assert estimate.operation == operation
        if operation == "realign" and platform != "ultima":
            assert "extracted_fastqs" not in estimate.resources[1].components
            assert "collation_spill" not in estimate.resources[1].components
            assert estimate.resources[1].components["temporary"] > 0
            assert estimate.resources[0].components["collation"] > 0
        if platform == "ultima":
            assert estimate.resources[1].components["temporary"] == 20_000
        raise Reported

    if operation == "align":
        monkeypatch.setattr(
            preparation,
            "_prepare_alignment",
            lambda *_a, **_k: align._AlignSetup(
                "1", "256M", str(tmp_path), str(ref), "sample", "r1.fq"
            ),
        )
        monkeypatch.setattr(
            preparation,
            "fastq_input_statistics",
            lambda *_: SimpleNamespace(reads=100, read_length=150),
        )
        monkeypatch.setattr(preparation, "preflight_resources", reported)
        monkeypatch.setattr(
            preparation, "ensure_bwa_index", lambda *_: pytest.fail("indexing started")
        )
        with pytest.raises(Reported):
            align._bwa_setup(
                align.AlignJob(
                    r1="r1.fq", aligner="bwa", platform=platform, format="CRAM"
                ),
                "align",
            )
    else:
        monkeypatch.setattr(align, "streaming_mapping_fits", lambda *_a, **_kw: True)
        monkeypatch.setattr(realign, "resolve_reference", lambda *_: str(ref))
        monkeypatch.setattr(
            realign_preparation, "resolve_reference", lambda *_: str(ref)
        )
        monkeypatch.setattr(realign_mapping, "indexed_read_count", lambda *_: 100)
        monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_: 100)
        monkeypatch.setattr(realign, "_input_cram_reference", lambda *_: [])
        monkeypatch.setattr(realign_long_reads, "_input_cram_reference", lambda *_: [])
        monkeypatch.setattr(realign_steps, "_input_cram_reference", lambda *_: [])
        monkeypatch.setattr(realign_resources, "preflight_resources", reported)
        monkeypatch.setattr(
            realign_steps,
            "alignments_to_fastq",
            lambda *_a, **_k: pytest.fail("extraction started"),
        )
        with pytest.raises(Reported):
            fast_run_wgsextract(
                "reads",
                "realign",
                "--input",
                str(source),
                "--ref",
                str(ref),
                "--aligner",
                "bwa",
                "--platform",
                platform,
                "--format",
                "CRAM",
                "--threads",
                "1",
                "--no-preflight",
            )


def test_long_read_disk_reads_compression_from_the_file_and_counts_fastqs(tmp_path):
    """#484 review: a gzipped FASTQ named reads.fq was sized as plain text, and
    a long-read realign's extracted FASTQs made the disk estimate unknown."""
    rng = random.Random(484)
    fastq = "".join(
        f"@r{i}\n{''.join(rng.choices('ACGT', k=5000))}\n+\n{'5' * 5000}\n"
        for i in range(50)
    )
    disks = []
    compressed = gzip.compress(fastq.encode())
    for name in ("reads.fq.gz", "reads.fq"):
        path = tmp_path / name
        path.write_bytes(compressed)
        estimate = resources.estimate_resources(
            "align", input_paths=[str(path)], output_dir=str(tmp_path),
            aligner="minimap2", preset="map-ont", output_format="CRAM",
        )  # fmt: skip
        [disk] = [disk for disk in estimate.resources[1:] if disk.paths]
        disks.append(disk.estimated_bytes)
    assert disks[0] is not None and disks[0] == disks[1]

    cram = tmp_path / "ont.cram"
    cram.write_bytes(b"\0" * 10**6)
    estimate = resources.estimate_resources(
        "realign", input_paths=[str(cram)], output_dir=str(tmp_path),
        aligner="minimap2", preset="map-ont", extract_fastq=True,
    )  # fmt: skip
    [disk] = [disk for disk in estimate.resources[1:] if disk.paths]
    assert disk.estimated_bytes is not None
    assert 10**6 < disk.components["extracted_fastqs"] < 3 * 10**6


def test_long_read_disk_covers_the_measured_spills_and_cram_output():
    """#474: the long-read CRAM -> CRAM realign disk budget must not fall below
    what samtools sort and the CRAM writer were measured to use."""
    mib = 1024**2
    # measured: out/474-475/spill-hs38/result.txt, HG002 ONT chr20 slice onto
    # hs38, samtools sort -@1 -m 8M: 70,339,983 B of CRAM in, a 310,407,552 B
    # spill peak and 133,758,318 B of CRAM out.
    small = resources.long_read_disk("chr20.cram", 70_339_983, "CRAM", 8 * mib)
    assert small.spill >= 310_407_552
    # measured: out/474-475/supplementary_inflation.txt, minimap2 -Y adds 1.91x
    # the bases as supplementary records in that slice but at most 1.70x in the
    # genome regions sampled; the CRAM output grows with them.
    assert small.output >= 133_758_318 * 1.70 / 1.91

    # measured: out/474-475/attempt2_spill_progress.txt, #431 attempt 2
    # (--threads 4 --memory 192M, so a 4 x 192 MiB sort buffer): 42,570,898,460
    # B of spills mid-merge once 10,728,434,251 B of the CRAM had been read.
    genome = resources.long_read_disk(
        "PAO83395.pass.cram", 10_728_434_251, "CRAM", 4 * 192 * mib
    )
    assert genome.spill > 42_570_898_460


def test_long_read_disk_bounds_measured_whole_genome_ont_cram_2870():
    # #431/#690 whole-genome realign: 103.7 GB input -> 185.5 GB CRAM (1.79x).
    # Reconfirmed in #2838's closing evidence:
    # https://github.com/WGSExtract/wgsextract-cli/issues/2838#issuecomment-7873446360
    # 1.25x leaves 25% headroom above measured output, covers today's 1.006x,
    # and rejects the withdrawn 2.55 coefficient (about 1.43x measured).
    whole = resources.long_read_disk(
        "PAO83395.pass.cram", 103_700_000_000, "CRAM", 7 * 512 * 1024**2
    )
    measured = 185_500_000_000
    assert measured <= whole.output <= measured * 5 // 4


@pytest.mark.parametrize(
    ("input_name", "input_bytes"),
    [("slice.bam", 2_080_508_963), ("slice.cram", 1_150_647_117)],
)
@pytest.mark.parametrize(
    ("output_format", "measured_output"),
    [("BAM", 2_982_388_216), ("CRAM", 1_957_229_962)],
)
def test_long_read_disk_bounds_measured_ont_slice_outputs_2870(
    input_name, input_bytes, output_format, measured_output
):
    # #2838: 92 HG002 ONT windows (1.10966% of whole CRAM) against full hs38.
    # Source: out/2838/representative/measurements.json and report.md, archived
    # under wt-2838-final; published table:
    # https://github.com/WGSExtract/wgsextract-cli/issues/2838#issuecomment-7873446360
    # Near-representative only: density 1.631846922 missed the 1.47-1.63 band.
    # Keep both input normalizations; BAM-normalized groups are 1.18017x,
    # CRAM-normalized groups 1.14876x; final BAM is 1.09000x/1.06099x.
    # Actual-CRAM-normalized CRAM is 1.05821x; also check BAM normalization.
    disk = resources.long_read_disk(
        input_name, input_bytes, output_format, 16 * 1024**2
    )
    measured_groups = 3_188_087_060
    assert measured_groups <= disk.chunk_groups <= measured_groups * _GROUPS_MARGIN
    assert measured_output <= disk.output <= measured_output * _OUTPUT_MARGIN


# Upper margins over the measured ONT slices' groups and final alignment: the
# larger estimate/measured ratio of #2838's HG002 slice (groups 1.18x, BAM
# 1.09x, CRAM 1.06x) and #2870's HG003 slice (groups 1.45x, BAM 1.34x), plus
# about 4% slack. Both reject the withdrawn two-window output calibration.
_GROUPS_MARGIN = 1.5
_OUTPUT_MARGIN = 1.4


def test_long_read_disk_bounds_measured_hg003_ont_slice_outputs_2870():
    # #2870 source: out/2870/verify-hg003/{plan.json,peaks.json,comparison.json}:
    # ten HG003 ONT windows streamed into a 167,941,209 B BAM, realigned to
    # hs38 as BAM at 59c3ae91c.
    disk = resources.long_read_disk("slice.bam", 167_941_209, "BAM", 16 * 1024**2)
    assert 208_745_149 <= disk.chunk_groups <= 208_745_149 * _GROUPS_MARGIN
    assert 195_452_225 <= disk.output <= 195_452_225 * _OUTPUT_MARGIN


@pytest.mark.parametrize(
    ("input_name", "input_bytes", "current_spill_ceiling"),
    [
        ("slice.bam", 2_080_508_963, 3_906_193_380),
        ("slice.cram", 1_150_647_117, 3_811_812_635),
    ],
)
@pytest.mark.parametrize(
    "measured_spill", [1_211_239_087, 547_480_474], ids=["mapping", "assembly"]
)
def test_long_read_disk_caps_measured_ont_slice_spill_overreservation_2870(
    input_name, input_bytes, current_spill_ceiling, measured_spill
):
    # #2838 source: wt-2838-final/out/2838/report.md and
    # out/2838/representative/{map-disk.json,assemble-disk.json,comparison.json}.
    # https://github.com/WGSExtract/wgsextract-cli/issues/2838#issuecomment-7873446360
    # Mapping measured/estimate: BAM 0.31008x, CRAM 0.31776x
    # (estimate/measured 3.22496x/3.14704x); assembly 0.14016x/0.14363x
    # (7.13485x/6.96246x). Cap today's full-slice envelope at its measured-run
    # estimate, not a new safety factor: later recalibration can tighten it.
    # The 50 ms samples are lower bounds; stage peaks need not coincide.
    # These comparisons do not qualify per-chunk/group budgets or sum stages.
    disk = resources.long_read_disk(input_name, input_bytes, "BAM", 16 * 1024**2)
    assert measured_spill <= disk.spill <= current_spill_ceiling


@pytest.mark.parametrize(
    ("input_name", "input_bytes", "current_index_ceiling"),
    [
        ("slice.bam", 2_080_508_963, 32_507_953),
        ("slice.cram", 1_150_647_117, 31_642_796),
    ],
)
def test_long_read_disk_caps_measured_ont_slice_bam_index_overreservation_2870(
    input_name, input_bytes, current_index_ceiling
):
    # #2838 source: wt-2838-final/out/2838/report.md and
    # out/2838/representative/{measurements.json,comparison.json}.
    # https://github.com/WGSExtract/wgsextract-cli/issues/2838#issuecomment-7873446360
    # Final BAM index measured/estimate: BAM 0.06564x, CRAM 0.06744x
    # (estimate/measured 15.23443x/14.82898x). This is the final alignment's
    # index, not the fixed saved minimap2 index. Pin today's ceilings so the
    # over-reservation cannot grow silently; future tuning may reduce them.
    disk = resources.long_read_disk(input_name, input_bytes, "BAM", 16 * 1024**2)
    index = resources.alignment_index_bytes(disk.output)
    assert 2_133_848 <= index <= current_index_ceiling


@pytest.mark.parametrize(
    ("input_name", "input_bytes"),
    [("slice.bam", 2_080_508_963), ("slice.cram", 1_150_647_117)],
)
def test_long_read_index_bounds_measured_ont_slice_bam_index_2870(
    input_name, input_bytes
):
    # #2838 source: wt-2838-final/out/2838/representative/measurements.json.
    # The final BAM's BAI was 2,133,848 B for 2,982,388,216 B of BAM (1/1398)
    # on hs38. The GRCh38 floor reserves about 3.1x that.
    disk = resources.long_read_disk(input_name, input_bytes, "BAM", 16 * 1024**2)
    index = resources.long_read_index_bytes(disk.output, _GRCH38_PRIMARY_LENGTHS)
    measured = 2_133_848
    assert measured <= index <= measured * _INDEX_MARGIN


def test_long_read_index_bounds_measured_hg003_ont_slice_bam_index_2870():
    # #2870 source: out/2870/verify-hg003/{peaks.json,comparison.json}. The
    # final BAI was 1,513,680 B for 195,452,225 B of BAM, 1/129: output/500
    # (524,817 B) under-reserved it. The 50 ms samples saw 1,858,952 B while
    # it was written. The GRCh38 floor reserves 4.41x the final BAI (4.45x
    # with all 195 hs38 contigs).
    disk = resources.long_read_disk("slice.bam", 167_941_209, "BAM", 16 * 1024**2)
    index = resources.long_read_index_bytes(disk.output, _GRCH38_PRIMARY_LENGTHS)
    assert math.ceil(disk.output / 500) < 1_513_680
    assert 1_858_952 <= index <= 1_513_680 * _INDEX_MARGIN


# Upper margin over measured long-read BAIs: the larger estimate/measured ratio
# of #2838's HG002 slice (3.16x) and #2870's HG003 slice (4.45x with hs38's
# 195 contigs), plus about 1% slack; it rejects the shared 1/100 (15x HG002).
_INDEX_MARGIN = 4.5


# GRCh38 chr1-22, X and Y.
_GRCH38_PRIMARY_LENGTHS = (
    248_956_422, 242_193_529, 198_295_559, 190_214_555, 181_538_259,
    170_805_979, 159_345_973, 145_138_636, 138_394_717, 133_797_422,
    135_086_622, 133_275_309, 114_364_328, 107_043_718, 101_991_189,
    90_338_345, 83_257_441, 80_373_285, 58_617_616, 64_444_167,
    46_709_983, 50_818_468, 156_040_895, 57_227_415,
)  # fmt: skip


def _reference_with_fai(tmp_path: Path, lengths: dict[str, int]) -> Path:
    """A FASTA path whose .fai declares ``lengths``; estimates only read the
    .fai, so the FASTA itself stays empty."""
    ref = tmp_path / "ref.fa"
    ref.write_bytes(b"")
    Path(f"{ref}.fai").write_text(
        "".join(f"{name}\t{length}\t0\t60\t61\n" for name, length in lengths.items()),
        encoding="utf-8",
    )
    return ref


def _estimated_index(tmp_path, reads, reference, preset, output_format):
    estimate = resources.estimate_resources(
        "realign", input_paths=[str(reads)], output_dir=str(tmp_path),
        reference=str(reference), aligner="minimap2", preset=preset,
        output_format=output_format,
    )  # fmt: skip
    [disk] = [disk for disk in estimate.resources[1:] if disk.paths]
    return disk.components["indexes"], disk.components["output"]


def test_long_read_estimates_use_the_long_read_index_allowance_2870(tmp_path):
    reads = tmp_path / "ont.cram"
    with reads.open("wb") as handle:
        handle.truncate(10**9)
    lengths = {"chr1": 248_956_422}
    ref = _reference_with_fai(tmp_path, lengths)
    index, output = _estimated_index(tmp_path, reads, ref, "map-ont", "BAM")
    assert index == resources.long_read_index_bytes(output, lengths.values())
    assert index < resources.alignment_index_bytes(output)
    index, output = _estimated_index(tmp_path, reads, ref, "sr", "BAM")
    assert index == resources.alignment_index_bytes(output)


@needs_tools("samtools")
def test_long_read_index_covers_a_sparse_bam_on_a_full_length_reference_2870(
    tmp_path,
):
    """#2870 review: a BAI's linear index spans each contig through its last
    read, however few reads the BAM holds. Output/500 with its 64 KiB floor
    reserved less than samtools wrote for one read near chr1's end."""
    lengths = {"chr1": 248_956_422}
    ref = _reference_with_fai(tmp_path, lengths)
    read = "ACGT" * 5
    bam_path = tmp_path / "sparse.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            f"r1\t0\tchr1\t240000001\t60\t20M\t*\t0\t0\t{read}\t{'I' * 20}",
        ],
        bam_path,
    )
    bai = Path(f"{bam_path}.bai").stat().st_size
    index, output = _estimated_index(tmp_path, bam_path, ref, "map-ont", "BAM")
    assert math.ceil(output / 500) < 64 * 1024 < bai <= index


def test_long_read_cram_output_keeps_the_shared_index_allowance_2870(tmp_path):
    """#2870 review: the 1/500 calibration measured a BAI; a CRAM's CRAI keeps
    the shared 1/100 allowance."""
    reads = tmp_path / "ont.cram"
    with reads.open("wb") as handle:
        handle.truncate(10**9)
    ref = _reference_with_fai(tmp_path, {"chr1": 248_956_422})
    index, output = _estimated_index(tmp_path, reads, ref, "map-ont", "CRAM")
    assert index == resources.alignment_index_bytes(output) > 64 * 1024


def test_native_deepvariant_gvcf_budgets_the_whole_call_set_863(
    source, tmp_path, monkeypatch
):
    """Issue #863: wgse-deepvariant's postprocess_variants keeps every
    contig's calls until it writes the gVCF (its patch 0005), so a genome's
    gVCF needs the whole call set in memory, not only its largest contig's;
    chr20's measured 0.74 GiB must still fit a small host."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)
    _regions, ref = _whole_genome(tmp_path)

    def stage(region=None, gvcf=False):
        estimate = resources.estimate_resources(
            "deepvariant", input_paths=[str(source)], output_dir=str(tmp_path),
            reference=str(ref), threads="4", inference_batch_size=256,
            deepvariant_native=True, region=region, reference_evidence=gvcf,
        )  # fmt: skip
        return estimate.resources[0].components["largest_sequential_stage"]

    assert stage() < 8 * GIB
    # 0.81 -> 0.94 GiB from chr20 to chr20+chr22: ~20 GiB for hs38DH.
    assert stage(gvcf=True) > 15 * GIB
    assert 0.74 * GIB < stage("chr20", gvcf=True) < 8 * GIB


@pytest.mark.parametrize("version", [None, "0.4.1", "0.3.0", "unknown", "0.4.2-dev"])
def test_native_deepvariant_gvcf_unknown_or_old_version_keeps_surcharge_3021(
    source, tmp_path, version
):
    _regions, ref = _whole_genome(tmp_path)
    estimate = resources.estimate_resources(
        "deepvariant", input_paths=[str(source)], output_dir=str(tmp_path),
        reference=str(ref), threads="4", inference_batch_size=256,
        deepvariant_native=True, deepvariant_native_version=version,
        reference_evidence=True,
    )  # fmt: skip
    assert estimate.resources[0].components["largest_sequential_stage"] > 15 * GIB


@pytest.mark.parametrize("version", ["0.4.2", "0.4.3", "0.5.0", "1.0.0"])
def test_native_deepvariant_streamed_gvcf_has_measurement_margin_3021(
    source, tmp_path, version
):
    _regions, ref = _whole_genome(tmp_path)

    def estimate(gvcf=True, region=None, installed=version):
        return resources.estimate_resources(
            "deepvariant", input_paths=[str(source)], output_dir=str(tmp_path),
            reference=str(ref), threads="4", inference_batch_size=256,
            deepvariant_native=True, deepvariant_native_version=installed,
            reference_evidence=gvcf, region=region,
        )  # fmt: skip

    stage = estimate().resources[0].components["largest_sequential_stage"]
    # The observed peak was capped, not an uncapped requirement. Leave >50%.
    assert stage > 3990448 * 1024 * 1.5
    assert stage + GIB < 8 * GIB
    assert estimate(False).resources[0].components == (
        estimate(False, installed="0.4.1").resources[0].components
    )
    regional = estimate(region="chr20").resources[0]
    assert regional.components["largest_sequential_stage"] < stage
    # Spooling changes RAM, not the existing disk allowances.
    assert [item.components for item in estimate().resources[1:]] == [
        item.components for item in estimate(installed="0.4.1").resources[1:]
    ]


@pytest.mark.parametrize("version", ["0.4.2", "0.5.0"])
def test_native_ont_gvcf_keeps_unmeasured_surcharge_3021(source, tmp_path, version):
    _regions, ref = _whole_genome(tmp_path)

    def stage(installed):
        estimate = resources.estimate_resources(
            "deepvariant", input_paths=[str(source)], output_dir=str(tmp_path),
            reference=str(ref), threads="4", inference_batch_size=256,
            deepvariant_native=True, deepvariant_native_version=installed,
            deepvariant_model="ONT_R104", reference_evidence=True,
        )  # fmt: skip
        return estimate.resources[0].components["largest_sequential_stage"]

    assert stage(version) == stage("0.4.1")
    assert stage(version) > 15 * GIB
