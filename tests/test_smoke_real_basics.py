import glob
import gzip
import os
import shutil
import subprocess

import pytest

from tests.cli_helpers import get_cli_command
from tests.fakes.in_process_cli import install_spawn_hooks, run_cli_in_process
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.microarray_helpers import kit_text
from tests.smoke_utils import (
    assert_file_contains,
    check_tool,
    ensure_fake_data,
    vep_cache_dir,
    verify_bam,
    verify_fastq,
    verify_vcf,
    yleaf_tables_cached,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    cached_eager_parser,
    cached_lazy_parser,
    fast_bgzip,
    fast_bgzip_index_text,
    fast_tabix_tsv,
)
from wgsextract_cli.core.file_lock import build_lock

pytestmark = [
    pytest.mark.usefixtures("reuse_tool_versions"),
]

# --- DEPENDENCY CHECKS ---
SAMTOOLS_MISSING = not check_tool("samtools")
BCFTOOLS_MISSING = not check_tool("bcftools")
BWA_MISSING = not check_tool("bwa")
VEP_MISSING = not check_tool("vep")

# Base directory for the CLI project
CLI_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAKE_DIR = os.path.join(CLI_ROOT, "out/test-fixtures/smoke_basics_cov025")


def run_cli(
    args: list[str],
    env: dict[str, str] | None = None,
    stdin_str: str | None = None,
    timeout: float | None = None,
) -> tuple[int, str, str]:
    """Run CLI in-process (or as a real subprocess when stdin is piped)."""
    merged_env = {**os.environ, **env} if env else None
    if stdin_str is not None:
        proc = subprocess.run(
            [*get_cli_command(), *args],
            input=stdin_str,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=merged_env,
            timeout=30.0 if timeout is None else timeout,
            check=False,
        )
        return proc.returncode, str(proc.stdout or ""), str(proc.stderr or "")
    return run_cli_in_process(args, env=merged_env)


@pytest.fixture(autouse=True)
def _cache_bwa_index(monkeypatch: pytest.MonkeyPatch) -> None:
    install_spawn_hooks(monkeypatch, cache_bwa_index=True)
    install_fast_htslib_queries(monkeypatch)
    from wgsextract_cli.cli import parser as cli_parser

    real_build_parser = cli_parser.build_parser

    def _cached_build_parser(*, lazy: bool = False):
        monkeypatch.setattr(cli_parser, "build_parser", real_build_parser)
        try:
            return cached_lazy_parser() if lazy else cached_eager_parser()
        finally:
            monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)


