import gzip
import os
import random
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import write_fasta, write_read_pairs
from tests.smoke_utils import (
    ensure_fake_data,
    verify_bam,
    verify_vcf,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.file_lock import build_lock

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()
_LOCAL_TOOL_CACHE: dict[str, bool] = {}
_REAL_BUILD_PARSER = cli_parser.build_parser
_LAZY_PARSER_CACHE: dict[tuple[tuple[str, str], ...], tuple[Any, Any]] = {}


def _cached_lazy_parser() -> tuple[Any, Any]:
    key = tuple(
        sorted((k, repr(v)) for k, v in settings.items() if k != "state_directory")
    )
    cached = _LAZY_PARSER_CACHE.get(key)
    if cached is None:
        cached = _REAL_BUILD_PARSER(lazy=True)
        _LAZY_PARSER_CACHE[key] = cached
    return cached


def _has_tool(tool_name: str) -> bool:
    """In-process equivalent of smoke_utils.check_tool without spawning Python."""
    if tool_name not in _LOCAL_TOOL_CACHE:
        saved = os.environ.pop("PIXI_EXE", None)
        clear_tool_caches()
        try:
            _LOCAL_TOOL_CACHE[tool_name] = get_tool_path(tool_name) is not None
        finally:
            if saved is not None:
                os.environ["PIXI_EXE"] = saved
            clear_tool_caches()
    return _LOCAL_TOOL_CACHE[tool_name]


pytestmark = [
    pytest.mark.shared_fake_data,
    pytest.mark.usefixtures("reuse_tool_versions"),
]

# Base directory for the CLI project
CLI_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAKE_DIR = os.path.join(CLI_ROOT, "out/fake_30x")


def run_cli(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    merged_env = {**os.environ, **env} if env else None
    return run_cli_in_process(args, env=merged_env)


@pytest.fixture(autouse=True)
def _reuse_lazy_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    def _cached_build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=lazy)
        return _cached_lazy_parser()

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)


@pytest.fixture(scope="session", autouse=True)
def shared_fake_data():
    """Ensure fake data exists for all tests in this session."""
    ensure_fake_data(FAKE_DIR)


@pytest.fixture(scope="module")
def _sliced_fake_bam(
    tmp_path_factory: pytest.TempPathFactory, shared_fake_data
) -> Path:
    """A small region slice of FAKE_DIR/fake.bam with the full hg38 @SQ header,
    shared across xdist workers under basetemp."""
    del shared_fake_data
    cache_dir = shared_basetemp_cache(tmp_path_factory, "smoke-expert-slice")
    root = cache_dir / "chr1-10k"
    target = root / "fake.bam"
    marker = root / "complete"
    if not (marker.is_file() and target.is_file() and Path(f"{target}.bai").is_file()):
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"chr1-10k.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not (
                marker.is_file()
                and target.is_file()
                and Path(f"{target}.bai").is_file()
            ):
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                staged_bam = staging / "fake.bam"
                source_bam = os.path.join(FAKE_DIR, "fake.bam")
                if _pysam is not None:
                    with _PYSAM_LOCK:
                        with (
                            _pysam.AlignmentFile(source_bam, "rb") as reader,
                            _pysam.AlignmentFile(
                                str(staged_bam), "wb", template=reader
                            ) as writer,
                        ):
                            for record in reader.fetch("chr1", 0, 10000):
                                writer.write(record)
                        _pysam.index(str(staged_bam))
                else:
                    subprocess.run(
                        [
                            "samtools",
                            "view",
                            "-b",
                            "-o",
                            str(staged_bam),
                            source_bam,
                            "chr1:1-10000",
                        ],
                        check=True,
                    )
                    subprocess.run(["samtools", "index", str(staged_bam)], check=True)
                (staging / "complete").touch()
                staging.rename(root)
    return target


