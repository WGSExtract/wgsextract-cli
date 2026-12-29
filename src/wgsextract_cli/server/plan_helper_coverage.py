"""Coverage source verification and pinned band parsing for ``plan_helper``."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.result_files import (
    _FINGERPRINT_BLOCK,
    FINGERPRINT_PREFIX,
    FULL_FINGERPRINT_LIMIT,
)

from . import coverage_results, library_lineage, online_only_approval, queries
from .path_guard import RequestError
from .transport import CoverageOutcome
from .transport import Job as JobView

if TYPE_CHECKING:
    from .plan_helper import PreflightContext


def _stream_fingerprint(
    stream: BinaryIO, path: Path, expected: queries.ArtifactIdentity
) -> str:
    size = expected.size
    digest = hashlib.sha256(b"wgse-fp1\0" + str(size).encode() + b"\0")
    if size <= FULL_FINGERPRINT_LIMIT:
        stream.seek(0)
        data = stream.read(size + 1)
        if len(data) != size:
            raise RequestError(
                409, "file_changed", "The saved file changed after this job finished."
            )
        digest.update(data)
    else:
        for offset in (
            0,
            (size - _FINGERPRINT_BLOCK) // 2,
            size - _FINGERPRINT_BLOCK,
        ):
            stream.seek(offset)
            block = stream.read(_FINGERPRINT_BLOCK)
            if len(block) != _FINGERPRINT_BLOCK:
                raise RequestError(
                    409,
                    "file_changed",
                    "The saved file changed after this job finished.",
                )
            digest.update(block)
    queries._verify_opened_identity(stream, path, expected)
    return FINGERPRINT_PREFIX + digest.hexdigest()


def _pinned_bands(
    candidate: Mapping[str, object],
    allowed: list[str],
    bins_identity: queries.ArtifactIdentity,
    region: str | None,
) -> dict[str, Any] | None:
    raw_path = candidate.get("canonical_path") or candidate.get("path")
    digest = candidate.get("fingerprint")
    if (
        not isinstance(raw_path, str)
        or not isinstance(digest, str)
        or not 0 < bins_identity.size <= coverage_results._MAX_BANDS_BYTES
    ):
        return None
    target_path = Path(os.path.normpath(os.path.expanduser(raw_path)))
    try:
        with queries.open_pinned_artifact(raw_path, allowed, bins_identity) as stream:
            content = stream.read(coverage_results._MAX_BANDS_BYTES + 1)
            if len(content) != bins_identity.size:
                return None
            queries._verify_opened_identity(stream, target_path, bins_identity)
    except RequestError:
        return None
    computed = hashlib.sha256(
        f"wgse-fp1\0{bins_identity.size}\0".encode() + content
    ).hexdigest()
    if digest != f"wgse-fp1:{computed}":
        return None
    parsed = coverage_results.parse_bands_bytes(content, region)
    return dict(parsed) if parsed is not None else None


def handle_job_coverage(
    req: Mapping[str, Any],
    ctx: PreflightContext,
    *,
    object_field: Callable[[Mapping[str, Any], str], dict[str, Any]],
    parse_expected_identity: Callable[[object], queries.ArtifactIdentity | None],
) -> dict[str, Any]:
    raw_job = object_field(req, "job")
    if not raw_job:
        raise RequestError(400, "usage", "'job' must be a JSON object.")
    op_name = raw_job.get("op")
    if not isinstance(op_name, str) or op_name not in coverage_results.OPERATIONS:
        raise RequestError(
            404, "no_coverage_result", "This job did not calculate coverage."
        )
    if ctx.allowed is None:
        raise RequestError(
            403, "path_not_allowed", "The saved file is no longer accessible."
        )
    resolve = library_lineage.lineage_path_resolver(ctx.allowed)
    job = cast(JobView, raw_job)
    receipt = coverage_results.coverage_receipt(job, resolve)
    if receipt is None:
        raise RequestError(
            409,
            "coverage_source_unverified",
            "The alignment for this result could not be verified.",
        )
    source, summary = receipt
    expected = ctx.expected_identity
    if expected is None and req.get("expected_identity") is not None:
        expected = parse_expected_identity(req.get("expected_identity"))
    if expected is None:
        raise RequestError(
            400,
            "usage",
            "Missing expected_identity pin for coverage source verification.",
        )
    bins_identity = parse_expected_identity(req.get("bins_identity"))

    with without_dataless_materialization():
        source_path = Path(source.identity.path)
        try:
            with queries.open_pinned_artifact(
                source.identity.path, ctx.allowed, expected
            ) as stream:
                computed = _stream_fingerprint(stream, source_path, expected)
        except online_only_approval.OnlineOnlyRefused:
            raise
        except RequestError:
            raise RequestError(
                409,
                "coverage_source_unverified",
                "The alignment for this result could not be verified.",
            ) from None
        if computed != source.digest:
            raise RequestError(
                409,
                "coverage_source_unverified",
                "The alignment for this result could not be verified.",
            )

        outcome: CoverageOutcome = {"summary": summary}
        params = raw_job.get("params")
        params_map = params if isinstance(params, Mapping) else {}
        if (
            op_name == coverage_results.COVERAGE
            and params_map.get("quick") is not True
            and (params_map.get("bins") is True or params_map.get("with_bins") is True)
            and not params_map.get("by")
        ):
            result_obj = raw_job.get("result")
            outputs = (
                result_obj.get("outputs") if isinstance(result_obj, Mapping) else None
            )
            candidates = (
                [
                    row
                    for row in outputs
                    if isinstance(row, Mapping) and row.get("role") == "coverage_bins"
                ]
                if isinstance(outputs, list)
                else []
            )
            bands: dict[str, Any] | None = None
            if (
                len(candidates) == 1
                and candidates[0].get("kind") == "tsv"
                and (
                    not isinstance(candidates[0].get("artifact"), Mapping)
                    or cast(Mapping[str, Any], candidates[0]["artifact"]).get(
                        "retained"
                    )
                    is not False
                )
            ):
                if bins_identity is not None:
                    bands = _pinned_bands(
                        candidates[0], ctx.allowed, bins_identity, summary.get("region")
                    )
            if bands is not None:
                outcome["bands"] = cast(Any, bands)
            else:
                outcome["bands_unavailable"] = True
    return dict(outcome)
