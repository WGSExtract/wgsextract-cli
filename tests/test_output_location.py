"""Outputs go to a WGSEv6/ folder beside the lab's primary input, so the folder
of original lab files stays untouched (only indexes may be added there)."""

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from wgsextract_cli.api import ExtractRegionParams
from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.api.ancestry import (
    AncestryAdmixtureParams,
    AncestryRelateParams,
)
from wgsextract_cli.api.call import CallPhaseParams
from wgsextract_cli.api.health import HealthPanelBedParams
from wgsextract_cli.api.vcf import VcfExportParams
from wgsextract_cli.api.workflow import WorkflowRunParams
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.output_location import (
    default_output_directory,
    primary_overwrite_warning,
)

_OUTPUT_LOCATION_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "output_location_cases.json").read_text(
        encoding="utf-8"
    )
)


@pytest.fixture(autouse=True)
def _no_output_setting():
    settings.pop("output_directory", None)


@pytest.mark.parametrize("case", _OUTPUT_LOCATION_CASES, ids=lambda case: case["name"])
def test_output_location_matches_the_classic_contract(tmp_path, monkeypatch, case):
    if case["settings"]:
        monkeypatch.setitem(
            settings, "output_directory", str(tmp_path / case["settings"])
        )
    params = ExtractRegionParams(
        input=tmp_path / case["input"],
        outdir=tmp_path / case["per_run"] if case["per_run"] else None,
        target="mt",
        formats="fasta",
    )
    assert with_config_defaults(params).outdir == tmp_path / case["expected"]


def test_alignments_then_reads_then_variants_place_the_folder(tmp_path):
    bam, fastq, vcf, chip = (
        tmp_path / d / f
        for d, f in [
            ("a", "x.cram"),
            ("r", "x_R1.fq.gz"),
            ("v", "x.vcf.gz"),
            ("c", "x.txt"),
        ]
    )
    assert default_output_directory([vcf, fastq, bam]) == tmp_path / "a" / "WGSEv6"
    assert default_output_directory([chip, vcf, (fastq,)]) == tmp_path / "r" / "WGSEv6"
    assert default_output_directory([chip, vcf]) == tmp_path / "v" / "WGSEv6"
    assert default_output_directory([chip]) == tmp_path / "c" / "WGSEv6"
    # A reference FASTA or a URL decides nothing.
    assert default_output_directory([tmp_path / "hg38.fa", "https://x/y.bam"]) is None


def test_writing_a_primary_kind_into_the_lab_folder_warns(tmp_path):
    lab = tmp_path / "lab"
    bam = lab / "HG002.bam"
    assert primary_overwrite_warning(lab / "HG002.vcf.gz", [bam], lab / "WGSEv6")
    # Indexes and outputs in the output folder are fine, as is a lab folder the
    # user chose as the output folder.
    assert primary_overwrite_warning(lab / "HG002.bam.bai", [bam], None) is None
    assert (
        primary_overwrite_warning(lab / "WGSEv6" / "x.vcf", [bam], lab / "WGSEv6")
        is None
    )
    # Writing into WGSEv6/ (or a subfolder of it) is never a lab folder, even
    # when the input itself came from WGSEv6/ and --outdir wasn't explicitly passed.
    gen_gvcf = lab / "WGSEv6" / "HG002.g.vcf.gz"
    assert (
        primary_overwrite_warning(lab / "WGSEv6" / "HG002.cfa.gz", [gen_gvcf], None)
        is None
    )
    assert (
        primary_overwrite_warning(
            lab / "WGSEv6" / "sub" / "HG002.cfa.gz", [gen_gvcf], None
        )
        is None
    )
    assert primary_overwrite_warning(lab / "HG002.vcf.gz", [bam], lab) is None


def test_1087_auxiliary_text_and_sites_vcf_do_not_choose_output_folder(tmp_path):
    gene_list = HealthPanelBedParams(gene_file=tmp_path / "lists" / "genes.txt")
    sketches = AncestryRelateParams(
        inputs=(tmp_path / "sample.somalier",),
        sites=tmp_path / "reference" / "sites.vcf.gz",
    )
    assert with_config_defaults(gene_list).outdir is None
    assert with_config_defaults(sketches).outdir is None


def test_1087_vcf_override_places_outputs_beside_the_file_actually_read(tmp_path):
    old = tmp_path / "old" / "sample.vcf"
    current = tmp_path / "current" / "sample.vcf"
    assert (
        with_config_defaults(VcfExportParams(input=old, vcf_input=current)).outdir
        == current.parent / "WGSEv6"
    )
    reads = tmp_path / "reads" / "sample.bam"
    assert (
        with_config_defaults(CallPhaseParams(input=reads, vcf_input=current)).outdir
        == reads.parent / "WGSEv6"
    )


def test_comprehensive_defaults_to_the_primary_input_or_no_folder_for_a_batch(tmp_path):
    alignment = WorkflowRunParams(input=tmp_path / "lab" / "sample.bam")
    assert with_config_defaults(alignment).outdir == tmp_path / "lab" / "WGSEv6"
    batch = WorkflowRunParams(batch=tmp_path / "batch.csv")
    assert with_config_defaults(batch).outdir is None


