"""Trio gVCF reference blocks and symbolic variant spans with real bcftools."""

import hashlib
import subprocess
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, write_fasta
from tests.test_trio_vcfs import _ids, _run_trio, _vcf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = needs_htslib


@pytest.mark.parametrize(
    "reference", ["matching", "matching_no_alt", "wrong_length", "wrong_md5"]
)
def test_1899_gvcf_parent_block_covers_child_site_even_without_alt_declaration(
    tmp_path: Path, reference: str
) -> None:
    """With a reference, gVCFs merge with --gvcf: the mother's block (100-1000)
    gives her 0/0 at the child's site 500 rather than a missing genotype."""
    ref_sequence = "T" * (1300 if reference == "wrong_length" else 1200)
    if reference == "wrong_md5":
        ref_sequence = "C" + ref_sequence[1:]
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": ref_sequence})
    child = _vcf(
        tmp_path / "child.vcf.gz",
        ["500 dn T A 0/1:50"],
        length=1200,
        md5=hashlib.md5(b"T" * 1200, usedforsecurity=False).hexdigest(),
    )
    alt, block = (
        (".", "")
        if reference == "matching_no_alt"
        else ("<*>", '##ALT=<Description="Any other allele",ID=*>\n')
    )
    mother = _vcf(
        tmp_path / "mother.vcf.gz",
        [f"100 . T {alt} 0/0:40|END=1000"],
        header=block,
        chrom="1",
        length=1200,
    )
    father = _vcf(
        tmp_path / "father.vcf.gz",
        ["500 . T . 0/0:50", "900 inh T A 0/1:50"],
        length=1200,
    )
    out = tmp_path / "out"
    regional_args = ("--ref", str(ref), "--region", "chr1:500-500")
    if reference.startswith("wrong_"):
        detail = "lengths" if reference == "wrong_length" else "MD5 digests"
        with pytest.raises(
            WGSExtractError, match=f"gVCF reference.*contig {detail} differ"
        ):
            _run_trio((child, mother, father), out, *regional_args)
        assert not (out / "trio_denovo.vcf.gz").exists()
        return
    _run_trio((child, mother, father), out, *regional_args)

    assert _ids(out / "trio_denovo.vcf.gz") == ["dn"]
    bcftools = get_tool_path("bcftools")
    assert bcftools is not None
    genotypes = subprocess.run(
        [bcftools, "query", "-f", "[%GT ]\n",
         str(out / "trio_denovo.vcf.gz")],
        capture_output=True, text=True, encoding="utf-8", check=True,
    ).stdout.split()  # fmt: skip
    assert genotypes[:2] == ["0/1", "0/0"]


@pytest.mark.parametrize("region_args", [(), ("--region", "1:500-500")])
def test_1899_trio_refuses_to_drop_symbolic_deletion_span_during_gvcf_merge(
    tmp_path: Path,
    region_args: tuple[str, ...],
) -> None:
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "T" * 1200})
    files = (
        _vcf(tmp_path / "child.vcf.gz", ["500 dn T A 0/1:50"], length=1200),
        _vcf(tmp_path / "mother.vcf.gz", ["100 . T . 0/0:40|END=1000"], length=1200),
        _vcf(
            tmp_path / "father.vcf.gz", ["200 del T <DEL> 0/1:50|END=900"], length=1200
        ),
    )
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="discard their INFO/END"):
        _run_trio(files, out, "--ref", str(ref), *region_args)
    assert not list(out.glob("trio_*.vcf.gz"))
