"""HTTP routes and contracts for the local genome library."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .http_request import read_json_body
from .library import MAX_FILES
from .library_photo import (
    delete_person_photo,
    person_photo_openapi,
    serve_person_photo,
    upload_person_photo,
)
from .library_scan_http import (
    IMPORT_PATH,
    SCAN_PATH,
    import_folder_route,
    move_file_person_route,
    scan_folder_route,
    set_file_origin_route,
)
from .library_suggest_http import SUGGEST_PATH, cancel_suggestion, suggest
from .operations import PathGuard, RequestError
from .transport import LIBRARY_VERSION_PATTERN

if TYPE_CHECKING:
    from .http_api import Handler
    from .library_registry import PersonEdit

BROWSE_PATH = "/v1/browse"
LIBRARY_PATH = "/v1/library"
MUTATION_PREFIX = f"{LIBRARY_PATH}/"
REGISTER_PATH = f"{MUTATION_PREFIX}register"
FOLDER_SCAN_PATH = f"{MUTATION_PREFIX}folder-scan"
_PERSON = f"{MUTATION_PREFIX}people"
_FILE = f"{MUTATION_PREFIX}files"
_PERSON_ID = "[a-f0-9]{32}(?:[a-f0-9]{32})?"
_FILE_ID = "[a-f0-9]{64}"
_MAX_BATCH_FILES = MAX_FILES


def _validate_file_ids(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= _MAX_BATCH_FILES
        or any(
            not isinstance(item, str) or not re.fullmatch(_FILE_ID, item)
            for item in value
        )
        or len(set(value)) != len(value)
    ):
        raise RequestError(400, "usage", "Expected a unique list of library file IDs.")
    return value


def _library(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    server = http.server
    if query and query != {"include_unlisted": ["1"]}:
        raise RequestError(400, "usage", "Expected include_unlisted=1 or no query.")
    if query and not server.loopback:
        raise RequestError(
            403, "library_read_only", "Viewing unlisted files requires a local server."
        )
    if query and not server.token:
        raise RequestError(
            401, "unauthorized", "Viewing unlisted files requires a server token."
        )
    library = server.library_registry.snapshot(
        server.guard,
        server.browse_guard,
        include_unlisted=bool(query),
        results=server.manager.history.library_results,
        coverage=server.manager.history.library_coverage,
        active_sources=server.manager.active_library_sources() if query else None,
    )
    http._send_json(200, library)


def _disks(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    from .library import list_disks

    server = http.server
    http._send_json(
        200, list_disks(server.guard, *server.manager.disk_reservations.snapshot())
    )


def _browse(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    from .library_browse import browse

    root, path = query.get("root", [""]), query.get("path", [""])
    if len(root) != 1 or len(path) != 1 or set(query) - {"root", "path"}:
        raise RequestError(400, "usage", "Expected one root and one relative path.")
    http._send_json(200, browse(http.server.browse_guard, root[0], path[0]))


def _read_mutation(http: Handler, query: dict[str, list[str]]) -> object:
    from .library_browse import canonical_library_scope

    server = http.server
    if not server.loopback:
        raise RequestError(
            403, "library_read_only", "Library edits require a local server."
        )
    if not server.token:
        raise RequestError(401, "unauthorized", "Library edits require a server token.")
    state = canonical_library_scope(
        PathGuard([server.library_registry.path.parent])
    ).roots[0]
    if any(
        canonical_library_scope(guard).allows(state)
        for guard in (server.guard, server.browse_guard)
    ):
        raise RequestError(
            403,
            "library_read_only",
            "Library edits need state outside the genome folders.",
        )
    if query:
        raise RequestError(
            400, "usage", "Library edits accept a JSON body, not a query."
        )
    return read_json_body(http)


def _register(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    data = _read_mutation(http, query)
    server = http.server
    http._send_json(
        200, server.library_registry.register(data, server.guard, server.browse_guard)
    )


def _folder_scan(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    from .library_scan import scan_folder

    server = http.server
    if not server.loopback:
        raise RequestError(
            403, "library_read_only", "Scanning folders requires a local server."
        )
    if not server.token:
        raise RequestError(
            401, "unauthorized", "Scanning folders requires a server token."
        )
    if query:
        raise RequestError(
            400, "usage", "Scanning folders accepts a JSON body, not a query."
        )
    data = read_json_body(http)
    if (
        not isinstance(data, dict)
        or set(data) != {"root", "path"}
        or not isinstance(root := data["root"], str)
        or not 1 <= len(root) <= 4096
        or not isinstance(path := data["path"], str)
        or len(path) > 4096
    ):
        raise RequestError(400, "usage", "Choose an allowed folder to scan.")
    http._send_json(
        200,
        scan_folder(
            server.guard, server.browse_guard, server.library_registry, root, path
        ),
    )


def _suggest(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    if query:
        raise RequestError(400, "usage", "Use a JSON body to select a genome file.")
    suggest(http)


def _cancel_suggest(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    cancel_suggestion(http, query)


def _edit_fields(
    http: Handler,
    query: dict[str, list[str]],
    *fields: str,
    confirm: bool = False,
    optional: frozenset[str] = frozenset(),
) -> tuple[str, dict[str, Any]]:
    data = _read_mutation(http, query)
    required = {"version", *fields}
    if (
        not isinstance(data, dict)
        or not required <= data.keys() <= required | optional
        or not isinstance(version := data["version"], str)
        or not re.fullmatch(LIBRARY_VERSION_PATTERN, version)
    ):
        raise RequestError(400, "usage", "Expected a library version and edit fields.")
    if confirm and data["confirmed"] is not True:
        raise RequestError(400, "usage", "Confirm this library change first.")
    return version, data


def _person_fields(data: dict[str, Any]) -> PersonEdit:
    from .library_registry import PersonEdit

    name = data["name"]
    note = data.get("note", "")
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 120
        or not name.isprintable()
        or not isinstance(note, str)
        or len(note) > 500
        or (note and not note.isprintable())
    ):
        raise RequestError(
            400, "usage", "Enter a name and a single-line note (optional)."
        )
    changes = PersonEdit(name=name.strip(), note=note.strip())
    if "relationship" in data:
        relationship = data["relationship"]
        if (
            not isinstance(relationship, str)
            or len(relationship) > 60
            or (relationship and not relationship.isprintable())
        ):
            raise RequestError(
                400, "usage", "Enter a short, single-line relationship (optional)."
            )
        changes["relationship"] = relationship.strip()
    if "first_tested" in data:
        first_tested = data["first_tested"]
        if (
            not isinstance(first_tested, str)
            or len(first_tested) > 60
            or (first_tested and not first_tested.isprintable())
        ):
            raise RequestError(
                400, "usage", "Enter a short, single-line first-tested date (optional)."
            )
        changes["first_tested"] = first_tested.strip()
    return changes


def _create_person(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(
        http, query, "name", optional=frozenset({"note", "relationship"})
    )
    changes = _person_fields(data)
    server = http.server
    result = server.library_registry.create_person(
        version,
        changes,
        server.guard,
        server.browse_guard,
    )
    http._send_json(200, result)


def _edit_person(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(
        http,
        query,
        "name",
        "note",
        optional=frozenset({"relationship", "first_tested"}),
    )
    changes = _person_fields(data)
    server = http.server
    result = server.library_registry.edit_person(
        match["id"],
        version,
        changes,
        server.guard,
        server.browse_guard,
    )
    http._send_json(200, result)


def _removable_outputs(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    server = http.server
    if not server.loopback:
        raise RequestError(
            403, "library_read_only", "Library edits require a local server."
        )
    if not server.token:
        raise RequestError(401, "unauthorized", "Library edits require a server token.")
    if query:
        raise RequestError(
            400, "usage", "Removable outputs preview does not accept query parameters."
        )
    result = server.library_registry.removable_outputs(
        match["id"],
        server.guard,
        server.browse_guard,
        results=server.manager.history.library_results,
    )
    http._send_json(200, result)


def _remove_person(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(
        http,
        query,
        "confirmed",
        confirm=True,
        optional=frozenset({"delete_outputs", "delete_file_ids"}),
    )
    delete_outputs = data.get("delete_outputs", False)
    if not isinstance(delete_outputs, bool):
        raise RequestError(400, "usage", "delete_outputs must be true or false.")
    delete_file_ids: list[str] | None = None
    if delete_outputs:
        if "delete_file_ids" not in data:
            raise RequestError(400, "usage", "List the generated output IDs to delete.")
        delete_file_ids = _validate_file_ids(data["delete_file_ids"])
    elif "delete_file_ids" in data:
        raise RequestError(
            400, "usage", "delete_file_ids requires delete_outputs to be true."
        )
    server = http.server
    result = server.library_registry.remove_person(
        match["id"],
        version,
        server.guard,
        server.browse_guard,
        delete_outputs=delete_outputs,
        delete_file_ids=delete_file_ids,
        results=server.manager.history.library_results,
    )
    http._send_json(200, result)


def _set_primary(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(
        http, query, "file_id", optional=frozenset({"mate_file_id"})
    )
    file_id = data["file_id"]
    if not isinstance(file_id, str) or not re.fullmatch(_FILE_ID, file_id):
        raise RequestError(400, "usage", "Expected a library file ID.")
    mate_file_id: str | None = None
    if "mate_file_id" in data:
        raw_mate = data["mate_file_id"]
        if not isinstance(raw_mate, str) or not re.fullmatch(_FILE_ID, raw_mate):
            raise RequestError(
                400, "usage", "Expected a library file ID for mate_file_id."
            )
        mate_file_id = raw_mate
    server = http.server
    result = server.library_registry.set_primary(
        match["id"],
        file_id,
        version,
        server.guard,
        server.browse_guard,
        mate_file_id=mate_file_id,
    )
    http._send_json(200, result)


def _visibility(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(http, query, "confirmed", "listed", confirm=True)
    if not isinstance(listed := data["listed"], bool):
        raise RequestError(400, "usage", "Choose whether to list the file.")
    server = http.server
    result = server.library_registry.set_visibility(
        match["id"], version, listed, server.guard, server.browse_guard
    )
    http._send_json(200, result)


def _batch_visibility(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(
        http, query, "confirmed", "listed", "file_ids", confirm=True
    )
    if not isinstance(listed := data["listed"], bool):
        raise RequestError(400, "usage", "Choose whether to list the files.")
    file_ids = _validate_file_ids(data["file_ids"])
    server = http.server
    result = server.library_registry.set_visibility_batch(
        file_ids, version, listed, server.guard, server.browse_guard
    )
    http._send_json(200, result)


def _set_file_origin(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    version, data = _edit_fields(http, query, "file_ids", "origin")
    origin = data["origin"]
    if origin not in ("lab", "generated"):
        raise RequestError(400, "usage", "Choose lab or generated for file origin.")
    file_ids = _validate_file_ids(data["file_ids"])
    server = http.server
    result = server.library_registry.set_file_origins(
        file_ids, origin, version, server.guard, server.browse_guard
    )
    http._send_json(200, result)


def _scan(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    data = _read_mutation(http, query)
    http._send_json(200, scan_folder_route(http, data))


def _import(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    data = _read_mutation(http, query)
    http._send_json(200, import_folder_route(http, data))


def _set_origin(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    data = _read_mutation(http, query)
    http._send_json(200, set_file_origin_route(http, match["id"], data))


def _move_file(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    data = _read_mutation(http, query)
    http._send_json(200, move_file_person_route(http, match["id"], data))


LIBRARY_ROUTES = (
    ("GET", LIBRARY_PATH, _library),
    ("GET", "/v1/disks", _disks),
    ("GET", BROWSE_PATH, _browse),
    ("POST", REGISTER_PATH, _register),
    ("POST", SCAN_PATH, _scan),
    ("POST", IMPORT_PATH, _import),
    ("POST", FOLDER_SCAN_PATH, _folder_scan),
    ("POST", SUGGEST_PATH, _suggest),
    ("DELETE", SUGGEST_PATH, _cancel_suggest),
    ("POST", _PERSON, _create_person),
    ("POST", rf"{_PERSON}/(?P<id>{_PERSON_ID})", _edit_person),
    (
        "GET",
        rf"{_PERSON}/(?P<id>{_PERSON_ID})/removable-outputs",
        _removable_outputs,
    ),
    ("POST", rf"{_PERSON}/(?P<id>{_PERSON_ID})/remove", _remove_person),
    ("POST", rf"{_PERSON}/(?P<id>{_PERSON_ID})/primary", _set_primary),
    ("GET", rf"{_PERSON}/(?P<id>{_PERSON_ID})/photo", serve_person_photo),
    ("HEAD", rf"{_PERSON}/(?P<id>{_PERSON_ID})/photo", serve_person_photo),
    ("POST", rf"{_PERSON}/(?P<id>{_PERSON_ID})/photo", upload_person_photo),
    ("DELETE", rf"{_PERSON}/(?P<id>{_PERSON_ID})/photo", delete_person_photo),
    ("POST", rf"{_FILE}/(?P<id>{_FILE_ID})/visibility", _visibility),
    ("POST", f"{_FILE}/visibility", _batch_visibility),
    ("POST", f"{_FILE}/origin", _set_file_origin),
    ("POST", rf"{_FILE}/(?P<id>{_FILE_ID})/origin", _set_origin),
    ("POST", rf"{_FILE}/(?P<id>{_FILE_ID})/person", _move_file),
)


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


def library_paths(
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
        result_schema: str = "LibraryRevision",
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
        LIBRARY_PATH: {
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
        BROWSE_PATH: {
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
        REGISTER_PATH: {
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
        SUGGEST_PATH: {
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
        FOLDER_SCAN_PATH: {
            "post": {
                "operationId": "scan_library_folder_tree",
                "summary": "Recursively scan an allowed folder into grouped person and file proposals",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/LibraryFolderScanRequest"
                            }
                        }
                    },
                },
                "responses": {
                    "200": response(
                        "Proposed people and genome files", "LibraryFolderScanResult"
                    ),
                    **errors(400, 401, 403, 404, 411, 413, 415, 503),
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
        f"{_PERSON}/{{id}}/photo": person_photo_openapi(_PERSON_ID, response, errors),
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
        SCAN_PATH: {
            "post": {
                "operationId": "scan_library_folder",
                "summary": "Scan a local folder into proposed people and file origins",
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
                        "Proposed entries and file origins", "LibraryScanResult"
                    ),
                    **json_errors,
                },
            }
        },
        IMPORT_PATH: {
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