class TestPerformanceBoostSmoke:
    """Ported from test_perf_boost.sh"""

    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.r1 = os.path.join(self.outdir, "fake_R1.fastq.gz")
        self.r2 = os.path.join(self.outdir, "fake_R2.fastq.gz")

        # Compact synthetic reference + paired reads (with a duplicate pair for
        # samblaster) so bwa index + alignment runs in milliseconds instead of
        # indexing a 12 MB scaled genome from scratch.
        rng = random.Random(42)
        genome = "".join(rng.choice("ACGT") for _ in range(12000))
        ref_path = tmp_path / "fake_ref_hg38_compact.fa"
        if _pysam is not None:
            ref_path.write_text(f">chr1\n{genome}\n", encoding="utf-8")
            with _PYSAM_LOCK:
                _pysam.faidx(str(ref_path))
        else:
            write_fasta(ref_path, {"chr1": genome})
        self.ref = str(ref_path)

        plain_r1 = tmp_path / "plain_R1.fastq"
        plain_r2 = tmp_path / "plain_R2.fastq"
        starts = [500, 500, *range(900, 10500, 450)]
        write_read_pairs(genome, plain_r1, plain_r2, starts, frag=300)
        for src, dst in ((plain_r1, self.r1), (plain_r2, self.r2)):
            with gzip.open(dst, "wb") as sink:
                sink.write(src.read_bytes())
            src.unlink()

    @pytest.mark.skipif(
        not _has_tool("bwa") or not _has_tool("samtools"),
        reason="bwa or samtools missing",
    )
    def test_performance_boost_usage(self):
        # Run alignment and check if optimized tools are used
        rc, stdout, stderr = run_cli(
            [
                "reads",
                "align",
                "--r1",
                self.r1,
                "--r2",
                self.r2,
                "--ref",
                self.ref,
                "--outdir",
                self.outdir,
                "--debug",
            ]
        )
        assert rc == 0
        bam = os.path.join(self.outdir, "fake_aligned.bam")
        assert verify_bam(bam)
        # #545: the sorter indexes as it writes, with no separate index pass.
        assert os.path.exists(bam + ".bai")

        # Check for optimized tools in logs if they are installed
        if _has_tool("samblaster"):
            assert "Using samblaster" in stdout or "Using samblaster" in stderr


