"""Review and launch a catalog transfer without exposing generic network dispatch."""

import re
from typing import Any

from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.ref_library.assets import configured_reference_library

from . import job_paths
from .job_rerun_plan import public_download_plan
from .jobs import JobManager
from .operations import PathGuard, RequestError, find, params_from_json
from .transport import DownloadRerun, Job

PATH = "/v1/downloads"
_SELECTORS = {
    "reference": ("ref/library", "install"),
    "example": ("example-genome/download", "example_ids"),
}
_KEYS = {"kind", "id"}
_APPROVAL = {"plan", "network", "allow_large_download"}


def review_or_launch(
    manager: JobManager, guard: PathGuard, body: object, job_id: str | None
) -> tuple[int, DownloadRerun | Job]:
    if not isinstance(body, dict) or set(body) not in (_KEYS, _KEYS | _APPROVAL):
        raise _usage()
    kind, identifier = body["kind"], body["id"]
    if (
        not isinstance(kind, str)
        or kind not in _SELECTORS
        or not isinstance(identifier, str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", identifier)
        or identifier.isdigit()
    ):
        raise _usage()
    op_name, field = _SELECTORS[kind]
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
        manager.check_job_id(job_id)
        effective = max(manager.network or mode, mode, key=NETWORK_MODES.index)
        if effective == "off" or (
            effective == "low" and not body["allow_large_download"]
        ):
            raise RequestError(
                403, "download_network_blocked", "Network policy blocks this download."
            )

    # Match the inventory worker's fresh settings without changing listener policy.
    with scoped_config(manager.config_path):
        selection = {field: [identifier] if kind == "example" else identifier}
        if kind == "reference":
            selection["ref"] = configured_reference_library(settings)
        values = job_paths.submission_values(
            op,
            {
                **selection,
                "network": mode,
                "allow_large_download": not review and body["allow_large_download"],
            },
            allowed=manager.allowed,
            network=manager.network,
            allow_large_download=False,
            rerun=False,
            default_outdir=manager.default_outdir,
        )
        plan = public_download_plan(params_from_json(op, values), guard)
        if review:
            return 200, plan
        if plan["plan"] != body["plan"]:
            raise RequestError(
                409, "download_plan_changed", "Review the download again."
            )
        return 202, manager.submit(
            op, values, job_id=job_id, approved_download_plan=plan["plan"]
        ).view()


def _usage() -> RequestError:
    return RequestError(400, "usage", "Select one catalog reference or public example.")


def openapi_path(
    plan: dict[str, Any], job: dict[str, Any], errors: dict[str, Any]
) -> dict[str, Any]:
    selector = {
        "kind": {"enum": list(_SELECTORS)},
        "id": {"type": "string", "description": "Catalog genome code or example ID."},
    }

    def schema(properties: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }

    return {
        "post": {
            "operationId": "public_download",
            "summary": "Review or start a single catalog download",
            "description": "Review first without network access. To launch, send the same selector, "
            "the reviewed plan, your current network mode and explicit Low-mode approval. "
            "No custom URLs, output paths or replacement options.",
            "parameters": [
                {
                    "name": "X-WGSE-Job-ID",
                    "in": "header",
                    "description": "UUIDv4 required only when launching.",
                    "schema": {"type": "string", "format": "uuid"},
                }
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
