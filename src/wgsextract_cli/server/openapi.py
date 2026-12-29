"""OpenAPI 3.1 contract document for the WGS Extract HTTP/JSON API."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from wgsextract_cli import __version__
from wgsextract_cli.core.docs_links import SITE_BASE_URL
from wgsextract_cli.core.person_photo import ALLOWED_EXTENSIONS
from wgsextract_cli.core.photo_thumbnails import THUMBNAIL_SIZES

from . import online_only_approval, preflight
from .job_origin import ORIGIN_HEADER
from .operation_specs import spec_operations as operations
from .preflight_callers import CALLER_OPERATIONS
from .queries import QUERIES
from .transport import LIBRARY_VERSION_PATTERN
from .transport_schema import errors as _errors
from .transport_schema import response as _response
from .transport_schema import response_schemas

_JOB_ID: dict[str, Any] = {
    "name": "id",
    "in": "path",
    "required": True,
    "schema": {"type": "string"},
}
_DELETES = (
    " It can delete data it didn't make, so the server refuses it (403 "
    "destructive) unless started with `serve --allow-destructive`."
)

_LIBRARY_PATH = "/v1/library"
_BROWSE_PATH = "/v1/browse"
_REGISTER_PATH = "/v1/library/register"
_SUGGEST_PATH = "/v1/library/suggest"
_SCAN_PATH = "/v1/library/scan"
_IMPORT_PATH = "/v1/library/import"
_PERSON = "/v1/library/people"
_FILE = "/v1/library/files"
_PERSON_ID = "[a-f0-9]{32}(?:[a-f0-9]{32})?"
_FILE_ID = "[a-f0-9]{64}"
_SCAN_ID = "[a-f0-9]{32}"
_ALLOWED_UPLOAD_CONTENT_TYPES = frozenset(
    {"application/octet-stream", *ALLOWED_EXTENSIONS.values()}
)

_BATCH_PATH = "/v1/jobs/analysis-batch"
_BATCH_OPERATIONS = ("lineage/mt", "lineage/y", "microarray/make")
_BATCH_MAX_JOBS = 128

_DATA_DOWNLOADS_PATH = "/v1/data/downloads"
_REFERENCE_DOWNLOADS_PATH = "/v1/ref/downloads"

_MAX_WAIT_SECONDS = 600.0
_MAX_JOB_ID_LENGTH = 128
_MAX_HISTORY_REMOVE_IDS = 10000


def _boolean_query(name: str, description: str) -> dict[str, Any]:
    return {
        "name": name,
        "in": "query",
        "schema": {"type": "boolean"},
        "description": description,
    }


_REVIEW_DOWNLOAD = _boolean_query(
    "download", "Review public data for a failed or interrupted analysis."
)
_ALLOW_ONLINE_ONLY = _boolean_query(
    "allow_online_only",
    "Confirm downloading online-only cloud input files.",
)
_ONLINE_ONLY_DIGEST: dict[str, Any] = {
    "name": online_only_approval.QUERY,
    "in": "query",
    "schema": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "description": "With allow_online_only, the digest from the 409 "
    "file_online_only or reference_unconfirmed response or the estimate: the "
    "job runs only if its online-only files (online_only.files) and the "
    "folders or manifests that left its reference unconfirmed "
    "(online_only.references) are still exactly the ones that response named.",
}
_DETAIL = _boolean_query(
    "detail", "Include progress, error and output and warning counts."
)
_SOURCE: dict[str, Any] = {
    "name": "source",
    "in": "query",
    "schema": {"type": "string"},
    "description": "Absolute allowed source path. Return the latest compatible saved result per guided operation, without status or detail filters.",
}
_WAIT: dict[str, Any] = {
    "name": "wait",
    "in": "query",
    "description": "Wait up to this many seconds for the job to finish.",
    "schema": {"type": "number", "minimum": 0, "maximum": _MAX_WAIT_SECONDS},
}
_FULL = _boolean_query("full", "Include the params and the result's provenance.")
_CARD = _boolean_query(
    "card",
    "Write this job's result card (<name>.card.html), or not; "
    "without it, as `serve --card` or result_card says.",
)
_RESUME = _boolean_query(
    "resume", "Resume an interrupted workflow or an explicitly confirmed download."
)
_OFFLINE = _boolean_query(
    "offline",
    "Compatibility flag; dispatch is offline regardless of its value. "
    "Public downloads still require the separate approval exchange.",
)
_RERUN_REVIEW = _boolean_query(
    "review",
    "Review public data for a failed or interrupted analysis; excludes resume.",
)
# POST rerun flags accept only literal 0 and 1, unlike other boolean queries.
_RERUN_QUERY_FLAGS = [
    {**parameter, "schema": {"type": "string", "enum": ["0", "1"]}}
    for parameter in (_RESUME, _OFFLINE, _RERUN_REVIEW, _ALLOW_ONLINE_ONLY)
]
_PLAN_RESPONSE: dict[str, Any] = {
    "description": "Offline rerun or public download disclosure; no job is started.",
    "content": {
        "application/json": {
            "schema": {
                "anyOf": [
                    {"$ref": "#/components/schemas/OfflineRerun"},
                    {"$ref": "#/components/schemas/DownloadRerun"},
                ]
            }
        }
    },
}
_INPUTS_HEADER: dict[str, Any] = {
    "name": "X-WGSE-Job-Inputs",
    "in": "header",
    "description": "Set to 1 on authenticated loopback reads to include the job's recorded input paths.",
    "schema": {"type": "string", "enum": ["1"]},
}
_LIST_RESPONSE: dict[str, Any] = {
    "description": "The jobs (DetailedJobs with detail=1).",
    "content": {
        "application/json": {
            "schema": {
                "anyOf": [
                    {"$ref": "#/components/schemas/Jobs"},
                    {"$ref": "#/components/schemas/DetailedJobs"},
                ]
            }
        }
    },
}


def _selection_body(
    fields: dict[str, Any],
    required: list[str],
    **rules: object,
) -> dict[str, Any]:
    return {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "root": {"type": "string", "minLength": 1, "maxLength": 4096},
                        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                        **fields,
                    },
                    "required": ["root", "path", *required],
                    "additionalProperties": False,
                    **rules,
                },
            },
        },
    }


def _person_photo_openapi(
    pattern: str,
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    id_param = {
        "name": "id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": f"^{pattern}$"},
    }
    cache_param = {
        "name": "v",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
    }
    size_param = {
        "name": "size",
        "in": "query",
        "required": False,
        "schema": {"type": "integer", "enum": sorted(THUMBNAIL_SIZES)},
    }
    image_content = {
        media_type: {"schema": {"type": "string", "format": "binary"}}
        for media_type in sorted(set(ALLOWED_EXTENSIONS.values()))
    }
    upload_content = {
        media_type: {"schema": {"type": "string", "format": "binary"}}
        for media_type in sorted(_ALLOWED_UPLOAD_CONTENT_TYPES)
    }
    return {
        "get": {
            "operationId": "get_person_photo",
            "summary": "Read the detected photo for a person",
            "parameters": [id_param, cache_param, size_param],
            "responses": {
                "200": {
                    "description": "The detected image bytes",
                    "content": image_content,
                },
                "304": {"description": "Not Modified"},
                **errors(400, 401, 403, 404, 409, 503),
            },
        },
        "head": {
            "operationId": "head_person_photo",
            "summary": "Check cache validators and type of a person's photo",
            "parameters": [id_param, cache_param, size_param],
            "responses": {
                "200": {"description": "Photo metadata headers"},
                "304": {"description": "Not Modified"},
                **errors(400, 401, 403, 404, 409, 503),
            },
        },
        "post": {
            "operationId": "upload_person_photo",
            "summary": "Save an uploaded photo as person_photo.<ext> in the person's folder",
            "parameters": [id_param],
            "requestBody": {"required": True, "content": upload_content},
            "responses": {
                "200": response("The saved avatar metadata", "LibraryAvatarUpdate"),
                **errors(400, 401, 403, 404, 409, 411, 413, 415),
            },
        },
        "delete": {
            "operationId": "delete_person_photo",
            "summary": "Remove uploaded person_photo.* files from the person's folder",
            "parameters": [id_param],
            "responses": {
                "200": response(
                    "Removal status and any remaining detected avatar",
                    "LibraryAvatarRemoval",
                ),
                **errors(400, 401, 403, 404, 409),
            },
        },
    }


def _library_scan_openapi(
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    scan_id = {
        "name": "id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "pattern": f"^{_SCAN_ID}$"},
    }
    return {
        _SCAN_PATH: {
            "post": {
                "operationId": "scan_library_folder",
                "summary": "Scan a local folder into proposed people and file "
                "origins; a deep scan runs in the background",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/LibraryScanRequest"
                            }
                        }
                    },
                },
                "responses": {
                    "200": response(
                        "A quick scan's ID, proposed entries and file origins",
                        "LibraryQuickScan",
                    ),
                    "202": response("The deep scan started", "LibraryDeepScan"),
                    **errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
                },
            }
        },
        f"{_SCAN_PATH}/{{id}}": {
            "get": {
                "operationId": "get_library_deep_scan",
                "summary": "A deep folder scan's progress and, once done, its plan",
                "parameters": [scan_id],
                "responses": {
                    "200": response("The deep scan", "LibraryDeepScan"),
                    **errors(400, 401, 403, 404),
                },
            },
            "delete": {
                "operationId": "cancel_library_folder_scan",
                "summary": "Cancel a deep scan or discard a retained scan plan",
                "parameters": [scan_id],
                "responses": {
                    "200": response("The scan after cancellation", "LibraryDeepScan"),
                    **errors(400, 401, 403, 404),
                },
            },
        },
    }


def _library_paths(
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    comparison_id = {"type": "string", "format": "uuid"}
    library_version = {"type": "string", "pattern": LIBRARY_VERSION_PATTERN}
    json_errors = errors(400, 401, 403, 404, 409, 411, 413, 415, 503)

    def edit(
        operation: str,
        summary: str,
        payload: str,
        pattern: str | None = None,
        result_schema: str = "LibraryMutationResult",
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "operationId": operation,
            "summary": summary,
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{payload}"}
                    }
                },
            },
            "responses": {
                "200": response("The resulting library version", result_schema),
                **errors(400, 401, 403, 404, 409, 411, 413, 415),
            },
        }
        if pattern is not None:
            entry["parameters"] = [
                {
                    "name": "id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string", "pattern": f"^{pattern}$"},
                }
            ]
        return {"post": entry}

    return {
        _LIBRARY_PATH: {
            "get": {
                "operationId": "list_library",
                "parameters": [
                    {
                        "name": "include_unlisted",
                        "in": "query",
                        "description": "Include files hidden from the normal library (local server only).",
                        "schema": {"type": "string", "const": "1"},
                    }
                ],
                "responses": {
                    "200": response("The answer", "Library"),
                    **errors(400, 401, 403),
                },
            },
        },
        "/v1/disks": {
            "get": {
                "operationId": "list_disks",
                "responses": {"200": response("The answer", "LibraryDisks")},
            },
        },
        _BROWSE_PATH: {
            "get": {
                "operationId": "browse_library",
                "summary": "Browse explicit allowed roots and their genome files",
                "parameters": [
                    {"name": key, "in": "query", "schema": {"type": "string"}}
                    for key in ("root", "path")
                ],
                "responses": {
                    "200": response("Directories and genome files", "LibraryBrowse"),
                    **errors(400, 401, 403, 404, 503),
                },
            },
        },
        _REGISTER_PATH: {
            "post": {
                "operationId": "register_genome",
                "summary": "Assign an existing genome file without copying or moving it",
                "requestBody": _selection_body(
                    {
                        "person_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 4096,
                        },
                        "name": {"type": "string", "minLength": 1, "maxLength": 120},
                        "version": library_version,
                        "file_version": library_version,
                    },
                    ["version", "file_version"],
                    oneOf=[{"required": ["person_id"]}, {"required": ["name"]}],
                ),
                "responses": {
                    "200": response("The saved association", "LibraryRegistration"),
                    **json_errors,
                },
            },
        },
        _SUGGEST_PATH: {
            "post": {
                "operationId": "suggest_genome_person",
                "summary": "Compare sampled genotypes locally without assigning a person",
                "requestBody": _selection_body({"id": comparison_id}, ["id"]),
                "responses": {
                    "200": response("The comparison report", "LibrarySuggestion"),
                    **json_errors,
                },
            },
            "delete": {
                "operationId": "cancel_genome_comparison",
                "summary": "Cancel a local genome comparison by its client-generated UUID",
                "parameters": [
                    {
                        "name": "id",
                        "in": "query",
                        "required": True,
                        "schema": comparison_id,
                    }
                ],
                "responses": {
                    "200": {"description": "Cancellation accepted"},
                    **errors(400, 401, 403),
                },
            },
        },
        _PERSON: {
            "post": {
                "operationId": "create_library_person",
                "summary": "Create a named person before adding genome files",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/LibraryPersonCreate"
                            }
                        }
                    },
                },
                "responses": {
                    "200": response("The created person", "LibraryPersonCreated"),
                    **errors(400, 401, 403, 409, 411, 413, 415),
                },
            },
        },
        f"{_PERSON}/{{id}}": edit(
            "edit_library_person",
            "Rename a person and save their metadata",
            "LibraryPersonUpdate",
            _PERSON_ID,
        ),
        f"{_PERSON}/{{id}}/removable-outputs": {
            "get": {
                "operationId": "preview_removable_person_outputs",
                "summary": "List verified generated outputs that would be deleted with a person",
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string", "pattern": f"^{_PERSON_ID}$"},
                    }
                ],
                "responses": {
                    "200": response(
                        "Verified generated outputs for this person",
                        "LibraryRemovableOutputs",
                    ),
                    **errors(400, 401, 403, 404),
                },
            }
        },
        f"{_PERSON}/{{id}}/remove": edit(
            "remove_library_person",
            "Remove a person and optionally delete confirmed generated outputs",
            "LibraryPersonRemove",
            _PERSON_ID,
            "LibraryPersonRemoved",
        ),
        f"{_PERSON}/{{id}}/primary": edit(
            "set_library_person_primary",
            "Set a person's default alignment, VCF, or FASTQ file",
            "LibraryPrimaryUpdate",
            _PERSON_ID,
        ),
        f"{_PERSON}/{{id}}/photo": _person_photo_openapi(_PERSON_ID, response, errors),
        f"{_FILE}/{{id}}/visibility": edit(
            "set_library_file_visibility",
            "Unlist or restore a file without changing it",
            "LibraryVisibility",
            _FILE_ID,
        ),
        f"{_FILE}/visibility": edit(
            "set_library_files_visibility",
            "Unlist or restore multiple files without changing them",
            "LibraryBatchVisibility",
        ),
        f"{_FILE}/origin": edit(
            "set_library_files_origin",
            "Mark library files as lab originals or generated outputs",
            "LibraryFileOriginUpdate",
        ),
        f"{_FILE}/{{id}}/origin": edit(
            "set_library_file_origin",
            "Mark a file as lab original or generated",
            "LibraryOriginUpdate",
            _FILE_ID,
        ),
        f"{_FILE}/{{id}}/person": {
            "post": {
                "operationId": "move_library_file_person",
                "summary": "Move a file to another person in the library",
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string", "pattern": f"^{_FILE_ID}$"},
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/LibraryFileMove"}
                        }
                    },
                },
                "responses": {
                    "200": response(
                        "The resulting library version and person", "LibraryFileMoved"
                    ),
                    **errors(400, 401, 403, 404, 409, 411, 413, 415),
                },
            }
        },
        **_library_scan_openapi(response, errors),
        _IMPORT_PATH: {
            "post": {
                "operationId": "import_library_plan",
                "summary": "Apply a reviewed folder scan plan to the library",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/LibraryImportRequest"
                            }
                        }
                    },
                },
                "responses": {
                    "200": response(
                        "Imported entries and updated library version",
                        "LibraryImportResult",
                    ),
                    **json_errors,
                },
            }
        },
    }


def _viewer_openapi_path() -> dict[str, object]:
    return {
        method: {
            "operationId": f"{method}_viewer_file",
            "summary": "Read guarded viewer file bytes (default off)",
            "description": "Requires server.viewer_files and bearer authentication. "
            "GET is limited to 64 MiB per closed byte range, or 32 MiB for whole "
            "files, suffix and open-ended ranges. HEAD reports the length with "
            "no size limit.",
            "parameters": [
                {
                    "name": "path",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {"name": "Range", "in": "header", "schema": {"type": "string"}},
            ],
            "responses": {
                code: {
                    "description": description,
                    **(
                        {
                            "content": {
                                "application/octet-stream": {
                                    "schema": {"type": "string", "format": "binary"}
                                }
                            }
                        }
                        if code in ("200", "206") and method == "get"
                        else {}
                    ),
                }
                for code, description in (
                    ("200", "Whole file"),
                    ("206", "Byte range"),
                    ("400", "Invalid request"),
                    ("401", "Token required"),
                    ("403", "Rejected path, Host or Origin"),
                    ("404", "Disabled or missing file"),
                    ("409", "File changed"),
                    ("416", "Unsatisfiable range"),
                    ("503", "Safe viewer file opens unavailable on this platform"),
                )
            },
        }
        for method in ("get", "head")
    }


def _batch_contract(errors: dict[str, Any]) -> dict[str, Any]:
    job_id = {"type": "string", "format": "uuid"}

    def shape(*, mixed: bool) -> dict[str, Any]:
        fields: dict[str, Any] = {"id": job_id, "params": {"type": "object"}}
        properties: dict[str, Any] = {}
        if mixed:
            fields["op"] = {
                "type": "string",
                "enum": [*_BATCH_OPERATIONS, *sorted(CALLER_OPERATIONS)],
            }
        else:
            properties["op"] = {"type": "string", "enum": list(_BATCH_OPERATIONS)}
        properties["jobs"] = {
            "type": "array",
            "minItems": 1,
            "maxItems": _BATCH_MAX_JOBS,
            "items": {
                "type": "object",
                "required": list(fields),
                "additionalProperties": False,
                "properties": fields,
            },
        }
        return {
            "type": "object",
            "required": list(properties),
            "additionalProperties": False,
            "properties": properties,
        }

    return {
        "post": {
            "operationId": "submit_analysis_batch",
            "summary": "Queue a group of offline analyses together",
            "parameters": [_ALLOW_ONLINE_ONLY, _ONLINE_ONLY_DIGEST],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"oneOf": [shape(mixed=False), shape(mixed=True)]},
                    }
                },
            },
            "responses": {
                "202": {
                    "description": "All jobs admitted",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["ids"],
                                "properties": {
                                    "ids": {"type": "array", "items": job_id}
                                },
                            },
                        },
                    },
                },
                **errors,
            },
        },
    }


def _public_downloads_openapi_path(
    plan: dict[str, Any],
    job: dict[str, Any],
    errors: dict[str, Any],
    *,
    reference: bool,
) -> dict[str, Any]:
    selector = {
        "kind": {
            "enum": ["reference"]
            if reference
            else ["example", "example-tag", "example-all", "resource", "analysis"]
        },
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
            "operationId": "reference_download" if reference else "data_download",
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


def _alternate_output_path(
    job_id: dict[str, Any],
    preflight_response: dict[str, Any],
    job_response: dict[str, Any],
    errors: dict[str, Any],
) -> dict[str, Any]:
    return {
        "parameters": [job_id],
        "post": {
            "operationId": "alternate_output",
            "summary": "Check or submit an offline attempt with a different output folder",
            "description": "Supply X-WGSE-Job-ID when starting a new attempt.",
            "parameters": [
                _boolean_query(
                    "check", "Check the folder and inputs without starting a job."
                ),
                _ALLOW_ONLINE_ONLY,
                _ONLINE_ONLY_DIGEST,
                {
                    "name": "X-WGSE-Job-ID",
                    "in": "header",
                    "schema": {"type": "string", "format": "uuid"},
                },
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"outdir": {"type": "string"}},
                            "required": ["outdir"],
                            "additionalProperties": False,
                        }
                    }
                },
            },
            "responses": {"200": preflight_response, "202": job_response, **errors},
        },
    }


def _list_jobs_contract(errors: dict[str, Any]) -> dict[str, Any]:
    return {
        "get": {
            "operationId": "list_jobs",
            "summary": "List jobs; detail=1 adds progress and result summary",
            "parameters": [
                {"name": "status", "in": "query", "schema": {"type": "string"}},
                _DETAIL,
                _SOURCE,
                _INPUTS_HEADER,
            ],
            "responses": {"200": _LIST_RESPONSE, **errors},
        }
    }


def _job_history_paths(
    job_id: dict[str, Any],
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    return {
        "/v1/job-history": {
            "get": {
                "operationId": "job_history_usage",
                "summary": "Saved job history usage and effective retention policy",
                "responses": {
                    "200": response("Job count, bytes and policy", "JobHistoryUsage"),
                    **errors(401),
                },
            }
        },
        "/v1/job-history/{id}": {
            "parameters": [job_id],
            "delete": {
                "operationId": "remove_job_history_entry",
                "summary": "Remove a finished job from history without deleting output files (local server only)",
                "responses": {
                    "200": response("Removed job history entry", "JobHistoryRemoved"),
                    **errors(400, 401, 403, 404, 409),
                },
            },
        },
        "/v1/job-history/remove": {
            "post": {
                "operationId": "remove_job_history_entries",
                "summary": "Remove finished jobs from history without deleting output files (local server only)",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "oneOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "ids": {
                                                "type": "array",
                                                "minItems": 1,
                                                "maxItems": _MAX_HISTORY_REMOVE_IDS,
                                                "items": {
                                                    "type": "string",
                                                    "minLength": 1,
                                                    "maxLength": _MAX_JOB_ID_LENGTH,
                                                },
                                            }
                                        },
                                        "required": ["ids"],
                                        "additionalProperties": False,
                                    },
                                    {
                                        "type": "object",
                                        "properties": {"all_finished": {"const": True}},
                                        "required": ["all_finished"],
                                        "additionalProperties": False,
                                    },
                                ]
                            }
                        }
                    },
                },
                "responses": {
                    "200": response("Removed job history entries", "JobHistoryRemoved"),
                    **errors(400, 401, 403, 409, 411, 413, 415),
                },
            }
        },
    }


def _job_log_openapi(job_id: dict[str, Any], errors: dict[str, Any]) -> dict[str, Any]:
    raw_type: dict[str, Any] = {"application/octet-stream": {}}
    invalid_range = {"description": "Unsatisfiable raw log byte range"}
    return {
        "parameters": [
            job_id,
            {
                "name": "raw",
                "in": "query",
                "description": "Use raw=1 for the saved bytes and a single HTTP byte range; do not combine with tail or max_bytes.",
                "schema": {"type": "string", "const": "1"},
            },
            {
                "name": "tail",
                "in": "query",
                "description": "Number of lines to return; 0 returns the full log.",
                "schema": {"type": "integer", "minimum": 0, "default": 200},
            },
            {
                "name": "max_bytes",
                "in": "query",
                "description": "Limit source bytes read from the end; 0 means no limit.",
                "schema": {"type": "integer", "minimum": 0, "default": 0},
            },
        ],
        "get": {
            "operationId": "job_log",
            "summary": "Preview the job log or read its raw bytes; logs with local submission details require loopback",
            "responses": {
                "200": {
                    "description": "Log text or raw bytes",
                    "content": {"text/plain": {}, **raw_type},
                    "headers": {
                        "X-WGSE-Log-Truncated": {
                            "description": "1 when earlier log text was omitted; 0 otherwise.",
                            "schema": {"type": "string", "enum": ["0", "1"]},
                        }
                    },
                },
                "206": {"description": "Requested raw log range", "content": raw_type},
                "416": invalid_range,
                **errors,
            },
        },
        "head": {
            "operationId": "head_job_log",
            "summary": "Check the length or a byte range of the raw log (raw=1)",
            "responses": {
                "200": {"description": "Raw log metadata"},
                "206": {"description": "Requested raw log range metadata"},
                "416": invalid_range,
                **errors,
            },
        },
    }


def openapi_document(
    server_url: str = "http://127.0.0.1", *, health_requires_auth: bool = False
) -> dict[str, Any]:
    """The OpenAPI 3.1 description of the HTTP API, generated from the API's
    Params classes."""
    schemas: dict[str, Any] = response_schemas()
    paths = _library_paths(_response, _errors)
    paths["/v1/viewer-file"] = _viewer_openapi_path()
    paths[_BATCH_PATH] = _batch_contract(
        _errors(400, 401, 403, 409, 411, 413, 415, 503)
    )
    paths["/v1/estimate"] = preflight.openapi_path(
        _response("Readiness and estimates", "Estimate"),
        _errors(400, 401, 403, 404, 411, 413, 415),
    )
    for path, reference in (
        (_DATA_DOWNLOADS_PATH, False),
        (_REFERENCE_DOWNLOADS_PATH, True),
    ):
        paths[path] = _public_downloads_openapi_path(
            _response("Offline public download disclosure", "DownloadRerun"),
            _response("New download job", "Job"),
            _errors(400, 401, 403, 409, 411, 413, 415, 503),
            reference=reference,
        )
    paths["/v1/jobs/{id}/alternate-output"] = _alternate_output_path(
        _JOB_ID,
        _response("Preflight", "Estimate"),
        _response("New job", "Job"),
        _errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
    )
    for op in operations().values():
        name = op.params.__name__
        schemas[name] = op.schema()
        paths[f"/v1/ops/{op.name}"] = {
            "get": {
                "operationId": f"describe_{op.tool_name}",
                "summary": f"Describe {op.command}",
                "responses": {
                    "200": _response(
                        "The operation and its params", "OperationDescription"
                    )
                },
            },
            "post": {
                "operationId": op.tool_name,
                "summary": op.summary,
                "description": op.describe_run() + (_DELETES if op.may_delete else ""),
                "parameters": [
                    _WAIT,
                    _FULL,
                    ORIGIN_HEADER,
                    _CARD,
                    _ALLOW_ONLINE_ONLY,
                    _ONLINE_ONLY_DIGEST,
                    {
                        "name": "X-WGSE-Job-ID",
                        "in": "header",
                        "description": "Client-generated lowercase UUIDv4. Use GET /v1/jobs/{id} "
                        "to recover the original job after losing the response.",
                        "schema": {"type": "string", "format": "uuid"},
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{name}"}
                        }
                    },
                },
                "responses": {
                    "200": _response("Finished within ?wait", "Job"),
                    "202": _response("Queued or running", "Job"),
                    **_errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
                },
            },
        }
    for lookup in QUERIES.values():
        paths[f"/v1/{lookup.route}"] = {
            "get": {
                "operationId": lookup.name,
                "summary": lookup.summary,
                "description": "Read-only; array parameters are comma-separated.",
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "required": name in lookup.required,
                        "schema": spec,
                        **({"explode": False} if spec["type"] == "array" else {}),
                    }
                    for name, spec in lookup.properties.items()
                ],
                "responses": {
                    "200": (
                        _response("The answer", "VariantPage")
                        if lookup.name == "query_variants"
                        else {
                            "description": "The loaded document (not fully validated)",
                            "content": {
                                "application/json": {"schema": {"type": "object"}}
                            },
                        }
                    ),
                    **_errors(400, 401, 403, 404),
                    **(_errors(413) if lookup.name != "query_variants" else {}),
                },
            }
        }
    paths.update(
        {
            "/v1/jobs": _list_jobs_contract(_errors(400, 401, 403)),
            "/v1/working-copies": {
                "get": {
                    "operationId": "list_working_copies",
                    "summary": "List working copies (local server only)",
                    "responses": {
                        "200": _response("Allowed working copies", "WorkingCopies"),
                        **_errors(401, 404),
                    },
                },
            },
            "/v1/working-copies/{id}": {
                "delete": {
                    "operationId": "remove_working_copy",
                    "summary": "Remove an idle working copy (local server only)",
                    "parameters": [
                        {
                            **_JOB_ID,
                            "schema": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                        }
                    ],
                    "responses": {
                        "200": _response("Working copy removed", "WorkingCopyRemoved"),
                        **_errors(401, 404, 409),
                    },
                },
            },
            **_job_history_paths(_JOB_ID, _response, _errors),
            "/v1/jobs/{id}": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "get_job",
                    "summary": "A job, with its result once finished",
                    "parameters": [
                        _WAIT,
                        _FULL,
                        _INPUTS_HEADER,
                        {
                            "name": "X-WGSE-Job-Invocation",
                            "in": "header",
                            "description": "Set to 1 on loopback to include the recorded CLI invocation, if available.",
                            "schema": {"type": "string", "enum": ["1"]},
                        },
                    ],
                    "responses": {
                        "200": _response("The job", "Job"),
                        **_errors(400, 401, 404, 503),
                    },
                },
                "delete": {
                    "operationId": "cancel_job",
                    "summary": "Cancel a queued or running job",
                    "parameters": [_FULL],
                    "responses": {
                        "200": _response("Cancelled", "Job"),
                        "202": _response("Cancelling", "Job"),
                        **_errors(401, 404, 409),
                    },
                },
            },
            "/v1/jobs/{id}/coverage": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "job_coverage",
                    "summary": "Read a source-verified coverage job and its bounded TSV depth bands",
                    "responses": {
                        "200": _response("Coverage outcome", "CoverageOutcome"),
                        **_errors(400, 401, 403, 404, 409),
                    },
                },
            },
            "/v1/jobs/{id}/rerun": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "rerun_plan",
                    "summary": "Describe a guarded public download or offline rerun",
                    "parameters": [
                        _REVIEW_DOWNLOAD,
                        _ALLOW_ONLINE_ONLY,
                        _ONLINE_ONLY_DIGEST,
                    ],
                    "responses": {
                        "200": _PLAN_RESPONSE,
                        **_errors(401, 403, 404, 409),
                    },
                },
                "post": {
                    "operationId": "rerun_job",
                    "summary": "Run a job's params again; long workflows resume "
                    "from their completed steps",
                    "description": "CLI-only query options require an empty body. "
                    "Flags accept 0 or 1, once each. Alternatively send a JSON body "
                    "without query options; desktop reruns require this form. "
                    "Public downloads return 409 with a consent disclosure and "
                    "single-use ticket in consent.approval (403 when network "
                    "settings block the transfer, with no ticket). After consent, "
                    "copy consent.approval to approval in the JSON request body. "
                    "Query options full, download, allow_large_download, "
                    "plan and network are not supported.",
                    "parameters": [
                        *_RERUN_QUERY_FLAGS,
                        _ONLINE_ONLY_DIGEST,
                    ],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["resume"],
                                    "additionalProperties": False,
                                    "properties": {
                                        "resume": {"type": "boolean"},
                                        "review": {
                                            "type": "boolean",
                                            "description": "Cannot be true with resume.",
                                        },
                                        "approval": {
                                            "type": "string",
                                            "description": "Single-use ticket from the "
                                            "consent response; requires resume or review.",
                                        },
                                        "allowOnlineOnly": {"type": "boolean"},
                                        "onlineOnlyDigest": {
                                            "type": "string",
                                            "pattern": "^[a-f0-9]{64}$",
                                            "description": "Requires allowOnlineOnly.",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "202": _response("The new job", "Job"),
                        **_errors(400, 401, 403, 404, 409, 413),
                    },
                },
            },
            "/v1/jobs/{id}/events": {
                "parameters": [_JOB_ID],
                "get": {
                    "operationId": "job_events",
                    "summary": "Progress as server-sent events (status, progress); "
                    "ends after the final status",
                    "responses": {
                        "200": {
                            "description": "An event stream",
                            "content": {
                                "text/event-stream": {
                                    "schema": {"type": "string"},
                                    "x-event-schema": {
                                        "$ref": "#/components/schemas/JobEvent"
                                    },
                                },
                            },
                        },
                        **_errors(400, 401, 404, 503),
                    },
                },
            },
            "/v1/jobs/{id}/log": _job_log_openapi(
                _JOB_ID, _errors(400, 401, 403, 404, 503)
            ),
        }
    )
    for path, name, model in (
        ("/v1/health", "health", "Health"),
        ("/v1/", "index", "Index"),
        ("/v1/ops", "list_ops", "Operations"),
        ("/v1/system", "system_capabilities", "Capabilities"),
    ):
        paths[path] = {
            "get": {
                "operationId": name,
                "responses": {"200": _response("The answer", model)},
                **(
                    {"security": []}
                    if name == "health" and not health_requires_auth
                    else {}
                ),
            }
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "WGS Extract",
            "version": __version__,
            "description": f"The [typed WGS Extract API]"
            f"({SITE_BASE_URL}/api.html) over local "
            "HTTP: operations run as jobs. See docs/server.md.",
        },
        "servers": [{"url": server_url}],
        "security": [{"bearer": []}],
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
        },
    }
