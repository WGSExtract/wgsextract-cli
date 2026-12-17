from pathlib import Path

import pytest

from tests.e2e_base import E2EBase
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
    install_cached_build_parser,
)

pytestmark = pytest.mark.shared_fake_data


class TestE2EFocused(E2EBase):
    """Focused E2E run restricted to chrM; fast enough for routine verification."""

    REGION = "chrM"
    MODE = "CHRM"
    __test__ = True

    @pytest.fixture(autouse=True)
    def _accelerate_e2e_queries(
        self,
        monkeypatch: pytest.MonkeyPatch,
        reuse_tool_versions: None,
    ) -> None:
        """Reuse fingerprinted tool versions and lazy CLI parser across chrM E2E invocations."""
        del reuse_tool_versions
        install_cached_build_parser(monkeypatch)

    def test_34_vcf_trio_denovo(self, tmp_path: Path) -> None:
        header = (
            "##fileformat=VCFv4.2\n##contig=<ID=chrM,length=16569>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE\n"
        )
        record = "chrM\t100\t.\tA\tG\t100\tPASS\t.\tGT\t"
        vcfs = {
            member: fast_bgzip_index_text(
                tmp_path / f"{member}.vcf.gz", header + record + gt + "\n"
            )
            for member, gt in (("child", "0/1"), ("mom", "0/0"), ("dad", "0/0"))
        }

        self.run_real(
            "34 vcf trio denovo",
            [
                "vcf",
                "trio",
                "--proband",
                "{input}",
                "--mother",
                vcfs["mom"],
                "--father",
                vcfs["dad"],
                "--mode",
                "denovo",
            ],
            "ButtonBAMStats",
            input_path=vcfs["child"],
        )
