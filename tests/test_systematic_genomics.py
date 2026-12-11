import gzip
import os
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index
from tests.lineage_test_helpers import run_cli_in_process
from tests.server_helpers import _serve
from tests.smoke_utils import verify_vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(scope="module")
def fake_data_dir(tmp_path_factory):
    """Fixture to generate fake genomics data once for the module."""
    tmp_dir = tmp_path_factory.mktemp("systematic_data")
    outdir = str(tmp_dir)

    # Force a specific reference path to ensure it's created in our tmp dir
    # and NOT resolved from a local reference library if one exists.
    ref_path = os.path.join(outdir, "systematic_fake_ref.fa")

    # Generate fake data: BAM, CRAM, and VCF (no test here reads FASTQ).
    # Use hg38 build, low coverage for speed.
    rc, stdout, stderr = run_cli_in_process(
        [
            "qc",
            "fake-data",
            "--outdir",
            outdir,
            "--ref",
            ref_path,
            "--build",
            "hg38",
            "--coverage",
            "0.5",
            "--type",
            "bam,cram,vcf",
            "--seed",
            "123",
        ]
    )
    assert rc == 0, f"Fake data generation failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(ref_path), f"Fake reference was not created at {ref_path}"
    rc, stdout, stderr = run_cli_in_process(
        ["sample", "set", "--input", os.path.join(outdir, "fake.bam"), "--sex", "Male"]
    )
    assert rc == 0, f"Declaring fixture sex failed: {stdout}\n{stderr}"

    # Generate a dummy SNP tab for microarray testing
    # Format: CHROM\tPOS\tID
    snp_tab = os.path.join(outdir, "dummy_snps.tab")
    with open(snp_tab, "w", encoding="utf-8") as f:
        f.write("#CHROM\tPOS\tID\tREF\tALT\n")
        f.write("chr1\t1000\trs123\tA\tG\n")
        f.write("chrM\t100\trs456\tC\tT\n")
        f.write("chrY\t500\trs789\tG\tA\n")

    # BGZIP and Index the SNP tab
    bgzip_index(snp_tab)

    # Identity hg38->hg19 chain so microarray (which requires liftover for hg38
    # input) can run end to end on the fake reference.
    if not os.path.exists(ref_path + ".fai"):
        run_command(["samtools", "faidx", ref_path], check=True)
    run_command(
        [
            "samtools",
            "dict",
            "-a",
            "GRCh38",
            "-o",
            ref_path.removesuffix(".fa") + ".dict",
            ref_path,
        ],
        check=True,
    )
    with (
        open(ref_path + ".fai", encoding="utf-8") as fai,
        gzip.open(
            os.path.join(outdir, "hg38ToHg19.over.chain.gz"), "wt", encoding="utf-8"
        ) as chain,
    ):
        for index, line in enumerate(fai, start=1):
            name, length = line.split("\t")[:2]
            chain.write(
                f"chain 1000 {name} {length} + 0 {length} "
                f"{name} {length} + 0 {length} {index}\n{length}\n\n"
            )

    return outdir


def test_info_detailed(fake_data_dir):
    """Test 'info --detailed' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    rc, stdout, stderr = run_cli_in_process(["info", "--detailed", "--input", bam_path])
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    assert "Reference Genome" in stdout
    # Heuristic check for BAM info
    assert "BAM" in stdout or "BAM" in stderr
    # Should detect hg38 (from the MD5 sig or chromosome names)
    assert "hg38" in stdout.lower() or "grch38" in stdout.lower()


def test_bam_identify(fake_data_dir):
    """Test 'bam identify' on generated BAM and CRAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    rc, stdout, stderr = run_cli_in_process(["bam", "identify", "--input", bam_path])
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    assert "MD5 Signature" in stdout or "MD5 Signature" in stderr

    cram_path = os.path.join(fake_data_dir, "fake.cram")
    # Identify might need --ref for CRAM to get header if not in cache,
    # but fake-data puts it in RG or CO which is usually visible.
    rc, stdout, stderr = run_cli_in_process(["bam", "identify", "--input", cram_path])
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    assert "MD5 Signature" in stdout or "MD5 Signature" in stderr
    assert "@SQ\t" not in stdout


@pytest.mark.parametrize("name", ["fake.bam", "fake.cram"])
def test_bam_identify_header(fake_data_dir, name):
    """--header prints the whole header, a CRAM's without its reference."""
    path = os.path.join(fake_data_dir, name)
    rc, stdout, stderr = run_cli_in_process(
        ["bam", "identify", "--input", path, "--header"]
    )
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    lines = stdout.splitlines()
    assert any(line.startswith("@HD\t") for line in lines)
    assert sum(line.startswith("@SQ\tSN:") for line in lines) >= 24
    # samtools adds no @PG line of its own for this view.
    assert not any("view -H" in line for line in lines)


