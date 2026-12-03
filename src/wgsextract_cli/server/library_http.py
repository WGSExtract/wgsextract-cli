"""HTTP routes and contracts for the local genome library."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .http_request import read_json_body
from .library_suggest_http import SUGGEST_PATH, cancel_suggestion, suggest
from .operations import RequestError

if TYPE_CHECKING:
    import re

    from .http_api import Handler

BROWSE_PATH = "/v1/browse"
REGISTER_PATH = "/v1/library/register"
LIBRARY_JSON_ROUTES = frozenset((REGISTER_PATH, SUGGEST_PATH))


def _library(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    server = http.server
    http._send_json(
        200, server.library_registry.snapshot(server.guard, server.browse_guard)
    )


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


def _register(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    if query:
        raise RequestError(400, "usage", "Use a JSON body to select a genome file.")
    data = read_json_body(http)
    server = http.server
    http._send_json(
        200, server.library_registry.register(data, server.guard, server.browse_guard)
    )


def _suggest(http: Handler, match: re.Match[str], query: dict[str, list[str]]) -> None:
    if query:
        raise RequestError(400, "usage", "Use a JSON body to select a genome file.")
    suggest(http)


def _cancel_suggest(
    http: Handler, match: re.Match[str], query: dict[str, list[str]]
) -> None:
    cancel_suggestion(http, query)


LIBRARY_ROUTES = (
    ("GET", "/v1/library", _library),
    ("GET", "/v1/disks", _disks),
    ("GET", BROWSE_PATH, _browse),
    ("POST", REGISTER_PATH, _register),
    ("POST", SUGGEST_PATH, _suggest),
    ("DELETE", SUGGEST_PATH, _cancel_suggest),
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
    json_errors = errors(400, 401, 403, 404, 409, 411, 413, 415, 503)
    return {
        "/v1/library": {
            "get": {
                "operationId": "list_library",
                "responses": {"200": response("The answer", "Library")},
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
                    },
                    [],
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
    }
