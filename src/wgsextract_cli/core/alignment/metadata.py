import logging
import subprocess
from collections.abc import Iterator, Sequence
from os import PathLike, fspath
from pathlib import Path

from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
    reference_header_name,
)
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    read_fai_lengths,
    sequence_dictionary,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.utils import run_command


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


def _bcftools_vcf_header(path: str) -> str:
    from wgsextract_cli.core.dependencies import get_tool_path

    try:
        if bcftools := get_tool_path("bcftools"):
            result = run_command(
                [bcftools, "view", "-h", path], capture_output=True, check=False
            )
            if result.returncode == 0:
                return result.stdout
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError):
        logging.debug("Unable to read VCF header with bcftools.", exc_info=True)
    return ""


def get_bam_header(
    bam_path: PathInput, cram_opt: Sequence[str] | PathInput | None = None
) -> str:
    """Retrieve header using samtools view -H."""
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.variant_files import is_vcf_path

    bam_path = fspath(bam_path)
    is_cram = bam_path.lower().endswith(".cram")
    # Any .bgz here (sample.bgz, sample.gvcf.bgz) is a bgzipped VCF.
    is_vcf = is_vcf_path(bam_path) or bam_path.lower().endswith(".bgz")

    if is_vcf:
        return _bcftools_vcf_header(bam_path)

    samtools = get_tool_path("samtools")
    if samtools is None:
        return ""
    cmd = [samtools, "view", "-H"]

    if is_cram and cram_opt:
        cmd.extend(
            ["-T", fspath(cram_opt)]
            if isinstance(cram_opt, (str, PathLike))
            else cram_opt
        )

    cmd.append(bam_path)

    try:
        result = run_command(cmd, capture_output=True)
        return result.stdout
    except (
        OSError,
        subprocess.SubprocessError,
        RuntimeError,
        ValueError,
        TypeError,
    ) as e:
        # A CRAM header is readable without the reference; retry without -T.
        if is_cram and cram_opt:
            try:
                logging.debug(LOG_MESSAGES["util_header_retry"])
                result = run_command(
                    [samtools, "view", "-H", bam_path], capture_output=True
                )
                return result.stdout
            except (
                OSError,
                subprocess.SubprocessError,
                RuntimeError,
                ValueError,
                TypeError,
            ):
                logging.debug(
                    "Header fetch retry without CRAM reference failed.",
                    exc_info=True,
                )

        logging.error(LOG_MESSAGES["util_header_failed"].format(path=bam_path, error=e))
        return ""


def bam_header_with_sequences(path: PathInput, header: str | None) -> str | None:
    """Use HTSlib's binary reference list when BAM text lacks @SQ records."""
    if header and header_sequences(header):
        return header
    return get_bam_header(path) or header


def vcf_detection_header(vcf_path: str, header: str | None = None) -> str:
    """Prefer the on-disk text for assembly inference. Re-serializing a VCF
    with bcftools can drop nonstandard but informative assembly declarations."""
    from wgsextract_cli.core.artifact_facts import read_header
    from wgsextract_cli.core.variant_files import is_vcf_path

    path = Path(vcf_path)
    if (
        is_vcf_path(path, bcf=False) or path.suffix.lower() == ".bgz"
    ) and path.is_file():
        source = read_header(path, "vcf")
        if source and source.startswith("##fileformat=VCF"):
            return source
    return header if header is not None else _bcftools_vcf_header(vcf_path)


def get_vcf_build(vcf_path: str, *, header: str | None = None) -> str | None:
    """Resolve the VCF build from its header, falling back to body evidence."""
    try:
        header = vcf_detection_header(vcf_path, header)
        # The ##contig lengths identify the assembly whatever the file names
        # it (chm13, human_g1k_v37, ...); the text search is the fallback.
        detected = build_from_chr1_length(sequence_lengths(header)) or (
            vcf_metadata_build_hint(header)
        )
        if detected:
            return detected
        from wgsextract_cli.core.vcf_reference import identify_vcf_reference

        return identify_vcf_reference(vcf_path, header=header).build
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError):
        logging.debug("Unable to infer VCF build from header.", exc_info=True)
    return None


def vcf_metadata_build_hint(header: str) -> str | None:
    """A build named by VCF metadata, not established by contig lengths."""
    # Tool provenance lines contain command paths, not assembly evidence.
    metadata = "\n".join(
        reference_header_name(line.partition("=")[2])
        if line.lower().startswith("##reference=")
        else line
        for line in header.splitlines()
        if line.lower().startswith(("##reference=", "##assembly=", "##contig="))
    )
    return build_from_path(metadata)


def cram_encoded_with(fasta: PathInput, cram: PathInput) -> bool:
    """Whether a CRAM's @SQ names, lengths and (where recorded) M5 sequence
    checksums all match a FASTA, so samtools can decode the CRAM with it.

    Names and lengths come from the .fai first: the M5s, which samtools dict
    computes by reading the whole FASTA when it has no .dict, are compared only
    when those match and the CRAM records them."""
    reads = header_sequences(get_bam_header(fspath(cram)))
    if not reads:
        return False
    names = [(r.get("SN"), r.get("LN")) for r in reads]
    lengths = read_fai_lengths(fasta)
    if lengths and names != [(n, str(ln)) for n, ln in lengths.items()]:
        return False
    if lengths and not any(r.get("M5") for r in reads):
        return True
    ref = sequence_dictionary(fasta)
    if not ref or names != [(f.get("SN"), f.get("LN")) for f in ref]:
        return False
    return all(
        not r.get("M5") or r["M5"].lower() == f.get("M5", "").lower()
        for r, f in zip(reads, ref, strict=True)
    )
