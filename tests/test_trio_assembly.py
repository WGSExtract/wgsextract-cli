"""Trio assembly validation with real bcftools."""

from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.test_trio_vcfs import HEADER, _ids, _run_trio, _vcf
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = needs_htslib


@pytest.mark.parametrize(
    ("child_dict", "mother_dict", "message"),
    [
        ("length=248956422", "length=249250621", "Reference build mismatch"),
        ("length=100000", "length=99999", "contig lengths differ"),
        ("length=100000", "", "Cannot verify a common reference assembly"),
        (
            "length=100000,md5=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "length=100000,MD5=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "contig MD5 digests differ",
        ),
        (
            "length=100000,assembly=38",
            "length=100000,assembly=37",
            "Reference build mismatch",
        ),
    ],
)
def test_1897_trio_refuses_mismatched_or_unverifiable_assemblies(
    tmp_path: Path, child_dict: str, mother_dict: str, message: str
) -> None:
    files = []
    for role, chrom, contig, gt in (
        ("proband", "chr1", child_dict, "0/1"),
        ("mother", "1", mother_dict, "0/0"),
        ("father", "chr1", child_dict, "0/0"),
    ):
        plain = tmp_path / f"{role}.vcf"
        attributes = f"ID={chrom}" + (f",{contig}" if contig else "")
        plain.write_text(
            HEADER.replace("ID=chr1,length=100000", attributes)
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + f"{chrom}\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT:GQ\t{gt}:99\n",
            encoding="utf-8",
        )
        files.append(bgzip_index(plain))
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match=message):
        _run_trio(files, out)
    assert not (out / "trio_denovo.vcf.gz").exists()


@pytest.mark.parametrize("mixed_alias", [False, True])
def test_1897_hg19p13_distinct_mitochondrial_contigs_keep_their_names(
    tmp_path: Path, mixed_alias: bool
) -> None:
    dual_mito = "##contig=<ID=chr1,length=249250621>\n##contig=<ID=chrM,length=16571>\n"
    rcrs_only = "##contig=<ID=1,length=249250621>\n"
    files = []
    for role, genotype in (("proband", "0/1"), ("mother", "0/0"), ("father", "0/0")):
        unprefixed = mixed_alias and role == "mother"
        files.append(
            _vcf(
                tmp_path / f"{role}.vcf.gz",
                [f"100 {role} A G {genotype}:99"],
                header=rcrs_only if unprefixed else dual_mito,
                chrom="MT" if unprefixed else "chrMT",
                length=16569,
            )
        )
    out = tmp_path / "out"
    _run_trio(files, out)
    assert _ids(out / "trio_denovo.vcf.gz", "chrMT") == ["proband;mother;father"]


@pytest.mark.parametrize("extra_header", ["", "##contig=<ID=chr2,length=242193529>\n"])
def test_1897_plain_vcfs_with_known_build_can_omit_contig_lines(
    tmp_path: Path, extra_header: str
) -> None:
    files = []
    for role, chrom, gt in (
        ("proband", "chr1", "0/1"),
        ("mother", "1", "0/0"),
        ("father", "chr1", "0/0"),
    ):
        plain = tmp_path / f"{role}.vcf"
        plain.write_text(
            HEADER.replace("##contig=<ID=chr1,length=100000>", "##assembly=38")
            + extra_header
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + f"{chrom}\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT:GQ\t{gt}:99\n",
            encoding="utf-8",
        )
        files.append(str(plain))
    out = tmp_path / "out"
    _run_trio(files, out)
    assert _ids(out / "trio_denovo.vcf.gz") == ["candidate"]
