"""HTTP routes for folder scanning, plan import, file origin edits and file moves."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.mygenomes.files import (
    LAYOUT_MODES,
    ORIGIN_MODES,
    LayoutMode,
    OriginMode,
)
from wgsextract_cli.core.mygenomes.library import entries as mygenomes_entries
from wgsextract_cli.core.mygenomes.plan import apply_plan
from wgsextract_cli.core.mygenomes.scan import PLAN_SCHEMA, scan
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _id
from .library_mygenomes import (
    canonical_dir,
    move_mygenomes_file_person,
    set_mygenomes_file_origin,
)
from .operations import RequestError
from .transport import LIBRARY_VERSION_PATTERN

if TYPE_CHECKING:
    from .http_api import Handler

SCAN_PATH = "/v1/library/scan"
IMPORT_PATH = "/v1/library/import"


def _require_mygenomes(http: Handler) -> Path:
    root = http.server.library_registry.mygenomes_root
    if root is None:
        raise RequestError(
            400, "usage", "My Genomes library is not configured on this server."
        )
    return canonical_dir(root)


def _current_version(http: Handler) -> str:
    server = http.server
    snapshot = server.library_registry.snapshot(
        server.guard,
        server.browse_guard,
        include_unlisted=True,
        results=server.manager.history.library_results,
        coverage=server.manager.history.library_coverage,
    )
    return snapshot["version"]


def _check_version(http: Handler, version: object) -> None:
    if not isinstance(version, str) or not re.fullmatch(
        LIBRARY_VERSION_PATTERN, version
    ):
        raise RequestError(400, "usage", "Expected a library version.")
    if version != _current_version(http):
        raise RequestError(
            409, "library_changed", "The library changed; refresh and try again."
        )


def _relative_folder(file_path: str, base_folder: str) -> str:
    try:
        rel = Path(file_path).parent.relative_to(Path(base_folder)).as_posix()
        return "" if rel == "." else rel
    except ValueError:
        return ""


def _enrich_proposal(
    item: dict[str, Any], person_by_entry_id: dict[str, str]
) -> dict[str, Any]:
    files = list(item.get("files", []))
    base = str(item.get("folder") or "")
    enriched_files = []
    lab_count = 0
    generated_count = 0
    for f in files:
        origin = "generated" if f.get("origin") == "generated" else "lab"
        if origin == "lab":
            lab_count += 1
        else:
            generated_count += 1
        enriched_files.append(
            {
                "path": str(f.get("path", "")),
                "name": str(f.get("name", "")),
                "role": str(f.get("role", "other")),
                "origin": origin,
                "size": int(f.get("size", 0) or 0),
                "folder": _relative_folder(str(f.get("path", "")), base),
                "include": f.get("include", True) is not False,
            }
        )
    existing = str(item.get("existing") or "")
    result: dict[str, Any] = {
        "key": str(item.get("key") or ""),
        "kind": str(item.get("kind") or "genome"),
        "name": str(item.get("name") or ""),
        "sample_id": str(item.get("sample_id") or ""),
        "folder": base,
        "include": item.get("include", True) is not False,
        "lab_count": lab_count,
        "generated_count": generated_count,
        "files": enriched_files,
    }
    if existing:
        result["existing"] = existing
        if existing_pid := person_by_entry_id.get(existing):
            result["existing_person_id"] = existing_pid
    return result


def scan_folder_route(http: Handler, data: object) -> dict[str, Any]:
    """Scan a local folder with My Genomes layout and origin qualifiers."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict):
        raise RequestError(400, "usage", "Expected a JSON object with a folder path.")
    raw_path = data.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise RequestError(400, "usage", "Choose a local folder to scan.")
    layout_raw = data.get("layout", "auto")
    origin_raw = data.get("origin_mode", "auto")
    if layout_raw not in LAYOUT_MODES:
        raise RequestError(400, "usage", f"Unsupported layout: {layout_raw!r}.")
    if origin_raw not in ORIGIN_MODES:
        raise RequestError(400, "usage", f"Unsupported origin mode: {origin_raw!r}.")
    layout: LayoutMode = layout_raw
    origin_mode: OriginMode = origin_raw
    target = Path(raw_path.strip()).expanduser()
    if not target.is_absolute() or is_network_path(str(target)):
        raise RequestError(403, "path_not_allowed", "Choose a local folder path.")
    if not target.exists():
        raise RequestError(404, "not_found", f"Folder not found: {target}")
    known = mygenomes_entries(mygenomes_root, include_removed=False)
    person_by_entry_id = {e.id: _id(canonical_dir(e.folder)) for e in known}
    try:
        plan = scan(
            [target],
            known,
            mygenomes_root,
            layout=layout,
            origin_mode=origin_mode,
        )
    except (UsageError, WGSExtractError) as exc:
        raise RequestError(400, "usage", str(exc)) from None
    return {
        "schema": PLAN_SCHEMA,
        "scanned": list(plan.get("scanned", [])),
        "layout": layout,
        "origin_mode": origin_mode,
        "entries": [
            _enrich_proposal(item, person_by_entry_id)
            for item in plan.get("entries", [])
        ],
        "singlets": [
            _enrich_proposal(item, person_by_entry_id)
            for item in plan.get("singlets", [])
        ],
    }


