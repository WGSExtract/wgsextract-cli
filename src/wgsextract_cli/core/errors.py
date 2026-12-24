"""Operation exceptions shared by the CLI and its implementations."""

from typing import Literal, NamedTuple, get_args

# These public codes also name the corresponding headings in docs/error-codes.md.
ErrorCode = Literal[
    "answers_unreadable",
    "assembly_mismatch",
    "conversion_changed",
    "conversion_mismatch",
    "delta_build_mismatch",
    "delta_command_mismatch",
    "delta_sample_mismatch",
    "fastq_archive_failed",
    "fastq_input_missing",
    "fastq_invalid_input",
    "fastq_invalid_output",
    "fastq_output_conflict",
    "fastq_publication_failed",
    "fastq_restore_failed",
    "index_mismatch",
    "index_missing",
    "index_stale",
    "manifest_unreadable",
    "no_y_chromosome",
    "output_not_writable",
    "panel_invalid",
    "public_data_missing",
    "reference_mismatch",
    "reference_missing",
    "roh_af_build_mismatch",
    "roh_af_build_unknown",
    "roh_af_index_failed",
    "roh_af_missing",
    "roh_af_tag_missing",
    "roh_af_unreadable",
    "roh_af_unsorted",
    "roh_gvcf",
    "roh_input_unreadable",
    "roh_no_gq",
    "roh_no_markers",
    "roh_regions_build_mismatch",
    "roh_regions_build_unknown",
    "roh_regions_missing",
    "roh_regions_unreadable",
    "sample_mismatch",
    "source_removal_failed",
    "unsupported_schema",
    "vep_cache_missing",
]
ERROR_CODES: frozenset[str] = frozenset(get_args(ErrorCode))
PUBLIC_DATA_MISSING: Literal["public_data_missing"] = "public_data_missing"
MISSING_PREREQUISITE_CODES: frozenset[str] = frozenset(
    {
        "reference_missing",
        "public_data_missing",
        "vep_cache_missing",
    }
)


class WGSExtractError(Exception):
    """Base exception for wgsextract-cli errors (exit code 1)."""


class ArtifactProblem(NamedTuple):
    path: str
    kind: str = ""
    sidecar: str | None = None


class CodedError(WGSExtractError):
    """An operation failure with a stable, machine-readable message code."""

    def __init__(
        self, code: ErrorCode, message: str, *, artifact: ArtifactProblem | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.artifact = artifact


class UsageError(WGSExtractError):
    """The command was invoked wrongly, e.g. a required option is missing (exit code 2)."""


class MissingDependencyError(WGSExtractError):
    """A required tool, reference genome, public data asset or environment is missing (exit code 3)."""


class ToolLaunchError(MissingDependencyError, OSError):
    """A clean dependency error that remains catchable as an OS failure."""


class DownloadRequired(MissingDependencyError, CodedError):
    """Public data is missing and this operation has no download consent (exit code 3)."""

    def __init__(self, message: str) -> None:
        CodedError.__init__(self, PUBLIC_DATA_MISSING, message)


class NetworkRestricted(UsageError):
    """An outbound operation was refused by the selected network mode."""
