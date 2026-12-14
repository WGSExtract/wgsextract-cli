from pathlib import Path
from typing import Any

import pytest

from tests.e2e_base import E2EBase
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser, fast_bgzip_index_text
from wgsextract_cli.cli import parser as cli_parser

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
        """Reuse fingerprinted tool versions, lazy CLI parser, and read-only
        pysam htslib queries across chrM E2E invocations."""
        del reuse_tool_versions
        install_fast_htslib_queries(monkeypatch)

        real_build_parser = cli_parser.build_parser
        building = False

        def fast_build_parser(*, lazy: bool = False) -> Any:
            nonlocal building
            if not lazy or building:
                return real_build_parser(lazy=lazy)
            building = True
            try:
                return cached_lazy_parser()
            finally:
                building = False

        monkeypatch.setattr(cli_parser, "build_parser", fast_build_parser)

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
