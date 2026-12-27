"""One eligibility rule for CLI, API and server Y-DNA operations."""

import stat
from pathlib import Path
from typing import NamedTuple, cast

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import header_samples, read_header
from wgsextract_cli.core.errors import CodedError, ErrorCode
from wgsextract_cli.core.input_kinds import detect_input_kind
from wgsextract_cli.core.paths import is_cloud_offline, is_reparse_link
from wgsextract_cli.core.quick_sex import (
    MULTISAMPLE_REASON,
    SexEvidence,
    combine_sex,
    file_sex,
)
from wgsextract_cli.core.raw.reader import is_cfasta_path
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.sample_context import recording_paused
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_workspace import SampleWorkspace, workspace_for
from wgsextract_cli.core.sample_workspace_format import read_workspace
from wgsextract_cli.core.variant_files import calculate_bam_md5, is_vcf_path
from wgsextract_cli.core.vcf_samples import vcf_sample_index
from wgsextract_cli.policy import y_dna_sex_gate_policy

_Y_SEX_GATE = y_dna_sex_gate_policy()
Y_LINEAGE_COMMANDS = frozenset(_Y_SEX_GATE.block_unless_forced_commands)
MAX_INHERITED_WORKSPACE_BYTES = 1 << 20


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
            None
            if (is_vcf_path(path) or is_cfasta_path(path))
            else calculate_bam_md5(path),
            skip_full_search=True,
            input_path=path,
            verify_download=False,
        )


def inherited_lineage_workspace(
    path: Path,
) -> tuple[SampleWorkspace, WorkspaceState] | None:
    """Find a bounded, allowed ancestor document for a nested input."""
    for folder in path.absolute().parents[1:]:
        if not read_scope.may_follow(folder):
            break
        workspace = SampleWorkspace(folder)
        if not read_scope.may_follow(workspace.path):
            continue
        try:
            info = workspace.path.lstat()
        except OSError:
            continue
        if (
            stat.S_ISREG(info.st_mode)
            and not is_reparse_link(info)
            and not is_cloud_offline(info)
        ):
            doc = (
                read_workspace(workspace.path, max_bytes=MAX_INHERITED_WORKSPACE_BYTES)
                if info.st_size <= MAX_INHERITED_WORKSPACE_BYTES
                else WorkspaceState({})
            )
            return workspace, doc
    return None


def recorded_y_evidence(
    workspace: SampleWorkspace, doc: WorkspaceState | None = None
) -> dict[str, SexEvidence]:
    """Validate recorded peer facts once; callers can reuse the result."""
    return {
        fact.file: SexEvidence.from_fact(effective)
        for fact in workspace.detected_facts("sex", doc=doc)
        if fact.file is not None
        and (
            effective := workspace.fact("sex", workspace.file_path(fact.file), doc=doc)
        )
    }


def workspace_y_evidence(
    path: Path,
    evidence: SexEvidence,
    workspace: SampleWorkspace | None,
    *,
    doc: WorkspaceState | None = None,
    peers: dict[str, SexEvidence] | None = None,
) -> SexEvidence:
    """Combine only current, recorded corroboration within one genome workspace."""
    if (
        evidence.declared
        or evidence.method == MULTISAMPLE_REASON
        or not workspace
        or not read_scope.may_follow(workspace.path)
        or not workspace.is_genome_folder
    ):
        return evidence
    facts = peers if peers is not None else recorded_y_evidence(workspace, doc)
    key = workspace.key(path)
    return combine_sex(
        [evidence, *(fact for name, fact in facts.items() if name != key)]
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
    doc = None
    if not workspace and (inherited := inherited_lineage_workspace(path)):
        workspace, doc = inherited
    evidence, _ = file_sex(
        path,
        ref=ref,
        raw=detect_input_kind(path) == "microarray",
        workspace=workspace,
        record=record,
        outdir=outdir,
        full_alignment=full_alignment,
        doc=doc,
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
    evidence = workspace_y_evidence(path, evidence, workspace, doc=doc)
    if not evidence.supported:
        return YLineageDiagnostic(
            _Y_SEX_GATE.unknown_warning_code,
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
            _Y_SEX_GATE.forced_warning_code,
            f"{message} Continuing because --force was set.",
        )
    return YLineageDiagnostic(_Y_SEX_GATE.block_code, message, True)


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
        raise CodedError(cast(ErrorCode, _Y_SEX_GATE.block_code), diagnostic.message)
    warn(diagnostic.code, diagnostic.message)
