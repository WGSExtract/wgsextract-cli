"""Malformed metadata must not hide valid sequence and contig identities."""

import pytest

from wgsextract_cli.core.variant_files import calculate_bam_md5, vcf_header_chromosomes


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_contig_id_ignores_quoted_description(newline):
    header = '##contig=<Description="text ID=other, etc",ID=chr1,length=100>' + newline
    assert vcf_header_chromosomes(header) == ["chr1"]


def test_empty_embedded_signature_uses_sequence_dictionary():
    header = "@SQ\tSN:chr1\tLN:100\n"
    assert calculate_bam_md5(
        "unused.bam", header=header + "@CO\tMD5:\n"
    ) == calculate_bam_md5("unused.bam", header=header)
