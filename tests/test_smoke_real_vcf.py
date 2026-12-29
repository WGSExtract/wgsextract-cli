import gzip
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.session_probe_cache import install_session_probe_cache
from tests.smoke_utils import check_tool, ensure_fake_data
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

pytestmark = [
    pytest.mark.shared_fake_data,
    pytest.mark.usefixtures("reuse_tool_versions"),
]

# --- DEPENDENCY CHECKS ---
BCFTOOLS_MISSING = not check_tool("bcftools")
SAMTOOLS_MISSING = not check_tool("samtools")
FREEBAYES_MISSING = not check_tool("freebayes")
TABIX_MISSING = not check_tool("tabix")
BGZIP_MISSING = not check_tool("bgzip")

# Base directory for the CLI project
CLI_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAKE_DIR = os.path.join(CLI_ROOT, "out/test-fixtures/smoke_basics_cov025")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    return run_cli_in_process(args)


def _has_variant_line(file_path: str) -> bool:
    try:
        if file_path.endswith(".gz"):
            with gzip.open(file_path, "rt", encoding="utf-8") as fh:
                return any(not line.startswith("#") for line in fh)
        with open(file_path, encoding="utf-8") as fh:
            return any(not line.startswith("#") for line in fh)
    except OSError:
        return False


def _verify_vcf(file_path: str, allow_empty: bool = False) -> bool:
    """Verify VCF existence, gzip magic, readable header, and optional records."""
    if not os.path.exists(file_path):
        return False
    bcftools = get_tool_path("bcftools")
    if bcftools is None:
        return os.path.getsize(file_path) > 0
    if file_path.endswith(".gz"):
        try:
            with open(file_path, "rb") as fh:
                if fh.read(2) != b"\x1f\x8b":
                    return False
        except OSError:
            return False
    pysam = _get_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.VariantFile(file_path) as vf:
                    if len(vf.header.samples) == 1:
                        _ = str(vf.header)
                        if not allow_empty:
                            return next(iter(vf), None) is not None
                        return True
            except (OSError, ValueError):
                return False
            finally:
                pysam.set_verbosity(prev)
    result = subprocess.run(["bcftools", "view", "-h", file_path], capture_output=True)
    if result.returncode != 0:
        return False
    return True if allow_empty else _has_variant_line(file_path)


@pytest.fixture(autouse=True)
def _fast_smoke_vcf_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture(scope="session", autouse=True)
def shared_fake_data():
    """Ensure fake data exists for all tests in this session."""
    ensure_fake_data(FAKE_DIR, coverage=0.25)


class TestVcfBasicsSmoke:
    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_vcf = os.path.join(FAKE_DIR, "fake.vcf.gz")
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")
        self.fake_ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    @pytest.mark.skipif(BCFTOOLS_MISSING, reason="bcftools missing")
    def test_vcf_annotate(self):
        args = [
            "annotate",
            "custom",
            "--input",
            self.fake_vcf,
            "--ann-vcf",
            self.fake_vcf,
            "--cols",
            "ID,QUAL",
            "--outdir",
            self.outdir,
        ]
        rc, stdout, stderr = _run_cli(args)
        assert rc == 0
        assert _verify_vcf(os.path.join(self.outdir, "annotated.vcf.gz"))

    @pytest.mark.skipif(BCFTOOLS_MISSING, reason="bcftools missing")
    def test_vcf_filter(self):
        args = [
            "vcf",
            "filter",
            "--input",
            self.fake_vcf,
            "--expr",
            "QUAL>10",
            "--outdir",
            self.outdir,
        ]
        rc, stdout, stderr = _run_cli(args)
        assert rc == 0
        assert _verify_vcf(
            os.path.join(self.outdir, "filtered.vcf.gz"), allow_empty=True
        )


