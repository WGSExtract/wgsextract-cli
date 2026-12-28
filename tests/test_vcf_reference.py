"""The reference probe's record budget counts malformed body rows too."""

import pytest

from wgsextract_cli.core.vcf_reference import _stream_vcf_snps


@pytest.mark.parametrize("malformed", ["bad\n", "1\tbad\t.\tA\tC\n"])
def test_malformed_vcf_rows_count_toward_scan_bound(tmp_path, malformed):
    path = tmp_path / "malformed.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n" + malformed * 10000 + "1\t100\trs1\tA\tC\n",
        encoding="utf-8",
    )
    assert _stream_vcf_snps(str(path)) == ([], {}, "")


@pytest.mark.parametrize("prefix", ["", "bad\n1\tbad\t.\tA\tC\n"])
def test_valid_vcf_sites_within_budget_are_unchanged(tmp_path, prefix):
    path = tmp_path / "valid.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n" + prefix + "1\t100\trs1\tA\tC\n", encoding="utf-8"
    )
    sites, maximum, naming = _stream_vcf_snps(str(path))
    assert [(site.chrom, site.pos, site.rsid, site.ref) for site in sites] == [
        ("1", 100, "rs1", "A")
    ]
    assert maximum == {"1": 100}
    assert naming == "Num"


def test_header_only_vcf_has_no_reference_evidence(tmp_path):
    path = tmp_path / "header.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\n", encoding="utf-8"
    )
    assert _stream_vcf_snps(str(path)) == ([], {}, "")
