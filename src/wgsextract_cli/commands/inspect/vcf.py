"""VCF/gVCF/BCF inspection for ``inspect``: header, build/model, samples, counts."""

from __future__ import annotations

import gzip
import os
import re
from pathlib import Path
from typing import Any

from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.core import sample_workspace
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.file_origin import extract_vcf_origin, is_clair3_header_line
from wgsextract_cli.core.file_probes import ProbeError, checking
from wgsextract_cli.core.imputed_vcf import describe as describe_imputation
from wgsextract_cli.core.imputed_vcf import imputation_info
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import (
    is_fasta_path,
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.variant_files import (
    get_file_version,
    verify_paths_exist,
)
from wgsextract_cli.core.vcf_input import is_gvcf
from wgsextract_cli.core.vcf_reference import identify_vcf_reference

_MAX_UNINDEXED_SCAN_BYTES = (
    16 * 1024 * 1024
)  # 16 MiB cap so unindexed info stays instant
_VCF_FORMAT_RE = re.compile(r"^##fileformat=(.+)$")
_SOURCE_RE = re.compile(r"^##source=(.+)$")
_GATK_RE = re.compile(r"^##GATKCommandLine=<ID=([^,>]+)")
_BCFTOOLS_RE = re.compile(r"^##bcftools_([a-zA-Z0-9_]+)Version=([^\s;+]+)")


def _index_kind(vcf_path: Path) -> str | None:
    for suffix in (".tbi", ".csi"):
        if Path(str(vcf_path) + suffix).is_file():
            return suffix
    return None


def _parse_header_metadata(header: str) -> dict[str, Any]:
    fileformat = ""
    sources: list[str] = []
    samples: list[str] = []
    for line in header.splitlines():
        if line.startswith("#CHROM\t"):
            cols = line.split("\t")
            if len(cols) > 9:
                samples = cols[9:]
            continue
        if not fileformat and (m := _VCF_FORMAT_RE.match(line)):
            fileformat = m.group(1).strip()
        if m := _SOURCE_RE.match(line):
            sources.append(m.group(1).strip())
        elif m := _GATK_RE.match(line):
            sources.append(f"GATK {m.group(1).strip()}")
        elif line.startswith("##DeepVariant_version="):
            sources.append(f"DeepVariant {line.split('=', 1)[1].strip()}")
        elif line.startswith("##DRAGENCommandLine=<"):
            sources.append("DRAGEN")
        elif line.startswith("##DRAGEN_version="):
            sources.append(f"DRAGEN {line.split('=', 1)[1].strip()}")
        elif is_clair3_header_line(line):
            sources.append("Clair3")
        elif m := _BCFTOOLS_RE.match(line):
            sources.append(f"bcftools {m.group(1)} {m.group(2)}")
    unique_sources = list(dict.fromkeys(sources))
    return {
        "fileformat": fileformat or "VCF",
        "sources": unique_sources,
        "samples": samples,
    }


def _indexed_counts(
    vcf_path: str,
) -> tuple[int | None, dict[str, int], list[str], ProbeError | None]:
    """Read counts and contig names independently; older indexes omit counts."""
    bcftools = get_tool_path("bcftools") or "bcftools"
    failure = None
    try:
        with checking("record counts", vcf_path):
            stats = run_command(
                [bcftools, "index", "-s", vcf_path], capture_output=True
            )
        per_chrom: dict[str, int] = {}
        for line in stats.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[2].isdigit():
                per_chrom[parts[0]] = int(parts[2])
        if per_chrom:
            return sum(per_chrom.values()), per_chrom, list(per_chrom), None
    except ProbeError as error:
        failure = error

    # On old .tbi files -s fails and -n can report zero despite records.
    total = ""
    try:
        with checking("record counts", vcf_path):
            total = run_command(
                [bcftools, "index", "-n", vcf_path], capture_output=True
            ).stdout.strip()
        if total.isdigit() and (not failure or int(total)):
            return int(total), {}, [], None
    except ProbeError as error:
        failure = failure or error

    chroms: list[str] = []
    if tabix := get_tool_path("tabix"):
        try:
            with checking("indexed contigs", vcf_path):
                result = run_command([tabix, "-l", vcf_path], capture_output=True)
            chroms = [
                line.strip() for line in result.stdout.splitlines() if line.strip()
            ]
        except ProbeError as error:
            failure = failure or error
    if chroms and total == "0":
        return None, {}, chroms, None
    return None, {}, chroms, failure


def _unindexed_counts(vcf_path: Path) -> tuple[int | None, dict[str, int], list[str]]:
    """Fast exact count for small unindexed VCFs; avoids slow full scans of huge files."""
    if (
        vcf_path.suffix.lower() == ".bcf"
        or vcf_path.stat().st_size > _MAX_UNINDEXED_SCAN_BYTES
    ):
        return None, {}, []
    per_chrom: dict[str, int] = {}
    total = 0
    try:
        opener = gzip.open if vcf_path.suffix.lower() in (".gz", ".bgz") else open
        with opener(vcf_path, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip() or line.startswith("#"):
                    continue
                chrom = line.split("\t", 1)[0]
                per_chrom[chrom] = per_chrom.get(chrom, 0) + 1
                total += 1
        return total, per_chrom, list(per_chrom.keys())
    except (OSError, EOFError):
        return None, {}, []


def _content_summary(chroms: list[str]) -> str:
    if not chroms:
        return "Unknown"
    canonical = []
    for c in chroms:
        clean = strip_chr_prefix(c, ignore_case=True)
        clean = "M" if clean.upper() in ("M", "MT") else clean.upper()
        canonical.append(clean)
    present = set(canonical)
    buckets = []
    if any(k.isdigit() for k in present):
        buckets.append("Auto")
    if "X" in present:
        buckets.append("X")
    if "Y" in present:
        buckets.append("Y")
    if "M" in present:
        buckets.append("Mito")
    if any(not k.isdigit() and k not in {"X", "Y", "M"} for k in present):
        buckets.append("Other")
    return ", ".join(buckets) if buckets else "Unknown"


def _render_vcf_info(data: dict[str, Any]) -> str:
    kind = (
        "gVCF: variant calls and reference (no-variant) blocks"
        if data.get("is_gvcf")
        else "VCF: variant calls only"
    )
    lines = [
        f"{'File':<28}{data['filename']}",
        f"{'File Type':<28}{kind}",
        f"{'Reference Genome':<28}{data['reference_model']}",
    ]
    if data.get("md5_signature"):
        lines.append(f"{'MD5 Signature':<28}{data['md5_signature']}")
    samples = data.get("samples") or []
    if samples:
        preview = ", ".join(samples[:8]) + (
            f" (+{len(samples) - 8} more)" if len(samples) > 8 else ""
        )
        lines.append(f"{'Samples':<28}{len(samples)} ({preview})")
    elif "sample_count" in data and data["sample_count"] is None:
        lines.append(f"{'Samples':<28}Unknown")
    else:
        lines.append(f"{'Samples':<28}0 (sites-only)")
    if data.get("records") is not None:
        n_chroms = len(data.get("chromosomes") or {})
        chrom_note = (
            f" across {n_chroms:,} contig{'s' if n_chroms != 1 else ''}"
            if n_chroms
            else ""
        )
        lines.append(f"{'Variant Records':<28}{data['records']:,}{chrom_note}")
    elif data.get("counts_unknown"):
        lines.append(f"{'Variant Records':<28}Unknown")
    elif data.get("indexed"):
        lines.append(
            f"{'Variant Records':<28}Counts not stored in {data['index']} index "
            "(re-index with tabix/bcftools or run VCF Stats)"
        )
    else:
        lines.append(
            f"{'Variant Records':<28}Unindexed (index with tabix or run VCF Stats for exact count)"
        )
    if data.get("file_content") and data["file_content"] != "Unknown":
        lines.append(f"{'File Content':<28}{data['file_content']}")
    if data.get("sources"):
        lines.append(f"{'Caller / Source':<28}{', '.join(data['sources'][:4])}")
    origin = data.get("file_origin") or {}
    if origin.get("lab"):
        lab_note = " (from filename)" if origin.get("lab_source") == "filename" else ""
        lines.append(f"{'Lab / Center':<28}{origin['lab']}{lab_note}")
    if data.get("imputed_by"):
        lines.append(f"{'Imputed By':<28}{data['imputed_by']}")
    idx_label = f"Indexed ({data['index']})" if data.get("index") else "Unindexed"
    lines.append(f"{'File Stats':<28}{idx_label}, {data['size']}")
    fmt = data["fileformat"]
    if data.get("is_gvcf"):
        fmt = f"{fmt} (gVCF)"
    if data.get("container_format") and data["container_format"] != "Unknown":
        fmt = f"{fmt}; {data['container_format']}"
    lines.append(f"{'File Format':<28}{fmt}")
    return "\n".join(lines)


def run_vcf_info(params: InspectParams) -> None:
    input_file = os.fspath(params.input)
    verify_paths_exist({"--input": input_file})
    verify_dependencies(["bcftools"])
    log_dependency_info(["bcftools"])

    path = Path(absolute_path(input_file))
    current_result().add_input(str(path), "input")

    ref_arg = os.fspath(params.ref) if params.ref else None
    user_fasta = ref_arg if ref_arg and is_fasta_path(ref_arg) else None
    ref_lib = resolve_reference_library(ref_arg if ref_arg and not user_fasta else None)

    try:
        with checking("the VCF header", path):
            header = run_command(
                ["bcftools", "view", "-h", str(path)], capture_output=True
            ).stdout
    except ProbeError as error:
        from wgsextract_cli.core.alignment.metadata import vcf_detection_header

        header = vcf_detection_header(str(path), "")
        if not header:
            error.warn()

    detection = identify_vcf_reference(
        path,
        ref_lib_dir=ref_lib,
        reference_fasta=user_fasta,
        header=header,
        allow_body_sampling=True,
    )
    if detection.build:
        sample_workspace.record(
            "build",
            str(path),
            detection.build,
            method=detection.evidence or "vcf inspection",
            confidence="high" if detection.evidence.startswith("header") else "medium",
        )

    resolved_ref = user_fasta
    if not resolved_ref and detection.model and detection.model.fasta and ref_lib:
        candidate = Path(reference_genomes_dir(ref_lib)) / detection.model.fasta
        if candidate.is_file():
            resolved_ref = str(candidate)
    if resolved_ref and Path(resolved_ref).is_file():
        current_result().set_reference(resolved_ref, detection.build)

    meta = _parse_header_metadata(header)
    index_suffix = _index_kind(path)
    failure = None
    if index_suffix:
        records, per_chrom, present_chroms, failure = _indexed_counts(str(path))
        if failure:
            failure.warn()
    else:
        records, per_chrom, present_chroms = _unindexed_counts(path)
    size_bytes = path.stat().st_size
    container_format = get_file_version(str(path))

    imputed = imputation_info(header.splitlines())
    imputed_by = None
    if imputed is not None:
        imputed_by = imputed.get("Tool", "unknown")
        warn(
            "imputed_vcf",
            f"{path.name} is {describe_imputation(imputed)}: its genotypes are "
            "predicted from a reference panel, not read from this sample's DNA, "
            "and rare variants in it are unreliable.",
            tool=imputed.get("Tool"),
            panel=imputed.get("Panel"),
        )

    data: dict[str, Any] = {
        "filename": path.name,
        "reference_model": detection.describe(),
        "reference_build": detection.major_build,
        "reference_build_key": detection.build,
        "reference_evidence": detection.evidence,
        "md5_signature": detection.signature,
        "naming": detection.naming,
        "samples": meta["samples"],
        "sample_count": len(meta["samples"]) if header else None,
        "records": records,
        "chromosomes": per_chrom,
        "present_contigs": present_chroms,
        "file_content": _content_summary(present_chroms),
        "sources": meta["sources"],
        "file_origin": extract_vcf_origin(
            header,
            filename=path,
            sources=meta["sources"],
            reference=detection.describe(),
            build=detection.major_build,
            samples=meta["samples"],
        ),
        "fileformat": meta["fileformat"],
        # Decided as the other gVCF-aware commands do: header, then records.
        "is_gvcf": is_gvcf(str(path), header),
        "container_format": container_format,
        "index": index_suffix,
        "indexed": index_suffix is not None,
        "size_bytes": size_bytes,
        "size": format_bytes(size_bytes),
        "imputed_by": imputed_by,
    }

    if failure:
        data["counts_unknown"] = True
    result = current_result()
    result.set_details(data)
    result.add_metrics(
        reference_model=data["reference_model"],
        major_build=data["reference_build"],
        samples=data["sample_count"],
        records=data["records"],
        indexed=data["indexed"],
        is_gvcf=data["is_gvcf"],
        size_bytes=size_bytes,
    )
    human_output(_render_vcf_info(data))
