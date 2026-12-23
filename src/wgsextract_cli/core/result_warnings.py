"""Structured command warnings and their per-command recording policy."""

import os
from dataclasses import dataclass, field
from typing import Annotated

from wgsextract_cli.core.docs_links import DOCUMENTED_WARNINGS, diagnostic_url
from wgsextract_cli.core.output_schema import Constraints
from wgsextract_cli.core.windows_native_paths import (
    WINDOWS_NATIVE_PATHS as WINDOWS_NATIVE_PATHS,
)

Scalar = str | int | float | bool | None
RESOURCE_REF_MISMATCH_EXCLUDED = "annotation_ref_mismatch_excluded"
CLOUD_SYNCED_STORAGE = "cloud_synced_storage"
NETWORK_STORAGE = "network_storage"


@dataclass
class ResultWarning:
    """A condition the user should know about; ``code`` is stable for machines."""

    code: Annotated[str, Constraints(pattern="^[a-z][a-z0-9_]*$")]
    message: str
    details: dict[str, Scalar] = field(default_factory=dict)
    doc_url: str | None = field(init=False, default=None, metadata={"omit_none": True})

    def __post_init__(self) -> None:
        if self.code in DOCUMENTED_WARNINGS:
            self.doc_url = diagnostic_url(self.code)


def _same_resource(a: dict[str, Scalar], b: dict[str, Scalar]) -> bool:
    left, right = a.get("resource_path"), b.get("resource_path")
    if isinstance(left, str) and isinstance(right, str):
        return os.path.normcase(left) == os.path.normcase(right)
    # Older analyze step results stored only the basename and counts.
    return bool(a.get("resource")) and all(
        a.get(key) == b.get(key) for key in ("resource", "count", "total")
    )


def add_warning(warnings: list[ResultWarning], warning: ResultWarning) -> bool:
    """Record a warning unless an advisory for that same condition is present."""
    if warning.code == WINDOWS_NATIVE_PATHS and any(
        w.code == warning.code
        and os.path.normcase(str(w.details.get("path")))
        == os.path.normcase(str(warning.details.get("path")))
        for w in warnings
    ):
        return False
    if (
        warning.code in {CLOUD_SYNCED_STORAGE, NETWORK_STORAGE, "probe_failed"}
        and warning in warnings
    ):
        return False
    if warning.code == RESOURCE_REF_MISMATCH_EXCLUDED and any(
        existing.code == warning.code
        and _same_resource(existing.details, warning.details)
        for existing in warnings
    ):
        return False
    warnings.append(warning)
    return True
