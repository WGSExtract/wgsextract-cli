"""One eligibility rule for CLI, API and server Y-DNA operations."""

from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.quick_sex import MULTISAMPLE_REASON, combine_sex, file_sex
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.sample_workspace import workspace_for

Y_LINEAGE_COMMANDS = frozenset(
    {"lineage y-haplogroup", "lineage y-str", "lineage y-private"}
)


class YLineageDiagnostic(NamedTuple):
    code: str
    message: str
    blocked: bool = False


def y_lineage_diagnostic(
    path: Path, *, ref: Path | None, force: bool, record: bool = False
) -> YLineageDiagnostic | None:
    workspace = workspace_for(path)
    evidence, _ = file_sex(path, ref=ref, workspace=workspace, record=record)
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


def check_y_lineage(path: Path, *, ref: Path | None, force: bool) -> None:
    diagnostic = y_lineage_diagnostic(path, ref=ref, force=force, record=True)
    if diagnostic is None:
        return
    if diagnostic.blocked:
        raise CodedError("no_y_chromosome", diagnostic.message)
    warn(diagnostic.code, diagnostic.message)