def test_1087_zipped_microarray_outputs_do_not_land_in_lab_folder(tmp_path):
    archive = tmp_path / "genome.zip"
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("genome.txt", "# rsid\tchromosome\tposition\tgenotype\n")
    assert (
        with_config_defaults(AncestryAdmixtureParams(input=archive)).outdir
        == tmp_path / "WGSEv6"
    )
    resource = tmp_path / "reference.zip"
    with ZipFile(resource, "w") as zipped:
        zipped.writestr("reference.fa", ">chr1\nACGT\n")
    assert default_output_directory([resource]) is None
    reports = tmp_path / "fastqc.zip"
    with ZipFile(reports, "w") as zipped:
        zipped.writestr("report/summary.txt", "PASS\tSummary\tsample.fastq\n")
        zipped.writestr("report/fastqc_data.txt", "##FastQC\n")
    assert default_output_directory([reports]) is None


def test_bam_index_keeps_lab_folder_free_of_manifests_and_info_json(tmp_path):
    """Even when `reads index` writes .bai beside the source BAM in the lab folder,
    its manifest goes into WGSEv6/manifests/ — never into the lab folder."""
    import shutil

    from tests.htslib_helpers import sam_to_bam
    from wgsextract_cli import api
    from wgsextract_cli.api import InspectParams, ReadsIndexParams

    if not shutil.which("samtools"):
        pytest.skip("samtools not found in PATH")
    lab = tmp_path / "lab"
    lab.mkdir()
    bam = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:500",
            f"r1\t0\tchr1\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}",
        ],
        lab / "sample.bam",
    )
    Path(f"{bam}.bai").unlink(missing_ok=True)
    (lab / "sample.sam").unlink(missing_ok=True)
    api.reads.index(ReadsIndexParams(input=bam))
    assert (lab / "sample.bam.bai").is_file()
    assert sorted(
        p.name for p in lab.iterdir() if not p.match(".wgse_publish-*.guard")
    ) == [
        "WGSEv6",
        "sample.bam",
        "sample.bam.bai",
    ]
    assert (lab / "WGSEv6" / "manifests" / "sample.bam.bai.manifest.json").is_file()

    api.inspect.inspect(InspectParams(input=bam))
    assert sorted(
        p.name for p in lab.iterdir() if not p.match(".wgse_publish-*.guard")
    ) == [
        "WGSEv6",
        "sample.bam",
        "sample.bam.bai",
    ]
    assert (lab / "WGSEv6" / "manifests" / "sample.bam.wgse_info.json").is_file()


@pytest.mark.parametrize("folder", ["", "wgse"])
def test_1581_review_info_reuses_an_older_releases_cache(tmp_path, folder):
    """PR #1581 review: without --outdir, `info` looked only in
    WGSEv6/manifests/ and redid what an earlier release had cached beside the
    input or in its wgse/ folder."""
    import json
    import shutil

    from tests.htslib_helpers import sam_to_bam
    from wgsextract_cli import api
    from wgsextract_cli.api import InspectParams

    if not shutil.which("samtools"):
        pytest.skip("samtools not found in PATH")
    lab = tmp_path / "lab"
    lab.mkdir()
    read = f"r1\t0\tchr1\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}"
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:500", read], lab / "sample.bam")
    api.inspect.inspect(InspectParams(input=bam))
    cache = lab / "WGSEv6" / "manifests" / "sample.bam.wgse_info.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["avg_read_len"] = 77  # only the old cache says so
    cache.unlink()
    (lab / folder).mkdir(exist_ok=True)
    (lab / folder / cache.name).write_text(json.dumps(data), encoding="utf-8")

    assert api.inspect.inspect(InspectParams(input=bam)).metrics["avg_read_len"] == 77


@pytest.mark.parametrize("suffix", [".fastq.bgzf", ".fq.bgzf", ".FASTQ.BGZF"])
def test_bgzf_fastq_primary_rank_and_default_directory(tmp_path, suffix):
    from wgsextract_cli.core.output_location import primary_rank

    source = tmp_path / f"sample{suffix}"
    assert primary_rank(source) == 1
    assert default_output_directory([source]) == tmp_path / "WGSEv6"
    assert (
        default_output_directory([tmp_path / "WGSEv6" / source.name])
        == tmp_path / "WGSEv6"
    )


def test_3157_concurrent_folder_creation_is_not_owned(tmp_path, monkeypatch):
    from wgsextract_cli.core.output_location import make_output_folder

    target = tmp_path / "new"
    original = Path.mkdir

    def competing_mkdir(path, *args, **kwargs):
        if path == target and not path.exists():
            original(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", competing_mkdir)
    assert make_output_folder(target) is None
    assert target.is_dir()


def test_3157_existing_directory_access_denied_is_not_owned(tmp_path):
    import os

    from wgsextract_cli.core.output_location import make_output_folder

    if os.name != "nt":
        pytest.skip("Windows mkdir reports access denied on an existing drive root")
    target = Path(tmp_path.anchor)
    with pytest.raises(PermissionError):
        target.mkdir()
    assert make_output_folder(target) is None
    assert target.is_dir()