@pytest.fixture(scope="session")
def _small_align_fastq(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Session-scoped synthetic FASTQ + reference shared across xdist workers."""
    base = tmp_path_factory.getbasetemp()
    shared_parent = (
        base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    ) / "smoke-align-fastq"
    ready_dir = shared_parent / "ready"
    ready_marker = ready_dir / ".ready"
    if ready_marker.is_file():
        return str(ready_dir)
    shared_parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(shared_parent / "build.lock")):
        if ready_marker.is_file():
            return str(ready_dir)
        staging = shared_parent / f"staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            rc, _stdout, stderr = run_cli_in_process(
                [
                    "qc",
                    "fake-data",
                    "--outdir",
                    str(staging),
                    "--build",
                    "hg38",
                    "--type",
                    "fastq",
                    "--coverage",
                    "0.01",
                    "--seed",
                    "123",
                    "--ref",
                    str(staging),
                ]
            )
            assert rc == 0, stderr
            (staging / ".ready").write_text("ok\n", encoding="utf-8")
            if ready_dir.exists():
                shutil.rmtree(ready_dir)
            staging.rename(ready_dir)
        except BaseException:
            if staging.exists():
                shutil.rmtree(staging)
            raise
    return str(ready_dir)


@pytest.fixture(scope="session", autouse=True)
def shared_fake_data():
    """Ensure compact synthetic smoke data exists for all tests in this module."""
    ensure_fake_data(FAKE_DIR, coverage=0.25)


class TestExtractBasicsSmoke:
    """
    Real-world smoke tests for extraction functionality.
    Ported from test_extract_basics.sh
    """

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")
        self.fake_ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_extract_mt_bam(self):
        """1. Extract Mitochondrial BAM"""
        args = [
            "reads",
            "extract",
            "--region",
            "mt",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--ref",
            self.fake_ref,
        ]
        rc, stdout, stderr = run_cli(args)

        assert rc == 0
        assert "Extracting mtDNA reads" in stdout or "Extracting mtDNA reads" in stderr
        assert verify_bam(os.path.join(self.outdir, "fake_mtDNA.bam"))

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_extract_ydna_bam(self):
        """2. Extract Y-DNA BAM"""
        args = [
            "reads",
            "extract",
            "--region",
            "y",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--ref",
            self.fake_ref,
        ]
        rc, stdout, stderr = run_cli(args)

        assert rc == 0
        assert (
            "Extracting Y-chromosome reads" in stdout
            or "Extracting Y-chromosome reads" in stderr
        )
        assert verify_bam(os.path.join(self.outdir, "fake_Y.bam"))

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_extract_unmapped(self):
        """3. Extract Unmapped Reads"""
        args = [
            "reads",
            "extract",
            "--region",
            "unmapped",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
        ]
        rc, stdout, stderr = run_cli(args)

        assert rc == 0
        assert (
            "Extracting unmapped reads" in stdout
            or "Extracting unmapped reads" in stderr
        )
        assert verify_bam(
            os.path.join(self.outdir, "fake_unmapped.bam"), allow_empty=True
        )

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_extract_bam_subset_region(self):
        """4. Extract Subset (Region)"""
        args = [
            "reads",
            "subset",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--region",
            "chr1",
            "--fraction",
            "0.1",
        ]
        rc, stdout, stderr = run_cli(args)

        assert rc == 0
        assert (
            "Subsetting 0.1 of reads" in stdout or "Subsetting 0.1 of reads" in stderr
        )
        assert verify_bam(os.path.join(self.outdir, "fake_subset.bam"))

    @pytest.mark.skipif(
        BCFTOOLS_MISSING or SAMTOOLS_MISSING,
        reason="bcftools or samtools not found in PATH",
    )
    def test_extract_ydna_vcf(self):
        """6. Extract Y-DNA VCF"""
        args = [
            "call",
            "y",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--ref",
            self.fake_ref,
        ]
        rc, stdout, stderr = run_cli(args)

        assert rc == 0
        assert (
            "Calling Y-chromosome variants" in stdout
            or "Calling Y-chromosome variants" in stderr
        )
        assert verify_vcf(os.path.join(self.outdir, "fake_Y.vcf.gz"))


class TestAlignBasicsSmoke:
    """Ported from test_align_basics.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path, _small_align_fastq):
        self.outdir = str(tmp_path)
        self.fastq_dir = os.path.join(self.outdir, "fastq")
        shutil.copytree(_small_align_fastq, self.fastq_dir)

    @pytest.mark.skipif(
        BWA_MISSING or SAMTOOLS_MISSING, reason="bwa or samtools not found in PATH"
    )
    def test_align_to_bam(self):
        r1 = os.path.join(self.fastq_dir, "fake_R1.fastq.gz")
        r2 = os.path.join(self.fastq_dir, "fake_R2.fastq.gz")
        ref = glob.glob(os.path.join(self.fastq_dir, "fake_ref_hg38_*.fa"))[0]

        assert verify_fastq(r1)

        # Align to BAM
        args = [
            "reads",
            "align",
            "--r1",
            r1,
            "--r2",
            r2,
            "--ref",
            ref,
            "--outdir",
            os.path.join(self.outdir, "bam"),
            "--format",
            "BAM",
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert "Aligning" in stdout or "Aligning" in stderr
        assert verify_bam(os.path.join(self.outdir, "bam", "fake_aligned.bam"))

    @pytest.mark.skipif(
        BWA_MISSING or SAMTOOLS_MISSING, reason="bwa or samtools not found in PATH"
    )
    def test_align_to_cram(self):
        r1 = os.path.join(self.fastq_dir, "fake_R1.fastq.gz")
        r2 = os.path.join(self.fastq_dir, "fake_R2.fastq.gz")
        ref = glob.glob(os.path.join(self.fastq_dir, "fake_ref_hg38_*.fa"))[0]

        args = [
            "reads",
            "align",
            "--r1",
            r1,
            "--r2",
            r2,
            "--ref",
            ref,
            "--outdir",
            os.path.join(self.outdir, "cram"),
            "--format",
            "CRAM",
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert verify_bam(os.path.join(self.outdir, "cram", "fake_aligned.cram"))


class TestBamBasicsSmoke:
    """Ported from test_bam_basics.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")
        self.fake_ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    def test_bam_identify(self):
        rc, stdout, stderr = run_cli(["bam", "identify", "--input", self.fake_bam])
        assert rc == 0

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_bam_index(self):
        import shutil

        test_bam = os.path.join(self.outdir, "test.bam")
        shutil.copy(self.fake_bam, test_bam)
        rc, stdout, stderr = run_cli(["reads", "index", "--input", test_bam])
        assert rc == 0
        assert os.path.exists(test_bam + ".bai")
        assert verify_bam(test_bam)

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_bam_to_cram(self):
        args = [
            "bam",
            "to-cram",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--ref",
            self.fake_ref,
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert verify_bam(os.path.join(self.outdir, "fake.cram"))


class TestBamAdvancedSmoke:
    """Ported from test_bam_advanced.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")
        self.fake_ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools missing")
    def test_bam_unalign(self):
        args = [
            "bam",
            "unalign",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--r1",
            "unaligned_R1.fastq.gz",
            "--r2",
            "unaligned_R2.fastq.gz",
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert verify_fastq(os.path.join(self.outdir, "unaligned_R1.fastq.gz"))
        assert verify_fastq(os.path.join(self.outdir, "unaligned_R2.fastq.gz"))

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools missing")
    def test_bam_unindex(self):
        test_bam = os.path.join(self.outdir, "test_unindex.bam")
        shutil.copy(self.fake_bam, test_bam)
        shutil.copy(self.fake_bam + ".bai", test_bam + ".bai")
        assert os.path.exists(test_bam + ".bai")

        rc, stdout, stderr = run_cli(["reads", "unindex", "--input", test_bam])
        assert rc == 0
        assert not os.path.exists(test_bam + ".bai")

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools missing")
    def test_bam_unsort(self):
        args = ["reads", "unsort", "--input", self.fake_bam, "--outdir", self.outdir]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        unsorted_bam = os.path.join(self.outdir, "fake_unsorted.bam")
        assert os.path.exists(unsorted_bam)
        import subprocess

        res = subprocess.run(
            ["samtools", "view", "-H", unsorted_bam],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        # Unsort name-sorts (Picard queryname order), mates side by side.
        assert "SO:queryname" in res.stdout


class TestExtractAdvancedSmoke:
    """Ported from test_extract_advanced.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")
        self.fake_ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    @pytest.mark.skipif(SAMTOOLS_MISSING, reason="samtools not found in PATH")
    def test_extract_mito_fasta(self):
        args = [
            "consensus",
            "mt",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--ref",
            self.fake_ref,
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert os.path.exists(os.path.join(self.outdir, "fake_MT.fasta"))
        assert assert_file_contains(os.path.join(self.outdir, "fake_MT.fasta"), ">")

    @pytest.mark.skipif(
        BCFTOOLS_MISSING or SAMTOOLS_MISSING,
        reason="bcftools or samtools not found in PATH",
    )
    def test_extract_mito_vcf(self):
        args = [
            "call",
            "mt",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
            "--ref",
            self.fake_ref,
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert verify_vcf(os.path.join(self.outdir, "fake_MT.vcf.gz"))


class TestInfoCoverageSmoke:
    """Ported from test_info_coverage.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")

    def test_info_base(self):
        rc, stdout, stderr = run_cli(["info", "--input", self.fake_bam])
        assert rc == 0
        assert "Avg Read Length" in stdout or "Avg Read Length" in stderr

    def test_info_coverage_sample(self):
        args = [
            "info",
            "coverage-sample",
            "--input",
            self.fake_bam,
            "--outdir",
            self.outdir,
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert os.path.exists(os.path.join(self.outdir, "fake.bam_samplecvg.json"))


class TestMicroarraySmoke:
    """Ported from test_microarray_basics.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.ref_dir = os.path.join(self.outdir, "fake_ref")
        os.makedirs(os.path.join(self.ref_dir, "downloads"), exist_ok=True)
        os.makedirs(os.path.join(self.ref_dir, "genomes"), exist_ok=True)
        os.makedirs(os.path.join(self.ref_dir, "microarray"), exist_ok=True)
        os.makedirs(
            os.path.join(self.ref_dir, "raw_file_templates/body"), exist_ok=True
        )
        os.makedirs(
            os.path.join(self.ref_dir, "raw_file_templates/head"), exist_ok=True
        )

        # Create dummy templates
        with open(
            os.path.join(self.ref_dir, "raw_file_templates/head/23andMe_V5.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("# rsid\tchromosome\tposition\tgenotype\n")
        with open(
            os.path.join(self.ref_dir, "raw_file_templates/body/23andMe_V5_1.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("rs1\tchr1\t10\n")
        with open(
            os.path.join(self.ref_dir, "raw_file_templates/body/23andMe_V5_2.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("rs2\tchr1\t20\n")

        # Create dummy genome
        self.fake_hg38_fa = os.path.join(self.ref_dir, "genomes", "hg38.fa")
        genome_text = ">chr1\nACGTACGTACGTACGTACGTACGTACGTACGTACGTACGT\n"
        with open(self.fake_hg38_fa, "w", encoding="utf-8") as f:
            f.write(genome_text)

        if check_tool("bgzip"):
            fast_bgzip(self.fake_hg38_fa + ".gz", genome_text)
            if check_tool("samtools"):
                subprocess.run(
                    ["samtools", "faidx", self.fake_hg38_fa + ".gz"], check=True
                )

        for chain in (
            "GRCh38_to_GRCh37.chain.gz",
            "GRCh37_to_GRCh38.chain.gz",
            "NCBI36_to_GRCh37.chain.gz",
        ):
            with gzip.open(
                os.path.join(self.ref_dir, chain), "wt", encoding="utf-8"
            ) as f:
                f.write("chain 40 chr1 40 + 0 40 chr1 40 + 0 40 1\n40\n\n")

        # Create dummy SNP tab file
        tab_text = (
            "#CHROM\tPOS\tID\tREF\tALT\nchr1\t10\trs1\tA\tG\nchr1\t20\trs2\tC\tT\n"
        )
        tab_file = os.path.join(self.ref_dir, "microarray", "All_SNPs_hg38_ref.tab")
        if check_tool("bgzip") and check_tool("tabix"):
            fast_tabix_tsv(tab_file + ".gz", tab_text)
        else:
            with open(tab_file, "w", encoding="utf-8") as f:
                f.write(tab_text)

    @pytest.mark.skipif(
        BCFTOOLS_MISSING or not check_tool("bgzip") or not check_tool("tabix"),
        reason="bcftools, bgzip, or tabix not found in PATH",
    )
    def test_microarray_basics(self):
        # 1. Create dummy input VCF
        input_vcf_gz = os.path.join(self.outdir, "input.vcf.gz")
        fast_bgzip_index_text(
            input_vcf_gz,
            "##fileformat=VCFv4.2\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE\n"
            "chr1\t10\t.\tA\tG\t100\tPASS\t.\tGT\t0/1\n",
        )

        # 2. Run microarray command
        args = [
            "microarray",
            "--input",
            input_vcf_gz,
            "--ref",
            self.ref_dir,
            "--outdir",
            self.outdir,
            "--ref-vcf-tab",
            os.path.join(self.ref_dir, "microarray", "All_SNPs_hg38_ref.tab.gz"),
            "--formats",
            "23andme_v5",
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0, stderr
        output_file = os.path.join(self.outdir, "input_23andMe_V5.zip")
        kit = kit_text(output_file)
        assert "rs1" in kit
        assert "rs2" in kit

        # The library has no 23andMe v2 template; the one the CLI ships is used.
        rc, stdout, stderr = run_cli([*args[:-1], "23andme_v1"])
        assert rc == 0, stderr
        lines = kit_text(os.path.join(self.outdir, "input_23andMe_V2.zip")).splitlines()
        assert any("build 36" in line for line in lines[:20])
        body = [line for line in lines if not line.startswith("#")]
        assert len(body) == 579070
        assert body[0] == "rs3094315\t1\t742429\t--"


class TestRefBasicsSmoke:
    """Ported from test_ref_basics.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)

    def test_ref_lifecycle(self, _small_align_fastq):
        ref_paths = glob.glob(os.path.join(_small_align_fastq, "fake_ref_hg38_*.fa"))
        assert len(ref_paths) > 0
        ref_path = ref_paths[0]

        downloaded = os.path.join(self.outdir, "downloaded.fa")
        shutil.copy(ref_path, downloaded)

        # 3. Test 'ref index'
        rc, stdout, stderr = run_cli(["ref", "index", "--ref", downloaded])
        assert rc == 0
        assert os.path.exists(downloaded + ".fai")

        # 4. Test 'ref count-ns'
        rc, stdout, stderr = run_cli(["ref", "count-ns", "--ref", downloaded])
        assert rc == 0, stderr
        assert os.path.exists(os.path.join(self.outdir, "downloaded_nbin.csv"))

        # 5. Test 'ref verify'
        rc, stdout, stderr = run_cli(["ref", "verify", "--ref", downloaded])
        assert rc == 0
        assert "appears to be valid" in stdout or "appears to be valid" in stderr


class TestRepairBasicsSmoke:
    """Ported from test_repair_basics.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)

    def test_repair_ftdna_bam(self):
        sam_content = (
            "@HD\tVN:1.6\tSO:coordinate\n"
            "@SQ\tSN:chr1\tLN:1000\n"
            "read 1\t99\tchr1\t100\t60\t100M\t=\t200\t100\tAAAAAAAAAA\t##########\n"
        )
        rc, stdout, stderr = run_cli(["reads", "repair"], stdin_str=sam_content)
        assert rc == 0
        assert "read:1" in stdout

    @pytest.mark.skipif(BCFTOOLS_MISSING, reason="bcftools not found in PATH")
    def test_repair_ftdna_vcf(self):
        vcf_content = (
            "##fileformat=VCFv4.2\n"
            '##FILTER=<ID=PASS,Description="All filters passed">\n'
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            '##INFO=<ID=DP,Number=1,Type=Integer,Description="Total Depth">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
            "chr1\t100\t.\tA\tG\t100\tDP=1\t.\tGT\t0/1\n"
        )
        rc, stdout, stderr = run_cli(
            ["vcf", "repair", "--source", "ftdna"], stdin_str=vcf_content
        )
        assert rc == 0
        assert "DP1" in stdout

        # Verify validity
        repaired_path = os.path.join(self.outdir, "repaired.vcf")
        with open(repaired_path, "w", encoding="utf-8") as f:
            f.write(stdout)
        assert verify_vcf(repaired_path)


class TestLineageSmoke:
    """Ported from test_lineage_basics.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_vcf = os.path.join(FAKE_DIR, "fake.vcf.gz")

    def test_lineage_y_haplogroup(self):
        if not yleaf_tables_cached("hg38"):
            pytest.skip("Native Yleaf reference tables are not cached")
        args = [
            "lineage",
            "y",
            "--download",
            "--input",
            self.fake_vcf,
            "--outdir",
            self.outdir,
            "--no-ref-inference",
        ]
        rc, stdout, stderr = run_cli(args)
        # Fake data may not contain Yleaf-informative markers; verify execution.
        assert "Yleaf" in stdout or "Yleaf" in stderr


class TestQCFakeDataSmoke:
    """Ported from test_qc_fake_data.sh"""

    def test_qc_fake_data_generation(self, tmp_path):
        outdir = str(tmp_path)
        args = [
            "qc",
            "fake-data",
            "--outdir",
            outdir,
            "--build",
            "hg38",
            "--type",
            "bam,vcf",
            "--coverage",
            "0.1",
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert verify_bam(os.path.join(outdir, "fake.bam"))
        assert verify_vcf(os.path.join(outdir, "fake.vcf.gz"))


class TestVEPSmoke:
    """Ported from test_vep_basics.sh and test_vep_full.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path, pytestconfig):
        self.outdir = str(tmp_path)
        self.fake_vcf = os.path.join(FAKE_DIR, "fake.vcf.gz")
        self.real_ref = pytestconfig.getoption("real_ref")

    @pytest.mark.skipif(VEP_MISSING, reason="VEP not available")
    def test_vep_basics(self):
        # Annotation requires an installed local cache; it never falls back
        # to Ensembl's public database.
        cache = vep_cache_dir(self.real_ref)
        if not (cache / "homo_sapiens").is_dir():
            pytest.skip(f"no VEP cache at {cache}; pass --real-ref <library>")
        args = [
            "annotate",
            "vep",
            "--input",
            self.fake_vcf,
            "--outdir",
            self.outdir,
            "--format",
            "vcf",
            "--vep-cache",
            str(cache),
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0, stderr
        # vep writes <input stem>_vep.vcf.gz, its consequences in INFO/CSQ.
        out = os.path.join(self.outdir, "fake_vep.vcf.gz")
        assert verify_vcf(out)
        with gzip.open(out, "rt", encoding="utf-8") as vcf:
            assert any(line.startswith("##INFO=<ID=CSQ") for line in vcf)


class TestRobustnessSmoke:
    """Ported from test_robustness_ux.sh and test_stress_scenarios.sh"""

    def test_invalid_input_file(self, tmp_path):
        outdir = str(tmp_path)
        args = ["info", "--input", "/non/existent/file.bam", "--outdir", outdir]
        rc, stdout, stderr = run_cli(args)
        # Current CLI returns 0 but prints error to stderr/stdout.
        # Ideally it should return != 0, but we test current behavior.
        assert "not found" in stdout or "not found" in stderr or rc != 0

    def test_invalid_command(self):
        rc, stdout, stderr = run_cli(["invalid-command"])
        assert rc != 0


class TestPixiFallbackSmoke:
    """Ported from test_pixi_fallback.sh"""

    def test_pixi_help(self):
        # Just check if the pixi-related help or info is accessible
        rc, stdout, stderr = run_cli(["deps", "check", "--tool", "samtools"])
        assert rc == 0
        assert "samtools" in stdout
