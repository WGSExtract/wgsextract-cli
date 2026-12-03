"""HTTP routes and contracts for the local genome library."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .operations import RequestError

if TYPE_CHECKING:
    import re

    from .http_api import Handler

BROWSE_PATH = "/v1/browse"
REGISTER_PATH = "/v1/library/register"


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
    data = http._decode_body(http._read_body())
    server = http.server
    http._send_json(
        200, server.library_registry.register(data, server.guard, server.browse_guard)
    )


LIBRARY_ROUTES = (
    ("GET", "/v1/library", _library),
    ("GET", "/v1/disks", _disks),
    ("GET", BROWSE_PATH, _browse),
    ("POST", REGISTER_PATH, _register),
)


def library_paths(
    response: Callable[[str, str], dict[str, Any]],
    errors: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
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
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    key: {
                                        "type": "string",
                                        "minLength": 1,
                                        "maxLength": limit,
                                    }
                                    for key, limit in (
                                        ("root", 4096),
                                        ("path", 4096),
                                        ("person_id", 4096),
                                        ("name", 120),
                                    )
                                },
                                "required": ["root", "path"],
                                "oneOf": [
                                    {"required": ["person_id"]},
                                    {"required": ["name"]},
                                ],
                                "additionalProperties": False,
                            },
                        },
                    },
                },
                "responses": {
                    "200": response("The saved association", "LibraryRegistration"),
                    **errors(400, 401, 403, 404, 409, 411, 413, 415, 503),
                },
            },
        },
    }
