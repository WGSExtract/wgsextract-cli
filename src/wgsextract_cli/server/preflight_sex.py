"""Bounded Y-lineage admission; the worker can still check deeper evidence."""

from pathlib import Path

from wgsextract_cli.api._params import Params
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import index_paths
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import is_vcf_path
from wgsextract_cli.core.y_lineage_gate import Y_LINEAGE_COMMANDS, y_lineage_diagnostic

from .request_paths import PathGuard
from .transport import Diagnostic


def sex_diagnostic(params: Params, guard: PathGuard) -> Diagnostic | None:
    if params.COMMAND not in Y_LINEAGE_COMMANDS:
        return None
    path = getattr(params, "input", None)
    if not isinstance(path, Path):
        return None
    suffix = path.suffix.casefold()
    if suffix in {".bam", ".cram"}:
        kind = suffix[1:]
    elif is_vcf_path(path):
        kind = "bcf" if suffix == ".bcf" else "vcf"
    else:
        return None
    with read_scope.limited_to(guard.allows):
        if not path.is_file() or is_cloud_offline_path(path):
            return None
        if any(is_cloud_offline_path(idx) for idx in index_paths(path, kind)):
            return None
        ref = getattr(params, "ref", None)
        if isinstance(ref, Path):
            if is_cloud_offline_path(ref):
                return None
            if (
                kind == "cram"
                and ref.is_file()
                and any(
                    is_cloud_offline_path(sidecar)
                    for sidecar in (Path(f"{ref}.fai"), Path(f"{ref}.gzi"))
                )
            ):
                return None
    with read_scope.limited_to(
        lambda candidate: (
            guard.allows(candidate) and not is_cloud_offline_path(candidate)
        )
    ):
        try:
            sex = y_lineage_diagnostic(
                path,
                ref=ref,
                outdir=getattr(params, "outdir", None),
                force=getattr(params, "force", False),
                sample=getattr(params, "sample", None),
                full_alignment=False,
            )
        except UsageError as error:
            return Diagnostic(
                code="sample_mismatch",
                field="sample",
                message=str(error),
                severity="error",
                path=str(path),
            )
    if sex is None:
        return None
    return Diagnostic(
        code=sex.code,
        field="input",
        message=sex.message,
        severity="error" if sex.blocked else "warning",
        path=str(path),
    )
