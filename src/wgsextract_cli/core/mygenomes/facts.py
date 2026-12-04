"""The quick facts kept with a catalogued file: what its header says (build,
sample names) or, for microarray raw data, its vendor. Only headers are read;
nothing runs a tool."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from wgsextract_cli.core.artifact_facts import (
    assembly_of,
    header_lengths,
    header_samples,
    read_header,
)
from wgsextract_cli.core.mygenomes.files import Role, microarray_vendor


def _header(path: Path, role: Role) -> tuple[str | None, str]:
    name = path.name.lower()
    if role == "alignment":
        if name.endswith(".cram"):
            from wgsextract_cli.core.alignment.cram_header import read_cram_header

            return read_cram_header(path), "cram"
        return (
            (read_header(path, "bam"), "bam") if name.endswith(".bam") else (None, "")
        )
    if role == "vcf":
        kind = "bcf" if name.endswith(".bcf") else "vcf"
        return read_header(path, kind), kind
    return None, ""


def file_facts(path: Path, role: Role, archive: bool = False) -> dict[str, Any]:
    """Build and sample names of an alignment or VCF, the vendor of microarray
    raw data; empty when there is nothing quick to learn."""
    if archive:
        return {}
    if role == "microarray":
        vendor = microarray_vendor(path)
        return {"vendor": vendor} if vendor else {}
    header, kind = _header(path, role)
    if not header:
        return {}
    facts: dict[str, Any] = {}
    build = assembly_of(header_lengths(header))
    if build:
        facts["build"] = build
    samples = header_samples(header, kind)
    if samples:
        facts["samples"] = samples[:20]
    return facts