class TestVcfCallingSmoke:
    @pytest.fixture(autouse=True)
    def setup_outdir(self, tmp_path):
        self.outdir = str(tmp_path)
        self.fake_bam = os.path.join(FAKE_DIR, "fake.bam")
        self.fake_ref = os.path.join(FAKE_DIR, "fake_ref.fa")

    @pytest.mark.skipif(
        FREEBAYES_MISSING or SAMTOOLS_MISSING, reason="freebayes or samtools missing"
    )
    def test_vcf_freebayes(self):
        args = [
            "call",
            "small",
            "--caller",
            "freebayes",
            "--input",
            self.fake_bam,
            "--ref",
            self.fake_ref,
            "--outdir",
            self.outdir,
            "--region",
            "chrM",
        ]
        rc, stdout, stderr = _run_cli(args)
        assert rc == 0
        assert _verify_vcf(
            os.path.join(self.outdir, "fake_snp.indel.freebayes.vcf.gz"),
            allow_empty=True,
        )


class TestVcfTrioSmoke:
    @pytest.fixture(autouse=True)
    def setup_trio_data(self, tmp_path):
        self.outdir = str(tmp_path)
        vcf_header = '##fileformat=VCFv4.2\n##contig=<ID=chrM,length=16569>\n##FORMAT=<ID=GT,Number=1,Type=String,Description="G">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT'
        self.child_vcf, self.mom_vcf, self.dad_vcf = (
            os.path.join(self.outdir, f"{n}.vcf.gz") for n in ["c", "m", "f"]
        )
        pysam = _get_pysam()
        bgzip_tool = get_tool_path("bgzip")
        tabix_tool = get_tool_path("tabix")
        if pysam is None and bgzip_tool is None:
            self.child_vcf, self.mom_vcf, self.dad_vcf = (
                p.removesuffix(".gz")
                for p in (self.child_vcf, self.mom_vcf, self.dad_vcf)
            )
        for n, gt, p in [
            ("PROBAND", "0/1", self.child_vcf),
            ("MOTHER", "0/0", self.mom_vcf),
            ("FATHER", "0/0", self.dad_vcf),
        ]:
            raw = p.removesuffix(".gz")
            content = f"{vcf_header}\t{n}\nchrM\t100\t.\tA\tG\t100\tPASS\t.\tGT\t{gt}\n"
            if pysam is not None:
                with _PYSAM_LOCK:
                    with pysam.BGZFile(p, "wb") as sink:
                        sink.write(content.encode("utf-8"))
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_index(p, preset="vcf", force=True)
                    finally:
                        pysam.set_verbosity(prev)
            else:
                Path(raw).write_bytes(content.encode("utf-8"))
                if bgzip_tool is not None:
                    run_command(["bgzip", "-f", raw], check=True)
                    if tabix_tool is not None:
                        run_command(["tabix", "-f", "-p", "vcf", p], check=True)

    @pytest.mark.skipif(BCFTOOLS_MISSING, reason="bcftools missing")
    def test_vcf_trio_denovo(self):
        args = [
            "vcf",
            "trio",
            "--proband",
            self.child_vcf,
            "--mother",
            self.mom_vcf,
            "--father",
            self.dad_vcf,
            "--mode",
            "denovo",
            "--outdir",
            self.outdir,
        ]
        rc, stdout, stderr = _run_cli(args)
        assert rc == 0
        assert _verify_vcf(
            os.path.join(self.outdir, "trio_denovo.vcf.gz"), allow_empty=True
        )


@pytest.mark.parametrize("use_pysam", [False, True], ids=["plain", "pysam"])
def test_trio_fixture_without_bgzip_uses_existing_input_paths(
    tmp_path, monkeypatch, use_pysam
):
    if use_pysam and _get_pysam() is None:
        pytest.skip("pysam missing")
    if not use_pysam:
        monkeypatch.setattr("tests.test_smoke_real_vcf._get_pysam", lambda: None)
    resolve = get_tool_path
    monkeypatch.setattr(
        "tests.test_smoke_real_vcf.get_tool_path",
        lambda tool: None if tool == "bgzip" else resolve(tool),
    )
    case = TestVcfTrioSmoke()
    TestVcfTrioSmoke.setup_trio_data.__wrapped__(case, tmp_path)
    for name in (case.child_vcf, case.mom_vcf, case.dad_vcf):
        path = Path(name)
        assert path.is_file()
        if use_pysam:
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                content = stream.read()
            assert Path(str(path) + ".tbi").is_file()
        else:
            content = path.read_text(encoding="utf-8")
        assert content.startswith("##fileformat=VCFv4.2\n")
        assert "chrM\t100\t.\tA\tG" in content
