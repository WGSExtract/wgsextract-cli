"""One eligibility rule for CLI, API and server Y-DNA operations."""

from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import header_samples, read_header
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.quick_sex import MULTISAMPLE_REASON, combine_sex, file_sex
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.sample_context import recording_paused
from wgsextract_cli.core.sample_workspace import workspace_for
from wgsextract_cli.core.variant_files import calculate_bam_md5, is_vcf_path
from wgsextract_cli.core.vcf_samples import vcf_sample_index

Y_LINEAGE_COMMANDS = frozenset(
    {"lineage y-haplogroup", "lineage y-str", "lineage y-private"}
)


class YLineageDiagnostic(NamedTuple):
    code: str
    message: str
    blocked: bool = False


def resolve_y_lineage_reference(path: Path, ref: Path | None) -> ReferenceLibrary:
    """Resolve the same local FASTA for screening and analysis, without writing.

    The operation verifies any managed FASTA after the gate permits analysis.
    """
    with recording_paused():
        return ReferenceLibrary(
            ref,
            None if is_vcf_path(path) else calculate_bam_md5(path),
            skip_full_search=True,
            input_path=path,
            verify_download=False,
        )


def y_lineage_diagnostic(
    path: Path,
    *,
    ref: Path | None,
    force: bool,
    record: bool = False,
    outdir: Path | None = None,
    full_alignment: bool = True,
    sample: str | None = None,
) -> YLineageDiagnostic | None:
    # Preflight passes the user's reference option, which can be a library.
    # Execution passes the FASTA already resolved for the operation.
    if (
        path.suffix.lower() == ".cram"
        and ref is not None
        and read_scope.may_follow(path)
        and read_scope.may_follow(ref)
        and ref.is_dir()
    ):
        fasta = resolve_y_lineage_reference(path, ref).fasta
        ref = Path(fasta) if fasta else None
    workspace = workspace_for(path)
    evidence, _ = file_sex(
        path,
        ref=ref,
        workspace=workspace,
        record=record,
        outdir=outdir,
        full_alignment=full_alignment,
    )
    if (
        evidence.declared
        and sample is not None
        and is_vcf_path(path)
        and read_scope.may_follow(path)
    ):
        kind = "bcf" if path.suffix.casefold() == ".bcf" else "vcf"
        if header := read_header(path, kind):
            vcf_sample_index(header_samples(header, kind), sample, path=path)
    if (
        not evidence.declared
        and evidence.method != MULTISAMPLE_REASON
        and workspace
        and read_scope.may_follow(workspace.path)
        and workspace.is_genome_folder
    ):
        all_evidence = [evidence]
        for fact in workspace.detected_facts("sex"):
            if fact.file is None or fact.file == workspace.key(path):
                continue
            other, _ = file_sex(
                workspace.file_path(fact.file), workspace=workspace, record=False
            )
            all_evidence.append(other)
        evidence = combine_sex(all_evidence)
    if not evidence.supported:
        return YLineageDiagnostic(
            "y_sex_unknown",
            f"Sample sex is unknown ({evidence.method}). Continuing with Y-DNA analysis; "
            "a Y chromosome is required for a meaningful result.",
        )
    if evidence.value != "Female":
        return None
    source = "declared" if evidence.declared else f"from {evidence.method}"
    message = (
        f"No Y chromosome detected (female, {source}). "
        "Y-DNA haplogroups need a Y chromosome; use mtDNA instead."
    )
    if force:
        return YLineageDiagnostic(
            "y_sex_forced", f"{message} Continuing because --force was set."
        )
    return YLineageDiagnostic("no_y_chromosome", message, True)


def check_y_lineage(
    path: Path,
    *,
    ref: str | None,
    force: bool,
    outdir: Path | None,
    sample: str | None = None,
) -> None:
    diagnostic = y_lineage_diagnostic(
        path,
        ref=Path(ref) if ref else None,
        force=force,
        record=True,
        outdir=outdir,
        sample=sample,
    )
    if diagnostic is None:
        return
    if diagnostic.blocked:
        raise CodedError("no_y_chromosome", diagnostic.message)
    warn(diagnostic.code, diagnostic.message)