def import_folder_route(http: Handler, data: object) -> dict[str, Any]:
    """Apply a user-reviewed scan plan to the shared My Genomes library."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict):
        raise RequestError(400, "usage", "Expected a version and scan plan.")
    _check_version(http, data.get("version"))
    plan = data.get("plan")
    if not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA:
        raise RequestError(400, "usage", f"Expected a valid scan plan ({PLAN_SCHEMA}).")
    known = mygenomes_entries(mygenomes_root, include_removed=False)
    entry_id_by_person = {_id(canonical_dir(e.folder)): e.id for e in known}
    normalized: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "entries": [],
        "singlets": [],
    }
    for section in ("entries", "singlets"):
        raw_items = plan.get(section, [])
        if not isinstance(raw_items, list):
            raise RequestError(400, "usage", f"Expected list for {section}.")
        for item in raw_items:
            if not isinstance(item, dict) or item.get("include") is False:
                continue
            copy = dict(item)
            target_pid = copy.pop("merge_into_person_id", None)
            if isinstance(target_pid, str) and target_pid:
                mapped = entry_id_by_person.get(target_pid)
                if mapped is None:
                    raise RequestError(
                        404,
                        "not_found",
                        "The chosen person is no longer in the library.",
                    )
                copy["merge_into"] = mapped
            normalized[section].append(copy)
    try:
        imported = apply_plan(normalized, mygenomes_root)
    except (UsageError, WGSExtractError) as exc:
        raise RequestError(400, "usage", str(exc)) from None
    return {"version": _current_version(http), "imported": imported}


def set_file_origin_route(http: Handler, file_id: str, data: object) -> dict[str, Any]:
    """Toggle a catalogued file between ``lab`` original and ``generated``."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict):
        raise RequestError(400, "usage", "Expected a library version and origin.")
    _check_version(http, data.get("version"))
    origin = data.get("origin")
    if origin not in ("lab", "generated"):
        raise RequestError(400, "usage", "Choose lab or generated origin.")
    if not set_mygenomes_file_origin(mygenomes_root, file_id, origin):
        raise RequestError(404, "not_found", "That file is no longer in the library.")
    return {"version": _current_version(http)}


def move_file_person_route(http: Handler, file_id: str, data: object) -> dict[str, Any]:
    """Reassign a catalogued file to another existing or newly named person."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict):
        raise RequestError(400, "usage", "Expected a library version and destination.")
    _check_version(http, data.get("version"))
    person_id = data.get("person_id")
    name = data.get("name")
    target_pid = (
        person_id.strip() if isinstance(person_id, str) and person_id.strip() else None
    )
    new_name = (
        name.strip()
        if isinstance(name, str) and name.strip() and len(name) <= 120
        else None
    )
    if (target_pid is None) == (new_name is None):
        raise RequestError(
            400, "usage", "Provide either an existing person_id or a new person name."
        )
    moved = move_mygenomes_file_person(
        mygenomes_root,
        file_id,
        target_person_id=target_pid,
        new_name=new_name,
    )
    if moved is None:
        raise RequestError(
            404, "not_found", "That file or destination person was not found."
        )
    new_person_id, _ = moved
    return {"version": _current_version(http), "person_id": new_person_id}
