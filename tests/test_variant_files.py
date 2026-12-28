"""Malformed metadata must not hide valid sequence and contig identities."""

from wgsextract_cli.core.variant_files import vcf_header_chromosomes


def test_contig_id_ignores_quoted_description():
    header = '##contig=<Description="text ID=other, etc",ID=chr1,length=100>\n'
    assert vcf_header_chromosomes(header) == ["chr1"]