def test_extract_mito_vcf(fake_data_dir):
    """Test 'call mt' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")

    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "mt",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
        ]
    )
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"

    found_vcf = False
    for f in os.listdir(fake_data_dir):
        # Result filename usually contains MT or chrM and .vcf.gz
        if ("MT" in f or "chrM" in f) and f.endswith(".vcf.gz") and "temp" not in f:
            vcf_file = os.path.join(fake_data_dir, f)
            assert verify_vcf(vcf_file, allow_empty=True)
            found_vcf = True
            break
    assert found_vcf, f"Mito VCF not found. Files: {os.listdir(fake_data_dir)}"


def test_extract_ydna_vcf(fake_data_dir):
    """Test 'call y' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")

    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "y",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
        ]
    )
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    found_vcf = False
    for f in os.listdir(fake_data_dir):
        if ("_Y" in f or "chrY" in f) and f.endswith(".vcf.gz") and "temp" not in f:
            vcf_file = os.path.join(fake_data_dir, f)
            assert verify_vcf(vcf_file, allow_empty=True)
            found_vcf = True
            break
    assert found_vcf, f"Y-DNA VCF not found. Files: {os.listdir(fake_data_dir)}"


def test_vcf_snp_indel(fake_data_dir):
    """Test 'call small' and 'call small --variants indel' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")
    # Cover autosome, chrX, chrY, and chrM under GRCh38 ploidy without scanning
    # all 26 chromosomes of the 12 MB synthetic reference twice.
    regions = "chr1:1-20000,chrX:1-20000,chrY:1-20000,chrM:1-5000"

    # Run VCF SNP
    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
            "--ploidy",
            "GRCh38",
            "--region",
            regions,
            "--threads",
            "1",
        ]
    )
    assert rc == 0, f"VCF SNP failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(os.path.join(fake_data_dir, "snps.vcf.gz"))

    # Run VCF Indel
    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--variants",
            "indel",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
            "--ploidy",
            "GRCh38",
            "--region",
            regions,
            "--threads",
            "1",
        ]
    )
    assert rc == 0, f"VCF Indel failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(os.path.join(fake_data_dir, "indels.vcf.gz"))


def test_microarray_generation(fake_data_dir):
    """Test 'microarray' command on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")
    snp_tab = os.path.join(fake_data_dir, "dummy_snps.tab.gz")

    rc, stdout, stderr = run_cli_in_process(
        [
            "microarray",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--ref-vcf-tab",
            snp_tab,
            "--outdir",
            fake_data_dir,
            "--formats",
            "23andme_v5",
        ]
    )
    # Microarray might fail if it can't find templates, but let's see if the VCF part works
    assert rc == 0 or "Failed to generate 23andMe_V5" in stderr, (
        f"STDOUT: {stdout}\nSTDERR: {stderr}"
    )

    # CombinedKit.txt is always produced if variant calling worked
    assert os.path.exists(os.path.join(fake_data_dir, "fake_CombinedKit.txt")), (
        f"CombinedKit.txt not found. STDOUT: {stdout}\nSTDERR: {stderr}"
    )


@pytest.mark.parametrize("extension", ["bam", "cram", "vcf.gz"])
def test_1992_guided_dna_export_receives_a_real_job_and_kit(
    fake_data_dir: str, tmp_path: Path, extension: str
) -> None:
    source = Path(fake_data_dir)
    formats = "all"
    if extension == "bam":
        formats = "23andme_v5"
        templates = source / "raw_file_templates"
        (templates / "head").mkdir(parents=True)
        (templates / "body").mkdir()
        (templates / "head" / "23andMe_V5.txt").write_text(
            "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
        )
        (templates / "body" / "23andMe_V5_1.txt").write_text(
            "rs123\t1\t1000\n", encoding="utf-8"
        )
        (templates / "body" / "23andMe_V5_2.txt").write_text(
            "rs456\tMT\t100\n", encoding="utf-8"
        )
    with _serve(tmp_path, [source, tmp_path]) as client:
        input_path = source / f"fake.{extension}"
        if extension == "cram":
            status, declared = client.request(
                "POST",
                "/ops/sample/set?wait=30",
                {"input": str(input_path), "sex": "Male"},
            )
            assert status == 200 and declared["status"] == "succeeded", declared
        status, op = client.request("GET", "/ops/microarray")
        assert status == 200 and "formats" in op["params"]["properties"]
        status, queued = client.request(
            "POST",
            "/ops/microarray",
            {
                "input": str(input_path),
                "formats": formats,
                "download": False,
                "ref": str(source / "systematic_fake_ref.fa"),
                "ref_vcf_tab": str(source / "dummy_snps.tab.gz"),
                "outdir": str(tmp_path),
                "threads": 1,
            },
        )
        assert status == 202
        status, job = client.request("GET", f"/jobs/{queued['id']}?wait=60")

    assert status == 200 and job["status"] == "succeeded", job
    kit = next(
        item for item in job["result"]["outputs"] if item["role"] == "combined_kit"
    )
    assert "rs456" in Path(kit["path"]).read_text(encoding="utf-8")
    if extension == "bam":
        vendor = next(
            item for item in job["result"]["outputs"] if item["role"] == "vendor_kit"
        )
        assert "rs123" in Path(vendor["path"]).read_text(encoding="utf-8")


def test_qc_vcf(fake_data_dir):
    """Test 'qc vcf' on generated VCF."""
    vcf_path = os.path.join(fake_data_dir, "fake.vcf.gz")
    rc, stdout, stderr = run_cli_in_process(
        ["qc", "vcf", "--input", vcf_path, "--outdir", fake_data_dir]
    )
    assert rc == 0, f"QC VCF failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(os.path.join(fake_data_dir, "fake.vcf.gz.vcfstats.txt"))
