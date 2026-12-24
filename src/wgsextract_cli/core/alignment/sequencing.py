"""Shared, bounded platform detection for reads and alignments."""

import os
import re
import zlib
from pathlib import Path

from wgsextract_cli.core import sample_workspace
from wgsextract_cli.core.alignment.fastq_platform import (
    LONG_READ_MIN_MEDIAN,
    FastqSampleLimit,
    fastq_platform,
    fastq_sequencer,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_groups
from wgsextract_cli.core.constants import SEQUENCERS
from wgsextract_cli.core.file_probes import ProbeError, checking, optional_probe
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.remote_input import is_url, remote_file
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.sample_types import is_platform
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

_READ_GROUPS = "read-group PL tag"
_READ_NAME = "first read name pattern"

_PLATFORMS = {
    "ONT": "ont",
    "PACBIO": "pacbio",
    "ULTIMA": "ultima",
    "ILLUMINA": "illumina",
    "DNBSEQ": "dnbseq",
    "BGISEQ": "dnbseq",
}


def platform_from_metadata(
    header: str = "", qname: str | None = None, sequencer: str | None = None
) -> str | None:
    """Read groups take precedence; mixed platforms must not select one model."""
    platforms = read_group_platforms(header)
    if platforms:
        known = len(platforms) == 1 and platforms[0] in _PLATFORMS.values()
        return platforms[0] if known else None
    names = [sequencer] if sequencer else []
    if qname:
        names += [
            name
            for name, pattern in SEQUENCERS.items()
            if name != "Unknown" and re.search(pattern, qname)
        ]
    for name in names:
        if not name:
            continue
        if name.startswith("Oxford Nanopore"):
            return "ont"
        if name.startswith("PacBio"):
            return "pacbio"
        if name.startswith("Ultima"):
            return "ultima"
        if name.startswith("MGI"):
            return "dnbseq"
        if name.startswith(("Illumina", "Solexa")):
            return "illumina"
    return None


def read_group_platforms(header: str) -> list[str]:
    """The distinct platforms the read groups' PL tags name (DNBSEQ and BGISEQ
    are one), sorted; a PL this module doesn't know is kept, lower-cased."""
    return sorted(
        {
            _PLATFORMS.get(pl.upper(), pl.lower())
            for group in read_groups(header)
            if (pl := group.get("PL"))
        }
    )


def _header_platforms(path: str, reference: str | None) -> list[str]:
    """Read the header anew: a same-size reheader can preserve timestamps."""
    return read_group_platforms(get_bam_header(path, reference))


def mixed_platforms(
    reads: PathInput | None, reference: PathInput | None = None
) -> list[str]:
    """The platforms of a BAM/CRAM/SAM whose read groups name more than one
    (such as ONT and Illumina reads merged), else []."""
    if reads is None or not str(reads).lower().endswith((".bam", ".cram", ".sam")):
        return []
    if is_url(reads):
        path = os.fspath(reads)
        remote_file(path)
    else:
        if not Path(reads).is_file():
            return []
        path = str(Path(reads).resolve())
    platforms = _header_platforms(path, str(reference) if reference else None)
    return platforms if len(platforms) > 1 else []


def mixed_platforms_message(reads: PathInput, platforms: list[str]) -> str:
    """What a mixed-platform input is, for warnings and errors to build on."""
    return (
        f"{reads} mixes reads from several sequencing platforms "
        f"({', '.join(platforms)}) in its read groups"
    )


def refuse_mixed_platforms(
    reads: PathInput | None, reference: PathInput | None, choice: str
) -> None:
    """Refuse a mixed-platform input where the platform picks a model or preset
    that would silently degrade the other platform's reads; ``choice`` names
    the option that picks one explicitly."""
    if reads is not None and (platforms := mixed_platforms(reads, reference)):
        raise UsageError(
            f"{mixed_platforms_message(reads, platforms)}, and this command's defaults "
            f"depend on the platform. Pass {choice} to choose explicitly, or split "
            "the reads by read group (`samtools split`) and run each platform "
            "separately."
        )


def warn_mixed_platforms(
    reads: PathInput | None, reference: PathInput | None, consequence: str
) -> list[str]:
    """Warn (on the result manifest too) about a mixed-platform input where
    that is harmless, saying what this command does with it; returns its
    platforms, or [] when it isn't mixed."""
    if reads is None or not (
        platforms := optional_probe(mixed_platforms, reads, reference)
    ):
        return []
    warn(
        "mixed_platforms",
        f"{mixed_platforms_message(reads, platforms)}; {consequence}",
        platforms=",".join(platforms),
    )
    return platforms


def description_read_types(description: str) -> set[str]:
    """The PacBio READTYPEs a read group's DS names. It can hold several
    descriptions, joined when reads from several groups were realigned."""
    return set(re.findall(r"(?:^|[;\s])READTYPE=([^;\s]+)", description.upper()))


def pacbio_read_types(header: str) -> set[str]:
    """Every read group's PacBio READTYPE, or "UNKNOWN" for one without it
    (as pbmm2 writes)."""
    return {
        read_type
        for group in read_groups(header)
        for read_type in description_read_types(group.get("DS", "")) or {"UNKNOWN"}
    }


def pacbio_platform(header: str) -> str:
    """ "clr" when every read group is of subreads (READTYPE=SUBREAD), else
    "pacbio", which may be HiFi (pacbio_read_types tells)."""
    return "clr" if pacbio_read_types(header) == {"SUBREAD"} else "pacbio"


def input_platform(
    reads: PathInput | None,
    reference: PathInput | None = None,
    *,
    strict: bool = False,
    override: str | None = None,
) -> str | None:
    """The platform of a reads file: a run-specific ``override``, the workspace
    override or the recorded value
    in its sample workspace, else detected (and recorded) from the read groups
    or a bounded FASTQ sample. An override is still checked against that cheap
    detection, since it picks the aligner presets and calling models.

    With ``strict``, an undecodable CRAM read-name probe is an error rather than
    "unknown", so alignment never silently falls back to short-read defaults,
    and so is a BAM/CRAM whose read groups mix platforms or an ambiguous long
    FASTQ. Short FASTQs retain the previous platform policy.
    """
    if reads is None:
        return override
    strict = strict and not override
    if is_url(reads):
        if strict:
            refuse_mixed_platforms(reads, reference, "--platform")
        # Validate remote input even when the caller supplied a platform.
        remote_file(os.fspath(reads))
        return (
            override
            or _input_platform(
                os.fspath(reads),
                str(reference) if reference else None,
                strict=strict,
            )[0]
        )
    if not Path(reads).is_file():
        return override
    # With an override, an undecodable probe only skips the check of it
    fact = sample_workspace.known("platform", reads)
    strict = strict and (fact is None or fact.source != "override")
    if strict:
        refuse_mixed_platforms(reads, reference, "--platform")
    platform: str | None = sample_workspace.resolve(
        "platform", reads, lambda: _detect_platform(reads, reference, strict)
    )
    workspace = sample_workspace.workspace_for(reads)
    statistics = None
    if workspace and (detected := workspace.detected("platform", reads)):
        statistics = detected.statistics
        _platform_provenance(
            reads,
            str(detected.value) if detected.value != "Unknown" else None,
            detected.method,
            detected.confidence,
            detected.statistics,
        )
    selected = override or (platform if platform != "Unknown" else None)
    detections = current_result().provenance.params.get("platform_detection")
    evidence = detections.get(str(reads)) if isinstance(detections, dict) else None
    if isinstance(evidence, dict):
        evidence["effective_platform"] = selected
    if strict and selected is None:
        if statistics is None and not _is_alignment(str(reads)):
            try:
                statistics = fastq_platform(str(Path(reads).resolve())).statistics
            except (OSError, EOFError, ValueError, zlib.error):
                pass  # Full FASTQ validation reports damaged input.
        if statistics and statistics["median_length"] >= LONG_READ_MIN_MEDIAN:
            raise UsageError(
                "Ambiguous long-read FASTQ platform "
                f"(median {statistics['median_length']:g} bp). "
                "Pass --platform ont, --platform hifi or --platform clr; "
                "use --platform illumina for known short-read data. "
                "Refusing to choose short-read defaults silently."
            )
    return selected


def _is_alignment(path: str) -> bool:
    return path.lower().endswith((".bam", ".cram", ".sam"))


def record_platform_choice(reads: PathInput | None, platform: str) -> None:
    """Keep the final alignment policy separate from the observed platform."""
    detections = current_result().provenance.params.get("platform_detection")
    evidence = detections.get(str(reads)) if isinstance(detections, dict) else None
    if isinstance(evidence, dict):
        evidence["effective_platform"] = platform


def _platform_provenance(
    reads: PathInput,
    platform: str | None,
    method: str | None,
    confidence: str | None,
    statistics: dict[str, float] | None,
) -> None:
    params = current_result().provenance.params
    detections = params.get("platform_detection")
    if not isinstance(detections, dict):
        detections = {}
        params["platform_detection"] = detections
    detections[str(reads)] = {
        "platform": platform,
        "method": method,
        "confidence": confidence,
        "statistics": statistics,
    }


def _detect_platform(
    reads: PathInput, reference: PathInput | None, strict: bool
) -> tuple[str | None, str | None]:
    path = Path(reads)
    try:
        resolved = str(path.resolve(strict=True))
    except OSError:
        return None, None
    platform, method, statistics = _input_platform(
        resolved,
        str(reference) if reference else None,
        strict=strict,
    )
    confidence: sample_workspace.Confidence = (
        "low" if platform is None else "high" if method == _READ_GROUPS else "medium"
    )
    _platform_provenance(reads, platform, method, confidence, statistics)
    if (is_platform(platform) or statistics is not None) and method:
        sample_workspace.record(
            "platform",
            reads,
            platform if is_platform(platform) else "Unknown",
            method=method,
            confidence=confidence,
            statistics=statistics,
        )
    return platform, method


def _first_read_name(path: str, reference: str | None) -> str:
    """Read one record rather than caching a name by unreliable timestamps."""
    with checking("read names", path):
        result = run_command(
            [
                "samtools",
                "head",
                "-h",
                "0",
                "-n",
                "1",
                *(["--reference", reference] if reference else []),
                path,
            ],
            capture_output=True,
        )
    return result.stdout.split("\t", 1)[0].strip()


def _input_platform(
    path: str,
    reference: str | None,
    *,
    strict: bool = False,
) -> tuple[str | None, str | None, dict[str, float] | None]:
    """(platform, how it was found, statistics from a FASTQ sample)."""
    if path.lower().endswith((".bam", ".cram", ".sam")):
        try:
            platforms = _header_platforms(path, reference)
        except ProbeError as error:
            if strict:
                raise
            error.warn()
            platforms = []
        if platforms:
            known = len(platforms) == 1 and platforms[0] in _PLATFORMS.values()
            return platforms[0] if known else None, _READ_GROUPS, None
        try:
            qname = _first_read_name(path, reference)
        except ProbeError as error:
            if strict and path.lower().endswith(".cram"):
                raise WGSExtractError(
                    "Unable to probe CRAM read names for platform detection; "
                    "ONT cannot be excluded. Supply the original decoding FASTA "
                    "(--input-ref for realign); refusing to silently choose "
                    f"paired short-read defaults. {error}"
                ) from error
            error.warn()
            return None, None, None
        return platform_from_metadata(qname=qname), _READ_NAME, None
    if Path(path).is_file():
        try:
            sequencer = fastq_sequencer(path)
        except (OSError, EOFError, ValueError, zlib.error):
            sequencer = None
        if platform := platform_from_metadata(sequencer=sequencer):
            return platform, _READ_NAME, None
        try:
            sample = fastq_platform(path)
        except FastqSampleLimit:
            if strict:
                raise UsageError(
                    "No complete FASTQ record fits the bounded platform sample. "
                    "Pass --platform ont, --platform hifi or --platform clr "
                    "(--platform illumina for known short reads)."
                ) from None
            return None, None, None
        except (OSError, EOFError, ValueError, zlib.error):
            return None, None, None
        return sample.platform, sample.method, sample.statistics
    return None, None, None
