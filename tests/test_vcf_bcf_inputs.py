"""Annotation regressions for BCF inputs (#1904)."""

import os
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib, reference_for_vcf
from wgsextract_cli.commands.vcf.annotation_helpers import annotate_vcf
from wgsextract_cli.core.utils import run_command


def _write_vcf(path: Path, header: str, records: str, *, sample: str = "") -> str:
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
    if sample:
        columns += f"\tFORMAT\t{sample}"
    path.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        f"{header}{columns}\n{records}",
        encoding="utf-8",
        newline="\n",
    )
    return bgzip_index(path)


@needs_htslib
@pytest.mark.parametrize("mode", ["no-reference", "reference", "symlink-parent"])
def test_1904_bcf_annotation_preserves_alleles_and_depths(
    tmp_path: Path, mode: str
) -> None:
    sample = _write_vcf(
        tmp_path / "sample.vcf",
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allele depths">\n',
        "chr1\t10\t.\tA\tG,T\t.\tPASS\t.\tGT:AD\t1/2:10,2,8\n",
        sample="S",
    )
    bcf = tmp_path / "sample.bcf"
    if mode == "symlink-parent":
        actual = tmp_path / "actual"
        nested = actual / "nested"
        nested.mkdir(parents=True)
        link = tmp_path / "link"
        try:
            link.symlink_to(nested, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                pytest.skip("Directory symlinks require Windows developer mode")
            raise
        bcf = link / ".." / bcf.name
    run_command(["bcftools", "view", "-Ob", "-o", bcf, sample])
    resource = _write_vcf(
        tmp_path / "resource.vcf",
        '##INFO=<ID=MARK,Number=A,Type=String,Description="Allele annotation">\n',
        "chr1\t10\t.\tA\tG\t.\tPASS\tMARK=one\nchr1\t10\t.\tA\tT\t.\tPASS\tMARK=two\n",
    )
    reference = (
        str(reference_for_vcf(tmp_path / "ref.fa.gz", sample))
        if mode != "no-reference"
        else None
    )

    output = str(tmp_path / "annotated.vcf.gz")
    annotate_vcf(
        str(bcf), resource, "INFO/MARK", output, str(tmp_path), "Test resource",
        threads=1, reference=reference,
    )  # fmt: skip

    rows = run_command(
        ["bcftools", "query", "-f", "%ALT:%MARK:[%GT:%AD:%WGSE_AD_TOTAL]\n", output],
        capture_output=True,
    ).stdout
    assert rows.split() == ["G:one:1/0:10,2:20", "T:two:0/1:10,8:20"]
