"""Reviewed public download preflight handler for ``plan_helper``."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from wgsextract_cli.api._params import Params
from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.ref_library.assets import configured_reference_library

from . import analysis_downloads, job_paths, job_rerun_plan, reference_resources
from .operation_specs import find_spec as find
from .path_guard import Operation, PathGuard, RequestError, params_from_json

if TYPE_CHECKING:
    from .plan_helper import PreflightContext

_PUBLIC_DOWNLOAD_SELECTORS = {
    "reference": ("ref/get", "genome"),
    "example": ("library/examples", "example_ids"),
    "example-tag": ("library/examples", "tag"),
    "example-all": ("library/examples", "all"),
}
_PUBLIC_DOWNLOAD_EXAMPLE_OPTIONS = {"method", "aspera_key", "force"}
_PUBLIC_DOWNLOAD_ANALYSIS_NETWORK_KEYS = {
    "network",
    "download",
    "allow_large_download",
}
_PUBLIC_DOWNLOAD_KEYS = {"kind", "id"}
_PUBLIC_DOWNLOAD_APPROVAL = {"plan", "network", "allow_large_download"}
_PUBLIC_DOWNLOAD_OP_PATTERN = re.compile(r"[a-z0-9-]+(?:/[a-z0-9-]+)*")
_PUBLIC_DOWNLOAD_ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_PUBLIC_DOWNLOAD_PLAN_PATTERN = re.compile(r"[0-9a-f]{64}")


class _SerializeSubmission(Protocol):
    def __call__(
        self,
        op: Operation,
        original: Params,
        sub: job_paths.Submission,
        ctx: PreflightContext,
        *,
        read_only: bool = False,
        guard: PathGuard | None = None,
        approved_download_plan: str | None = None,
        isolated_outdir: bool | None = None,
    ) -> dict[str, Any]: ...


def _public_download_usage() -> RequestError:
    return RequestError(
        400, "usage", "Select a catalog reference, public resource or example."
    )


def _analysis_download_unavailable() -> RequestError:
    return RequestError(
        409,
        "analysis_download_unavailable",
        "Could not prepare a public download for these inputs. "
        "Check the selected options and try again.",
    )


def _public_download_selection(
    kind: str, identifier: str, options: object
) -> tuple[str, dict[str, Any]]:
    if not isinstance(options, Mapping):
        raise _public_download_usage()
    opts = dict(options)
    if kind == "analysis":
        cleaned = {
            key: value
            for key, value in opts.items()
            if key not in _PUBLIC_DOWNLOAD_ANALYSIS_NETWORK_KEYS
        }
        if identifier not in analysis_downloads.REVIEWABLE_ANALYSIS_OPS:
            raise RequestError(
                409,
                "analysis_download_unavailable",
                "This operation does not support reviewed public data downloads.",
            )
        return identifier, cleaned
    if kind == "resource":
        resource = reference_resources.RESOURCE_INSTALLS.get(identifier)
        if not resource:
            raise _public_download_usage()
        op_name, values, allowed_opts = resource
        if set(opts) - allowed_opts:
            raise _public_download_usage()
        return op_name, {**values, **opts}
    op_name, field = _PUBLIC_DOWNLOAD_SELECTORS[kind]
    if set(opts) - (_PUBLIC_DOWNLOAD_EXAMPLE_OPTIONS if kind != "reference" else set()):
        raise _public_download_usage()
    if "aspera_key" in opts and opts.get("method") != "aspera":
        raise _public_download_usage()
    extra = {"download": True} if kind != "reference" else {}
    if kind == "example-all":
        if identifier != "all":
            raise _public_download_usage()
        return op_name, {**opts, **extra, field: True}
    return op_name, {
        **opts,
        **extra,
        field: identifier if kind == "reference" else [identifier],
    }


def _set_public_download_library_ref(
    selection: dict[str, Any], kind: str, guard: PathGuard
) -> None:
    if kind == "resource" and "ref" in selection:
        ref_value = selection["ref"]
        if not isinstance(ref_value, str) or not ref_value:
            raise _public_download_usage()
        ref_path = Path(ref_value)
        guard.check_path("ref", ref_path)
        if ref_path.exists() and not ref_path.is_dir():
            raise _public_download_usage()
        return
    selection["ref"] = configured_reference_library(settings)


def _enforce_analysis_download_use_type(params: Params, guard: PathGuard) -> None:
    """Enforce central use_type policy on selected analysis resources/scores/trees."""
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.api._specs.health import HealthPgsParams
    from wgsextract_cli.api._specs.lineage import LineageMtParams
    from wgsextract_cli.core import haplogrep_trees, online_only, pgs
    from wgsextract_cli.policy import (
        require_allowed_haplogrep_tree,
        require_allowed_pgs_license_text,
        require_allowed_pgs_score,
    )

    filled = with_config_defaults(params)
    if isinstance(filled, LineageMtParams):
        for tid in haplogrep_trees.selected_tree_ids(filled.tree):
            require_allowed_haplogrep_tree(tid)
        return
    if isinstance(filled, HealthPgsParams):
        from wgsextract_cli.commands.health.pgs import selected_pgs_ids

        if filled.scoring_file:
            if (
                guard.refusal(filled.scoring_file) is None
                and filled.scoring_file.is_file()
                and online_only.may_read(filled.scoring_file)
            ):
                scoring = pgs.ScoringFile(filled.scoring_file, filled.build)
                if score_id := scoring.metadata.get("pgs_id"):
                    require_allowed_pgs_score(score_id)
                if license_header := scoring.metadata.get("license"):
                    require_allowed_pgs_license_text(
                        license_header,
                        score_id=scoring.metadata.get("pgs_id")
                        or filled.scoring_file.name,
                    )
            return
        ids = selected_pgs_ids(filled, strict=False)
        catalog_dir = (filled.outdir or filled.input.parent) / "pgs_catalog"
        for pgs_id in ids:
            require_allowed_pgs_score(pgs_id)
            metadata = catalog_dir / f"{pgs_id}.json"
            if (
                guard.refusal(metadata) is None
                and metadata.is_file()
                and online_only.may_read(metadata)
            ):
                try:
                    info = json.loads(metadata.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(info, Mapping) and isinstance(info.get("license"), str):
                    require_allowed_pgs_license_text(
                        info["license"],
                        score_id=pgs_id,
                        license_url=f"{pgs.CATALOG_ORIGIN}/score/{pgs_id}/",
                    )


def handle_prepare_public_download(
    req: Mapping[str, Any],
    ctx: PreflightContext,
    guard: PathGuard | None,
    *,
    optional_str: Callable[[Mapping[str, Any], str], str | None],
    fail_closed_guard: Callable[[PreflightContext], PathGuard],
    check_destructive: Callable[[Params, PreflightContext], None],
    serialize_submission: _SerializeSubmission,
) -> dict[str, Any]:
    body = req.get("body")
    if not isinstance(body, Mapping) or set(body) - {"options"} not in (
        _PUBLIC_DOWNLOAD_KEYS,
        _PUBLIC_DOWNLOAD_KEYS | _PUBLIC_DOWNLOAD_APPROVAL,
    ):
        raise _public_download_usage()
    kind, identifier = body["kind"], body["id"]
    if not isinstance(kind, str) or not isinstance(identifier, str):
        raise _public_download_usage()
    if kind == "analysis":
        if not _PUBLIC_DOWNLOAD_OP_PATTERN.fullmatch(identifier):
            raise _public_download_usage()
    elif (
        kind not in {*_PUBLIC_DOWNLOAD_SELECTORS, "resource"}
        or not _PUBLIC_DOWNLOAD_ID_PATTERN.fullmatch(identifier)
        or identifier.isdigit()
    ):
        raise _public_download_usage()

    op_name, selection = _public_download_selection(
        kind, identifier, body.get("options", {})
    )
    op = find(op_name)
    review = "plan" not in body
    mode = "off" if review else body["network"]
    if not review:
        if (
            not isinstance(mode, str)
            or mode not in ("low", "full")
            or not isinstance(body["plan"], str)
            or not _PUBLIC_DOWNLOAD_PLAN_PATTERN.fullmatch(body["plan"])
            or type(body["allow_large_download"]) is not bool
        ):
            raise _public_download_usage()
        listener_net = ctx.network if ctx.network in NETWORK_MODES else None
        effective = max(listener_net or mode, mode, key=NETWORK_MODES.index)
        if effective == "off" or (
            effective == "low" and not body["allow_large_download"]
        ):
            raise RequestError(
                403,
                "download_network_blocked",
                "Network policy blocks this download.",
            )

    dl_guard = guard if guard is not None else fail_closed_guard(ctx)
    config_path = Path(ctx.config_path) if ctx.config_path else None
    workspace_dir = Path(ctx.workspace_dir) if ctx.workspace_dir else None
    with scoped_config(config_path, workspace_dir=workspace_dir):
        if kind == "resource":
            from wgsextract_cli.core.utils import UsageError
            from wgsextract_cli.policy import require_allowed_use_if_listed

            try:
                require_allowed_use_if_listed(identifier)
            except UsageError as error:
                raise RequestError(403, "use_type_disallowed", str(error)) from None
        if kind == "reference" or (
            kind == "resource"
            and (op_name.startswith("ref/") or op_name == "data/get")
            and identifier not in ("test-genome", "vep")
        ):
            _set_public_download_library_ref(selection, kind, dl_guard)
        allow_large = False if review else bool(body["allow_large_download"])
        extra: dict[str, Any] = {
            "network": mode,
            "allow_large_download": allow_large,
        }
        if kind == "analysis":
            extra["download"] = not review
        raw_values = {**selection, **extra}
        launch_job_id = optional_str(req, "job_id")
        with local_reads_only():
            original = params_from_json(op, raw_values)
            if guard is None:
                check_destructive(original, ctx)
            sub = job_paths.prepare_submission(
                op,
                raw_values,
                dl_guard,
                allowed=ctx.allowed,
                network=mode,
                allow_large_download=allow_large,
                rerun=False,
                default_outdir=ctx.default_outdir,
                allow_online_only=False,
                isolated_job_id=(
                    launch_job_id if not review and kind == "analysis" else None
                ),
            )
            if guard is None:
                check_destructive(sub.params, ctx)
            # Consent for public downloads never approves online-only inputs.
            sub.require_approved(frozenset())
            if kind == "analysis":
                from wgsextract_cli.core.utils import UsageError

                try:
                    _enforce_analysis_download_use_type(sub.params, dl_guard)
                except UsageError as error:
                    raise RequestError(403, "use_type_disallowed", str(error)) from None
        if kind == "analysis" and not analysis_downloads.can_review(
            identifier, selection
        ):
            raise RequestError(
                409,
                "analysis_download_unavailable",
                "This operation does not support reviewed public data downloads.",
            )
        plan = job_rerun_plan.public_download_plan(
            sub.params,
            dl_guard,
            unavailable=_analysis_download_unavailable if kind == "analysis" else None,
        )
        if review:
            return {"review": True, "plan": dict(plan)}
        if plan["plan"] != body["plan"]:
            raise RequestError(
                409, "download_plan_changed", "Review the download again."
            )
        return {
            "review": False,
            "plan": dict(plan),
            "submission": serialize_submission(
                op, original, sub, ctx, approved_download_plan=plan["plan"]
            ),
        }
