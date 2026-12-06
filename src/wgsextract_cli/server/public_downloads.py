"""Review and launch a catalog transfer without exposing generic network dispatch."""

import re
from typing import Any

from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.ref_library.assets import configured_reference_library

from .job_rerun_plan import public_download_plan
from .jobs import JobManager
from .operations import PathGuard, RequestError, find
from .reference_resources import RESOURCE_INSTALLS
from .transport import DownloadRerun, Job

PATH = "/v1/downloads"
_SELECTORS = {
    "reference": ("ref/library", "install"),
    "example": ("example-genome/download", "example_ids"),
    "example-tag": ("example-genome/download", "tag"),
    "example-all": ("example-genome/download", "all"),
}
_EXAMPLE_OPTIONS = {"method", "aspera_key", "force"}
_KEYS = {"kind", "id"}
_APPROVAL = {"plan", "network", "allow_large_download"}


def review_or_launch(
    manager: JobManager, guard: PathGuard, body: object, job_id: str | None
) -> tuple[int, DownloadRerun | Job]:
    if not isinstance(body, dict) or set(body) - {"options"} not in (
        _KEYS,
        _KEYS | _APPROVAL,
    ):
        raise _usage()
    kind, identifier = body["kind"], body["id"]
    if (
        not isinstance(kind, str)
        or kind not in {*_SELECTORS, "resource"}
        or not isinstance(identifier, str)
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
        if kind == "reference" or (
            kind == "resource"
            and op_name.startswith("ref/")
            and identifier != "test-genome"
        ):
            selection["ref"] = configured_reference_library(settings)
        submission = manager.prepare_submission(
            op,
            {
                **selection,
                "network": mode,
                "allow_large_download": not review and body["allow_large_download"],
            },
            guard,
        )
        plan = public_download_plan(submission.params, guard)
        if review:
            return 200, plan
        if plan["plan"] != body["plan"]:
            raise RequestError(
                409, "download_plan_changed", "Review the download again."
            )
        return 202, manager.submit(
            op,
            submission.values,
            guard=guard,
            job_id=job_id,
            approved_download_plan=plan["plan"],
        ).view()


def _selection(
    kind: str, identifier: str, options: object
) -> tuple[str, dict[str, Any]]:
    if not isinstance(options, dict):
        raise _usage()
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


def _usage() -> RequestError:
    return RequestError(
        400, "usage", "Select a catalog reference, public resource or example."
    )


def openapi_path(
    plan: dict[str, Any], job: dict[str, Any], errors: dict[str, Any]
) -> dict[str, Any]:
    selector = {
        "kind": {"enum": [*_SELECTORS, "resource"]},
        "id": {
            "type": "string",
            "description": "Catalog genome code, public resource, example ID or tag (or 'all').",
        },
    }

    def schema(properties: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **properties,
                "options": {
                    "type": "object",
                    "description": "Optional build or VEP cache choices for a resource; method, aspera_key or force for examples.",
                },
            },
            "required": list(properties),
            "additionalProperties": False,
        }

    return {
        "post": {
            "operationId": "public_download",
            "summary": "Review or start a scoped catalog or public resource download",
            "description": "Review first without network access. To launch, send the same selector, "
            "the reviewed plan, your current network mode and explicit Low-mode approval. "
            "No custom URLs or output paths. Example datasets may request replacement with force.",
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