class TestExpertScenariosSmoke:
    """Ported from test_expert_scenarios.sh"""

    @pytest.fixture(autouse=True)
    def setup_paths(self):
        self.bam = os.path.join(FAKE_DIR, "fake.bam")
        self.vcf = os.path.join(FAKE_DIR, "fake.vcf.gz")
        self.ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    def test_quiet_mode(self):
        # Verify quiet mode suppresses informational logs
        rc, stdout, stderr = run_cli(["info", "--input", self.bam, "--quiet"])
        assert rc == 0
        # Check that common info icons/tags are NOT present
        assert "ℹ️" not in stdout and "ℹ️" not in stderr

    @pytest.mark.skipif(not _has_tool("samtools"), reason="samtools missing")
    def test_multi_region_extract(self, tmp_path):
        outdir = str(tmp_path)
        region = "chr1:1-1000,chr1:5000-6000"
        args = [
            "reads",
            "extract",
            "--input",
            self.bam,
            "--outdir",
            outdir,
            "--region",
            region,
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        expected_bam = os.path.join(outdir, "fake_chr1_1-1000_chr1_5000-6000.bam")
        assert os.path.exists(expected_bam)
        assert verify_bam(expected_bam)

    @pytest.mark.skipif(not _has_tool("bcftools"), reason="bcftools missing")
    def test_complex_vcf_filter(self, tmp_path):
        outdir = str(tmp_path)
        expr = "QUAL>10 && (POS<5000 || POS>10000)"
        args = [
            "vcf",
            "filter",
            "--input",
            self.vcf,
            "--outdir",
            outdir,
            "--expr",
            expr,
        ]
        rc, stdout, stderr = run_cli(args)
        assert rc == 0
        assert verify_vcf(os.path.join(outdir, "filtered.vcf.gz"), allow_empty=True)

    @pytest.mark.skipif(not _has_tool("samtools"), reason="samtools missing")
    def test_bam_cram_consistency(self, tmp_path, _sliced_fake_bam):
        in_dir = tmp_path / "in"
        in_dir.mkdir()
        bam = in_dir / "fake.bam"
        shutil.copyfile(_sliced_fake_bam, bam)
        shutil.copyfile(f"{_sliced_fake_bam}.bai", f"{bam}.bai")

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        outdir = str(out_dir)
        cram = os.path.join(outdir, "consistency.cram")
        # Convert BAM to CRAM
        rc_conv, out_conv, err_conv = run_cli(
            [
                "bam",
                "to-cram",
                "--input",
                str(bam),
                "--ref",
                self.ref,
                "--outdir",
                outdir,
            ]
        )
        assert rc_conv == 0, f"{out_conv}\n{err_conv}"
        shutil.move(os.path.join(outdir, "fake.cram"), cram)
        if os.path.exists(os.path.join(outdir, "fake.cram.crai")):
            shutil.move(os.path.join(outdir, "fake.cram.crai"), cram + ".crai")

        # Run info and compare MD5
        rc1, out1, err1 = run_cli(["info", "--input", str(bam), "--quiet"])
        rc2, out2, err2 = run_cli(
            ["info", "--input", cram, "--ref", self.ref, "--quiet"]
        )
        assert rc1 == 0, f"{out1}\n{err1}"
        assert rc2 == 0, f"{out2}\n{err2}"

        def get_md5(text):
            m = re.search(r"MD5 Signature:\s+([a-f0-9]+)", text)
            return m.group(1) if m else None

        md5_bam = get_md5(out1)
        md5_cram = get_md5(out2)

        assert md5_bam is not None
        assert md5_bam == md5_cram


class TestSpecialPathsSmoke:
    """Ported from test_special_paths.sh"""

    def test_space_and_special_chars(self, tmp_path, _sliced_fake_bam):
        # Create a directory with spaces and @#
        special_dir = os.path.join(tmp_path, "space dir @#")
        os.makedirs(special_dir)

        # Copy fake data there
        special_bam = os.path.join(special_dir, "fake data.bam")
        shutil.copyfile(_sliced_fake_bam, special_bam)
        shutil.copyfile(f"{_sliced_fake_bam}.bai", special_bam + ".bai")

        rc, stdout, stderr = run_cli(["info", "--input", special_bam])
        assert rc == 0
        assert "Avg Read Length" in stdout or "Avg Read Length" in stderr


class TestMixedNamingSmoke:
    """Ported from test_mixed_chrom_naming.sh"""

    @pytest.mark.skipif(not _has_tool("samtools"), reason="samtools missing")
    def test_mixed_chrom_naming_handling(self, tmp_path):
        outdir = str(tmp_path)
        # Create a BAM with '1' instead of 'chr1' covering the extracted region.
        alt_bam = os.path.join(outdir, "alt_naming.bam")
        source_bam = os.path.join(FAKE_DIR, "fake.bam")
        if _pysam is not None:
            with _PYSAM_LOCK:
                with _pysam.AlignmentFile(source_bam, "rb") as reader:
                    header_dict = reader.header.to_dict()
                    for sq in header_dict.get("SQ", ()):
                        if sq.get("SN") == "chr1":
                            sq["SN"] = "1"
                    with _pysam.AlignmentFile(
                        alt_bam, "wb", header=header_dict
                    ) as writer:
                        for record in reader.fetch("chr1", 0, 10000):
                            writer.write(record)
                _pysam.index(alt_bam)
        else:
            sam = subprocess.run(
                [
                    "samtools",
                    "view",
                    "-h",
                    source_bam,
                    "chr1:1-10000",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            ).stdout
            subprocess.run(
                ["samtools", "view", "-b", "-o", alt_bam, "-"],
                input=sam.replace("chr1", "1"),
                text=True,
                encoding="utf-8",
                check=True,
            )
            subprocess.run(["samtools", "index", alt_bam], check=True)

        # Test if extract handles the mismatch (it should normalize)
        rc, stdout, stderr = run_cli(
            [
                "reads",
                "extract",
                "--input",
                alt_bam,
                "--outdir",
                outdir,
                "--region",
                "1:1-1000",
            ]
        )
        assert rc == 0
        assert verify_bam(os.path.join(outdir, "alt_naming_1_1-1000.bam"))
