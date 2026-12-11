"""Review and launch a catalog transfer without exposing generic network dispatch."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.ref_library.assets import configured_reference_library

from .analysis_downloads import REVIEWABLE_ANALYSIS_OPS, can_review
from .http_request import read_json_body
from .job_origin import ORIGIN_HEADER, submitted_origin
from .job_rerun_plan import public_download_plan
from .jobs import JobManager
from .operation_lookup import find
from .reference_resources import RESOURCE_INSTALLS
from .request_paths import PathGuard
from .request_validation import RequestError
from .transport import DownloadRerun, Job, JobOrigin

if TYPE_CHECKING:
    from .http_api import Handler

PATH = "/v1/downloads"
_SELECTORS = {
    "reference": ("ref/library", "install"),
    "example": ("example-genome/download", "example_ids"),
    "example-tag": ("example-genome/download", "tag"),
    "example-all": ("example-genome/download", "all"),
}
_EXAMPLE_OPTIONS = {"method", "aspera_key", "force"}
_ANALYSIS_NETWORK_KEYS = {"network", "download", "allow_large_download"}
_KEYS = {"kind", "id"}
_APPROVAL = {"plan", "network", "allow_large_download"}
_OP_PATTERN = re.compile(r"[a-z0-9-]+(?:/[a-z0-9-]+)*")


def serve_public_download(http: Handler) -> None:
    body = read_json_body(http)
    status, response = review_or_launch(
        http.server.manager,
        http.server.guard,
        body,
        http.headers.get("X-WGSE-Job-ID"),
        origin=analysis_origin(
            body,
            http.headers.get("X-WGSE-Origin"),
            local=http.server.loopback and bool(http.server.token),
        ),
    )
    http._send_json(status, response)


def review_or_launch(
    manager: JobManager,
    guard: PathGuard,
    body: object,
    job_id: str | None,
    *,
    origin: JobOrigin | None = None,
) -> tuple[int, DownloadRerun | Job]:
    if not isinstance(body, dict) or set(body) - {"options"} not in (
        _KEYS,
        _KEYS | _APPROVAL,
    ):
        raise _usage()
    kind, identifier = body["kind"], body["id"]
    if not isinstance(kind, str) or not isinstance(identifier, str):
        raise _usage()
    if kind == "analysis":
        if not _OP_PATTERN.fullmatch(identifier):
            raise _usage()
    elif (
        kind not in {*_SELECTORS, "resource"}
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", identifier)
        or identifier.isdigit()
    ):
        raise _usage()
    op_name, selection = _selection(kind, identifier, body.get("options", {}))
    op = find(op_name)
    review = "plan" not in body
    mode = "off" if review else body["network"]
    if not review:
        if (
            mode not in ("low", "full")
            or not isinstance(body["plan"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", body["plan"])
            or type(body["allow_large_download"]) is not bool
            or job_id is None
        ):
            raise _usage()

    reservation = (
        manager.reserve_job_id(job_id)
        if not review and job_id is not None
        else contextlib.nullcontext()
    )
    # Reserve the job ID before plan computation so recovery checks see it as
    # in-flight and duplicate submissions are refused; release on any error.
    with reservation:
        if not review:
            effective = max(manager.network or mode, mode, key=NETWORK_MODES.index)
            if effective == "off" or (
                effective == "low" and not body["allow_large_download"]
            ):
                raise RequestError(
                    403,
                    "download_network_blocked",
                    "Network policy blocks this download.",
                )

        # Match the inventory worker's fresh settings without changing listener policy.
        with scoped_config(manager.config_path):
            if kind == "reference" or (
                kind == "resource"
                and op_name.startswith("ref/")
                and identifier != "test-genome"
            ):
                _set_library_ref(selection, kind, guard)
            extra: dict[str, Any] = {
                "network": mode,
                "allow_large_download": not review and body["allow_large_download"],
            }
            if kind == "analysis":
                extra["download"] = not review
            with local_reads_only():
                submission = manager.prepare_submission(
                    op,
                    {**selection, **extra},
                    guard,
                    guided_job_id=(
                        job_id
                        if origin and origin["surface"] == "guided" and not review
                        else None
                    ),
                )
                # Consent for public downloads never approves online-only inputs.
                submission.require_approved(frozenset())
            if kind == "analysis" and not can_review(identifier, selection):
                raise RequestError(
                    409,
                    "analysis_download_unavailable",
                    "This operation does not support reviewed public data downloads.",
                )
            plan = public_download_plan(
                submission.params,
                guard,
                unavailable=(
                    _analysis_download_unavailable if kind == "analysis" else None
                ),
            )
            if review:
                return 200, plan
            if plan["plan"] != body["plan"]:
                raise RequestError(
                    409, "download_plan_changed", "Review the download again."
                )
            return 202, manager.submit_prepared(
                op,
                submission,
                job_id=job_id,
                approved_download_plan=plan["plan"],
                origin=origin if kind == "analysis" else None,
                reserved=True,
            ).view()


def analysis_origin(
    body: object, header: str | None, *, local: bool
) -> JobOrigin | None:
    """The submitted origin of a reviewed analysis run; other downloads have none."""
    if not isinstance(body, dict) or body.get("kind") != "analysis":
        return None
    op_id = body.get("id")
    return (
        submitted_origin(header, local=local, op=op_id)
        if isinstance(op_id, str)
        else None
    )


def _selection(
    kind: str, identifier: str, options: object
) -> tuple[str, dict[str, Any]]:
    if not isinstance(options, dict):
        raise _usage()
    if kind == "analysis":
        cleaned = {
            key: value
            for key, value in options.items()
            if key not in _ANALYSIS_NETWORK_KEYS
        }
        if identifier not in REVIEWABLE_ANALYSIS_OPS:
            raise RequestError(
                409,
                "analysis_download_unavailable",
                "This operation does not support reviewed public data downloads.",
            )
        return identifier, cleaned
    if kind == "resource":
        resource = RESOURCE_INSTALLS.get(identifier)
        if not resource:
            raise _usage()
        op, values, allowed = resource
        if set(options) - allowed:
            raise _usage()
        return op, {**values, **options}
    op, field = _SELECTORS[kind]
    if set(options) - (_EXAMPLE_OPTIONS if kind != "reference" else set()):
        raise _usage()
    if "aspera_key" in options and options.get("method") != "aspera":
        raise _usage()
    if kind == "example-all":
        if identifier != "all":
            raise _usage()
        return op, {**options, field: True}
    return op, {**options, field: identifier if kind == "reference" else [identifier]}


def _set_library_ref(selection: dict[str, Any], kind: str, guard: PathGuard) -> None:
    """Use a guarded explicit library folder for scoped resources, else config."""
    if kind == "resource" and "ref" in selection:
        ref_value = selection["ref"]
        if not isinstance(ref_value, str) or not ref_value:
            raise _usage()
        ref_path = Path(ref_value)
        guard.check_path("ref", ref_path)
        if ref_path.exists() and not ref_path.is_dir():
            raise _usage()
        return
    selection["ref"] = configured_reference_library(settings)


def _analysis_download_unavailable() -> RequestError:
    return RequestError(
        409,
        "analysis_download_unavailable",
        "Could not prepare a public download for these inputs. "
        "Check the selected options and try again.",
    )


def _usage() -> RequestError:
    return RequestError(
        400, "usage", "Select a catalog reference, public resource or example."
    )


def openapi_path(
    plan: dict[str, Any], job: dict[str, Any], errors: dict[str, Any]
) -> dict[str, Any]:
    selector = {
        "kind": {"enum": [*_SELECTORS, "resource", "analysis"]},
        "id": {
            "type": "string",
            "description": "Catalog genome code, public resource, analysis operation ID, example ID or tag (or 'all').",
        },
    }

    def schema(properties: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **properties,
                "options": {
                    "type": "object",
                    "description": "Optional build or VEP cache choices for a resource; operation parameters for an analysis run; method, aspera_key or force for examples.",
                },
            },
            "required": list(properties),
            "additionalProperties": False,
        }

    return {
        "post": {
            "operationId": "public_download",
            "summary": "Review or start a scoped catalog, public resource, or consented analysis download",
            "description": "Review first without network access. To launch, send the same selector, "
            "the reviewed plan, your current network mode and explicit Low-mode approval. "
            "No custom URLs or unguarded output paths. Example datasets may request replacement with force.",
            "parameters": [
                {
                    "name": "X-WGSE-Job-ID",
                    "in": "header",
                    "description": "UUIDv4 required only when launching.",
                    "schema": {"type": "string", "format": "uuid"},
                },
                ORIGIN_HEADER,
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "oneOf": [
                                schema(selector),
                                schema(
                                    {
                                        **selector,
                                        "plan": {
                                            "type": "string",
                                            "pattern": "^[a-f0-9]{64}$",
                                        },
                                        "network": {"enum": ["low", "full"]},
                                        "allow_large_download": {"type": "boolean"},
                                    }
                                ),
                            ],
                        }
                    }
                },
            },
            "responses": {"200": plan, "202": job, **errors},
        },
    }
