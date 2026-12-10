"""Outcome reporting for annotation steps in a VCF chain."""

import subprocess
from dataclasses import dataclass, field

from wgsextract_cli.core.artifacts import ended_as
from wgsextract_cli.core.results import current_result, warn


@dataclass
class AnnotationProgress:
    best_effort: bool
    applied: list[str] = field(default_factory=list)
    skipped: int = 0
    failed: int = 0

    def skip(self, ann: str, step: str, label: str, reason: str) -> None:
        self.skipped += 1
        warn(
            "annotation_skipped",
            f"{label} Skipping '{ann}': {reason}",
            annotation=ann,
            step=step,
            reason=reason,
        )

    def recover(self, ann: str, step: str, error: BaseException) -> bool:
        if not self.best_effort or ended_as(error) == "cancelled":
            return False
        self.failed += 1
        cause = error.__cause__
        stderr = (
            cause.stderr if isinstance(cause, subprocess.CalledProcessError) else None
        )
        warn(
            "annotation_failed",
            f"Skipping '{ann}' after an error: {error}",
            annotation=ann,
            step=step,
            reason=str(error),
            stderr=stderr.strip()[-2000:] if isinstance(stderr, str) else None,
        )
        return True

    def record(self) -> None:
        result = current_result()
        result.add_metrics(
            annotations_applied=",".join(self.applied),
            annotations_skipped=self.skipped,
        )
        if self.best_effort:
            result.add_metrics(annotations_failed=self.failed)
