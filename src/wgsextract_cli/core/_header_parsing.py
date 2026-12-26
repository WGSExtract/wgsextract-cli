"""Pure SAM/VCF header text parsers shared by artifact inspection and metadata."""

from __future__ import annotations

from collections.abc import Iterator

from wgsextract_cli.core.chromosomes import accession_length
from wgsextract_cli.core.vcf_header import attributes

_VCF_CONTIG_PREFIX = "##contig=<"


def read_group_fields(line: str) -> list[tuple[str, str]] | None:
    """Parse one SAM @RG record, retaining the order and any repeated tags."""
    record, separator, fields = line.rstrip("\r\n").partition("\t")
    if record != "@RG" or not separator:
        return None
    tags = (field.partition(":") for field in fields.split("\t"))
    return [(tag, value) for tag, colon, value in tags if colon]


def read_group_records(header: str) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    """Yield the original @RG lines and their parsed fields, in header order."""
    for line in header.splitlines():
        if (fields := read_group_fields(line)) is not None:
            yield line, fields


def read_groups(header: str) -> list[dict[str, str]]:
    """The tags of each @RG record, with the last value winning for repeated tags."""
    return [dict(fields) for _, fields in read_group_records(header)]


def read_group_samples(header: str) -> list[str]:
    """Distinct nonempty SM values in first-seen order."""
    return list(
        dict.fromkeys(
            value
            for _, fields in read_group_records(header)
            for tag, value in fields
            if tag == "SM" and value
        )
    )


def _parse_sq_line(line: str) -> dict[str, str] | None:
    if not line.startswith("@SQ"):
        return None
    return dict(
        field.split(":", 1)
        for field in line.rstrip("\r\n").split("\t")[1:]
        if ":" in field
    )


def header_sequences(header: str) -> list[dict[str, str]]:
    """The tags (SN, LN, M5, ...) of each @SQ line in a SAM header or .dict."""
    rows: list[dict[str, str]] = []
    for line in header.splitlines():
        if (row := _parse_sq_line(line)) is not None:
            rows.append(row)
    return rows


def sequence_lengths(header: str) -> dict[str, int]:
    """Contig lengths from BAM/CRAM @SQ lines, else from VCF ##contig lines.

    A VCF may leave lengths out. An accession names one sequence, so its length
    is known anyway, and checks against another assembly still work.
    """
    lengths: dict[str, int] = {}
    for line in header.splitlines():
        if not line.startswith("@SQ"):
            continue
        fields = dict(
            part.split(":", 1) for part in line.split("\t")[1:] if ":" in part
        )
        if "SN" in fields and fields.get("LN", "").isdigit():
            lengths[fields["SN"]] = int(fields["LN"])
    if lengths:
        return lengths
    for line in header.splitlines():
        if line.startswith(_VCF_CONTIG_PREFIX) and line.endswith(">"):
            metadata = attributes(line[len(_VCF_CONTIG_PREFIX) : -1])
            name, length = metadata.get("ID"), metadata.get("length", "")
            if name and length.isdecimal():
                lengths[name] = int(length)
            elif name and (known := accession_length(name.strip('"'))):
                lengths[name] = known
    return lengths


def vcf_header_samples(header: str) -> list[str]:
    """Return sample columns, in file order, from the VCF column header."""
    for line in header.splitlines():
        if line.startswith("#CHROM\t"):
            return line.split("\t")[9:]
    return []
