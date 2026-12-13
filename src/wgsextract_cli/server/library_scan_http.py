"""HTTP routes for folder scanning, plan import, file origin edits and file moves.

A folder scan is ``quick`` (bounded by ``QUICK_LIMITS``, answered at once) or
``deep`` (run in the background by ``library_scan_jobs``)."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import (
    is_disallowed_root_path,
    is_network_path,
    is_unc_share_path,
)
from wgsextract_cli.core.mygenomes.catalog import Entry
from wgsextract_cli.core.mygenomes.files import (
    LAYOUT_MODES,
    ORIGIN_MODES,
    LayoutMode,
    Origin,
    OriginMode,
    classify_stream,
    needs_contents,
    suffix_role,
)
from wgsextract_cli.core.mygenomes.library import entries as mygenomes_entries
from wgsextract_cli.core.mygenomes.plan import (
    PlanFileChanged,
    apply_plan,
    open_plan_file,
)
from wgsextract_cli.core.mygenomes.scan import PLAN_SCHEMA, scan
from wgsextract_cli.core.mygenomes.walk import QUICK_LIMITS, FolderWalk
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_reparse_link,
    online_only_message,
)
from wgsextract_cli.core.pinned_folder import StagedPathError
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .conversion_jobs import library_provenance_lock
from .library import _id
from .library_mygenomes import (
    _GENOME_ROLES,
    anchored_mygenomes_dir,
    canonical_dir,
    canonical_file,
)
from .library_mygenomes_writes import (
    catalog_error,
    check_entry_writable,
    move_mygenomes_file_person,
    set_mygenomes_file_origin,
)
from .library_scan_jobs import SCAN_ID
from .operations import RequestError
from .transport import LIBRARY_VERSION_PATTERN

if TYPE_CHECKING:
    from .http_api import Handler

IMPORT_PATH = "/v1/library/import"
SCAN_DEPTHS = ("quick", "deep")

_SCAN_KEYS = frozenset({"path", "layout", "origin_mode", "depth"})
_IMPORT_KEYS = frozenset({"version", "plan"})
_SCANNED_IMPORT_KEYS = frozenset({"version", "scan_id", "decisions"})
_DECISION_KEYS = frozenset({"key", "person_id", "name", "lab", "generated"})
_ORIGIN_KEYS = frozenset({"version", "origin"})
_MOVE_KEYS = frozenset({"version", "person_id", "name"})
# The most files one import by scan ID may name; each is re-checked under the
# library lock.
MAX_IMPORT_FILES = 50_000


def _require_mygenomes(http: Handler) -> Path:
    root = http.server.library_registry.mygenomes_root
    if root is None:
        raise RequestError(
            400, "usage", "My Genomes library is not configured on this server."
        )
    return anchored_mygenomes_dir(root, allow_missing=True, for_write=True)


def _current_version_locked(http: Handler) -> str:
    """Compute the current library version while ``library_registry.lock`` is held."""
    server = http.server
    reg = server.library_registry
    registry = reg._read()
    scanned = reg._inventory(registry, server.guard, server.browse_guard)
    return reg._combine(scanned, registry)["version"]


def _check_version_locked(http: Handler, version: object) -> str:
    if not isinstance(version, str) or not re.fullmatch(
        LIBRARY_VERSION_PATTERN, version
    ):
        raise RequestError(400, "usage", "Expected a library version.")
    if version != _current_version_locked(http):
        raise RequestError(
            409, "library_changed", "The library changed; refresh and try again."
        )
    return version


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
        online_only = f.get("online_only") is True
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
                # Importing an online-only file is refused; offer it unticked.
                "include": f.get("include", True) is not False and not online_only,
                **({"online_only": True} if online_only else {}),
                "fingerprint": f.get("fingerprint"),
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


def _allowed_root_pairs(http: Handler) -> tuple[tuple[str, Path], ...]:
    """Pairs of ``(prefix_root_str, trusted_real_root_path)`` from server guards."""
    guards = (http.server.guard, http.server.browse_guard)
    roots = {
        root
        for guard in guards
        for root in guard.roots
        if not is_disallowed_root_path(os.fspath(root))
    }
    pairs = {str(root): root for root in roots}
    for guard in guards:
        for lex in guard._lexical_roots:
            if lex in pairs or is_disallowed_root_path(lex):
                continue
            real_target = Path(os.path.realpath(lex))
            if real_target in roots:
                pairs[lex] = real_target
    # Match longest prefix first so nested roots pick the most specific base.
    return tuple(sorted(pairs.items(), key=lambda item: len(item[0]), reverse=True))


def _relative_parts_under_root(
    raw_path: str, root_pairs: tuple[tuple[str, Path], ...]
) -> tuple[Path, tuple[str, ...]]:
    """Parse ``raw_path`` lexically and return ``(trusted_root, relative_parts)``."""
    cleaned = raw_path.strip()
    if (
        not cleaned
        or "\0" in cleaned
        or is_disallowed_root_path(cleaned)
        or (
            is_network_path(cleaned)
            and not any(is_unc_share_path(lex_root) for lex_root, _ in root_pairs)
        )
    ):
        raise RequestError(403, "path_not_allowed", "Choose an allowed local path.")
    expanded = os.path.expanduser(cleaned)
    if not os.path.isabs(expanded):
        raise RequestError(403, "path_not_allowed", "Choose an allowed local path.")
    lexical = os.path.normpath(os.path.abspath(expanded))
    for lex_root, real_root in root_pairs:
        lex_prefix = lex_root if lex_root.endswith(os.sep) else lex_root + os.sep
        if os.name == "nt":
            lex_cmp = os.path.normcase(lexical)
            root_cmp = os.path.normcase(lex_root)
            prefix_cmp = os.path.normcase(lex_prefix)
            if lex_cmp == root_cmp:
                return real_root, ()
            if lex_cmp.startswith(prefix_cmp):
                rel = lexical[len(lex_prefix) :]
                parts = PurePath(rel).parts
                if any(part in ("", ".", "..") for part in parts):
                    break
                return real_root, parts
        else:
            if lexical == lex_root:
                return real_root, ()
            if lexical.startswith(lex_prefix):
                rel = lexical[len(lex_prefix) :]
                parts = PurePath(rel).parts
                if any(part in ("", ".", "..") for part in parts):
                    break
                return real_root, parts
    raise RequestError(
        403,
        "path_not_allowed",
        "That folder is outside the allowed folders. Allow it in Settings or Add files first.",
    )


_Listing = dict[str, str]


def _name_key(name: str) -> str:
    return name.lower() if os.name == "nt" else name


def _matching_name(
    folder: Path, part: str, listings: dict[Path, _Listing] | None
) -> str | None:
    key = _name_key(part)
    if listings is None:
        # Scan-path validation stops at the first match, before the bounded walk.
        with os.scandir(folder) as entries:
            return next(
                (entry.name for entry in entries if _name_key(entry.name) == key), None
            )
    if (listed := listings.get(folder)) is None:
        # Imports share name lookups, but never cache type or link metadata.
        listed = {}
        with os.scandir(folder) as entries:
            for entry in entries:
                listed.setdefault(_name_key(entry.name), entry.name)
        listings[folder] = listed
    return listed.get(key)


def _walk_allowed_path(
    raw_path: str,
    root_pairs: tuple[tuple[str, Path], ...],
    *,
    want_dir: bool,
    listings: dict[Path, _Listing] | None = None,
) -> Path:
    """Walk under a trusted root using on-disk names and fresh non-link checks."""

    def missing() -> RequestError:
        return RequestError(
            404 if want_dir else 403,
            "not_found" if want_dir else "path_not_allowed",
            "Folder not found." if want_dir else "File not accessible.",
        )

    current, parts = _relative_parts_under_root(raw_path, root_pairs)
    try:
        for idx in range(len(parts) + 1):
            if idx:
                if (
                    matched := _matching_name(current, parts[idx - 1], listings)
                ) is None:
                    raise missing()
                current /= matched
            info = current.lstat()
            if is_reparse_link(info):
                raise RequestError(
                    403, "path_not_allowed", "Symlinks cannot be scanned or imported."
                )
            is_last = idx == len(parts)
            if is_last and not want_dir:
                if not parts or not stat.S_ISREG(info.st_mode):
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        "Only regular local non-symlink files can be imported.",
                    )
            elif not stat.S_ISDIR(info.st_mode):
                if is_last:
                    raise RequestError(
                        400, "usage", "Choose an existing local folder to scan."
                    )
                raise missing()
    except OSError:
        raise missing() from None
    return current


def _registry_origin_marks_locked(http: Handler) -> dict[str, Origin]:
    """The New UI's own origin marks (``library.json``), read under the
    registry lock. A proposal keeps these marks; unreadable fails closed."""
    try:
        return dict(http.server.library_registry._read().origins)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RequestError(
            409,
            "conflict",
            f"The library's origin marks couldn't be read: {error}",
        ) from None


def _registry_origin(marks: dict[str, Origin]) -> Callable[[Path], Origin | None]:
    def marked(path: Path) -> Origin | None:
        if (mark := marks.get(_id(path))) is not None:
            return mark
        resolved = canonical_file(path)
        return marks.get(_id(resolved[0])) if resolved is not None else None

    return marked


def scan_folder_route(http: Handler, data: object) -> tuple[int, dict[str, Any]]:
    """Scan a local folder with My Genomes layout and origin qualifiers: a
    quick scan answers 200 with its ID and plan, a deep one 202 with its ID."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict) or not data.keys() <= _SCAN_KEYS:
        raise RequestError(400, "usage", "Expected a JSON object with a folder path.")
    raw_path = data.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
        raise RequestError(400, "usage", "Choose a local folder to scan.")
    layout_raw = data.get("layout", "auto")
    origin_raw = data.get("origin_mode", "auto")
    depth = data.get("depth", "quick")
    if layout_raw not in LAYOUT_MODES:
        raise RequestError(400, "usage", f"Unsupported layout: {layout_raw!r}.")
    if origin_raw not in ORIGIN_MODES:
        raise RequestError(400, "usage", f"Unsupported origin mode: {origin_raw!r}.")
    if depth not in SCAN_DEPTHS:
        raise RequestError(400, "usage", f"Unsupported scan depth: {depth!r}.")
    layout: LayoutMode = layout_raw
    origin_mode: OriginMode = origin_raw
    target = _walk_allowed_path(raw_path, _allowed_root_pairs(http), want_dir=True)
    with http.server.library_registry.lock:
        marks = _registry_origin_marks_locked(http)
        version = _current_version_locked(http)
        try:
            known = mygenomes_entries(mygenomes_root, include_removed=False)
        except WGSExtractError as error:
            raise catalog_error(error) from None
    person_by_entry_id = {e.id: _id(canonical_dir(e.folder)) for e in known}
    guards = (http.server.guard, http.server.browse_guard)

    def allowed(path: str) -> bool:
        return any(guard.allows(path) for guard in guards)

    def run(walk: FolderWalk) -> dict[str, Any]:
        # The walk refuses a folder that no longer resolves into the allowed
        # folders once pinned, and (on Windows) a file opened through a link.
        try:
            with read_scope.limited_to(allowed):
                plan = scan(
                    [target],
                    known,
                    mygenomes_root,
                    layout=layout,
                    origin_mode=origin_mode,
                    marked=_registry_origin(marks) if marks else None,
                    walk=walk,
                )
        except StagedPathError:
            raise RequestError(
                403, "path_not_allowed", "That folder is outside the allowed folders."
            ) from None
        except (UsageError, WGSExtractError) as exc:
            raise RequestError(400, "usage", str(exc)) from None
        result: dict[str, Any] = {
            "schema": PLAN_SCHEMA,
            "scanned": list(plan.get("scanned", [])),
            "layout": layout,
            "origin_mode": origin_mode,
            "depth": depth,
            "entries": [
                _enrich_proposal(item, person_by_entry_id)
                for item in plan.get("entries", [])
            ],
            "singlets": [
                _enrich_proposal(item, person_by_entry_id)
                for item in plan.get("singlets", [])
            ],
        }
        # Retained imports name files by ID and verify their scan-time identity.
        listed = (
            f
            for section in ("entries", "singlets")
            for proposal in result[section]
            for f in proposal["files"]
        )
        fingerprints: dict[int, str] = {}
        for number, file in enumerate(listed):
            file["id"] = number
            fingerprint = file.pop("fingerprint")
            if fingerprint is not None:
                fingerprints[number] = fingerprint
        result["fingerprints"] = fingerprints
        if "limited" in plan:
            result["limited"] = plan["limited"]
        if "skipped_links" in plan:
            result["skipped_links"] = plan["skipped_links"]
        return result

    if depth == "deep":
        return 202, http.server.library_scans.start(run, version=version)
    walk = FolderWalk(QUICK_LIMITS)
    plan = run(walk)
    return 200, http.server.library_scans.retain_quick(
        plan, walk.progress(), version=version
    )


def _validated_plan_files(
    raw_files: object,
    root_pairs: tuple[tuple[str, Path], ...],
    listings: dict[Path, _Listing],
    *,
    retained: bool,
) -> list[dict[str, Any]]:
    """An import's files, each re-checked: in the allowed folders with no
    link on its path, a regular file, not online-only, and a genome file by
    the server's own reading. ``listings`` is the import's folder listings
    (see ``_walk_allowed_path``)."""
    if not isinstance(raw_files, list):
        raise RequestError(400, "usage", "Expected a list of files in each proposal.")
    validated: list[dict[str, Any]] = []
    for listed in raw_files:
        if not isinstance(listed, dict) or listed.get("include") is False:
            continue
        raw_path = listed.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
            raise RequestError(400, "usage", "Invalid file path in scan plan.")
        # A file its name alone says is no genome file is left out before
        # its path is checked; ``classify`` would only open one it can't tell.
        name = PurePath(raw_path.strip()).name
        if suffix_role(name) not in _GENOME_ROLES and not needs_contents(name):
            continue
        candidate = _walk_allowed_path(
            raw_path, root_pairs, want_dir=False, listings=listings
        )
        expected = listed.get("fingerprint") if retained else ""
        if not isinstance(expected, str) or (retained and not expected):
            raise RequestError(403, "path_not_allowed", "Scan that folder again.")
        # Never trust client-supplied role or identity. Classify through the
        # verified descriptor and pass its fingerprint on to the apply step.
        try:
            with open_plan_file(candidate, expected, resolve_parent=False) as opened:
                stream, _info, fingerprint = opened
                role, _archive = classify_stream(stream, candidate.name)
        except PlanFileChanged as error:
            raise RequestError(403, "path_not_allowed", str(error)) from error
        except OnlineOnlyError as error:
            raise RequestError(409, "online_only", str(error)) from error
        except OSError as error:
            if dataless_read_refused(error):
                raise RequestError(
                    409, "online_only", online_only_message(candidate)
                ) from error
            raise
        if role not in _GENOME_ROLES:
            continue
        origin = listed.get("origin")
        validated.append(
            {
                "path": str(candidate),
                "role": role,
                "fingerprint": fingerprint,
                "origin": origin if origin in ("lab", "generated") else "",
                "include": True,
            }
        )
    return validated


def _check_plan_catalogs_writable(plan: dict[str, Any], known: list[Entry]) -> None:
    """Refuse an import that would write a linked or online-only catalog."""
    by_id = {entry.id: entry for entry in known}
    for section in ("entries", "singlets"):
        for item in plan[section]:
            if (target := by_id.get(item.get("merge_into", ""))) is not None:
                check_entry_writable(target)


def _decided_plan(retained: dict[str, Any], decisions: object) -> dict[str, Any]:
    """A retained scan plan as the user decided it: each decision names
    a proposal by ``key``, its person (``person_id``, or ``name`` for a new
    one) and the IDs of the files it gets, ticked as ``lab`` or ``generated``.
    A file moved to another proposal is listed under that one."""
    if not isinstance(decisions, list):
        raise RequestError(400, "usage", "Expected a list of decisions.")
    proposals = {
        item["key"]: (section, item)
        for section in ("entries", "singlets")
        for item in retained[section]
    }
    files = {f["id"]: f for _section, item in proposals.values() for f in item["files"]}
    fingerprints = retained["fingerprints"]
    decided: dict[str, Any] = {"schema": PLAN_SCHEMA, "entries": [], "singlets": []}
    keys: set[str] = set()
    ids: set[int] = set()
    for decision in decisions:
        if not isinstance(decision, dict) or not decision.keys() <= _DECISION_KEYS:
            raise RequestError(400, "usage", "Expected a decision for a proposal.")
        key = decision.get("key")
        if not isinstance(key, str) or key not in proposals or key in keys:
            raise RequestError(
                400, "usage", "Unknown or repeated proposal in decisions."
            )
        keys.add(key)
        person_id = decision.get("person_id", "")
        name = decision.get("name", "")
        if not isinstance(person_id, str) or not isinstance(name, str):
            raise RequestError(400, "usage", "Expected a person ID or name.")
        listed: list[dict[str, Any]] = []
        for origin in ("lab", "generated"):
            chosen = decision.get(origin, [])
            if not isinstance(chosen, list):
                raise RequestError(
                    400, "usage", f"Expected a list of {origin} file IDs."
                )
            for file_id in chosen:
                if type(file_id) is not int or file_id not in files or file_id in ids:
                    raise RequestError(
                        400, "usage", "Unknown or repeated file ID in decisions."
                    )
                if len(ids) >= MAX_IMPORT_FILES:
                    raise RequestError(
                        400,
                        "usage",
                        f"An import can name at most {MAX_IMPORT_FILES:,} files.",
                    )
                ids.add(file_id)
                listed.append(
                    {
                        "path": files[file_id]["path"],
                        "origin": origin,
                        "fingerprint": fingerprints.get(file_id),
                    }
                )
        section, item = proposals[key]
        decided[section].append(
            {
                "name": name,
                "sample_id": item["sample_id"],
                "merge_into_person_id": person_id,
                "files": listed,
            }
        )
    return decided


@without_dataless_materialization()
def import_folder_route(http: Handler, data: object) -> dict[str, Any]:
    """Apply a user-reviewed scan plan to the shared My Genomes library: a
    retained plan (``scan_id``) with the user's ``decisions``, or a legacy
    inline ``plan``."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict):
        raise RequestError(400, "usage", "Expected a version and scan plan.")
    scan_id = data.get("scan_id")
    plan: Any = data.get("plan")
    if scan_id is not None:
        if (
            not data.keys() <= _SCANNED_IMPORT_KEYS
            or not isinstance(scan_id, str)
            or not re.fullmatch(SCAN_ID, scan_id)
        ):
            raise RequestError(
                400, "usage", "Expected a version, scan ID and decisions."
            )
    elif not data.keys() <= _IMPORT_KEYS:
        raise RequestError(400, "usage", "Expected a version and scan plan.")
    elif not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA:
        raise RequestError(400, "usage", f"Expected a valid scan plan ({PLAN_SCHEMA}).")
    with http.server.library_registry.lock:
        version = _check_version_locked(http, data.get("version"))
        if scan_id is not None:
            scan_version, retained = http.server.library_scans.plan(scan_id)
            if scan_version != version:
                raise RequestError(
                    409, "library_changed", "The library changed since this scan."
                )
            plan = _decided_plan(retained, data.get("decisions"))
        try:
            known = mygenomes_entries(mygenomes_root, include_removed=False)
        except WGSExtractError as error:
            raise catalog_error(error) from None
        entry_id_by_person = {_id(canonical_dir(e.folder)): e.id for e in known}
        normalized: dict[str, Any] = {
            "schema": PLAN_SCHEMA,
            "entries": [],
            "singlets": [],
        }
        root_pairs = _allowed_root_pairs(http)
        listings: dict[Path, _Listing] = {}
        for section in ("entries", "singlets"):
            raw_items = plan.get(section, [])
            if not isinstance(raw_items, list):
                raise RequestError(400, "usage", f"Expected list for {section}.")
            for item in raw_items:
                if not isinstance(item, dict) or item.get("include") is False:
                    continue
                files = _validated_plan_files(
                    item.get("files", []),
                    root_pairs,
                    listings,
                    retained=scan_id is not None,
                )
                if not files:
                    continue
                target_pid = item.get("merge_into_person_id")
                entry_name = str(
                    item.get("name") or item.get("sample_id") or ""
                ).strip()
                if len(entry_name) > 120 or (
                    entry_name and not entry_name.isprintable()
                ):
                    raise RequestError(
                        400, "usage", "Invalid person name in scan plan."
                    )
                copy: dict[str, Any] = {
                    "name": entry_name,
                    "sample_id": str(item.get("sample_id") or ""),
                    "include": True,
                    "files": files,
                }
                # Strip client-supplied existing/merge_into; only merge when
                # merge_into_person_id is explicitly selected (or matches existing
                # via the UI's default selection).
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
        _check_plan_catalogs_writable(normalized, known)
        # A file sent with no origin keeps its library.json mark, as the
        # scan that proposed it did.
        marks = _registry_origin_marks_locked(http)
        try:
            with library_provenance_lock(http.server.library_registry.path):
                imported = apply_plan(
                    normalized,
                    mygenomes_root,
                    marked=_registry_origin(marks) if marks else None,
                )
        except PlanFileChanged as exc:
            raise RequestError(403, "path_not_allowed", str(exc)) from None
        except OnlineOnlyError as exc:
            raise RequestError(409, "online_only", str(exc)) from None
        except (UsageError, WGSExtractError) as exc:
            raise RequestError(400, "usage", str(exc)) from None
        if scan_id is not None:
            http.server.library_scans.release(scan_id)
        http.server.library_registry.invalidate_cache()
        return {"version": _current_version_locked(http), "imported": imported}


def set_file_origin_route(http: Handler, file_id: str, data: object) -> dict[str, Any]:
    """Toggle a catalogued file between ``lab`` original and ``generated``."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict) or not data.keys() <= _ORIGIN_KEYS:
        raise RequestError(400, "usage", "Expected a library version and origin.")
    origin = data.get("origin")
    if origin not in ("lab", "generated"):
        raise RequestError(400, "usage", "Choose lab or generated origin.")
    with (
        http.server.library_registry.lock,
        library_provenance_lock(http.server.library_registry.path),
    ):
        _check_version_locked(http, data.get("version"))
        try:
            found = set_mygenomes_file_origin(mygenomes_root, file_id, origin)
        except WGSExtractError as error:
            raise catalog_error(error) from None
        if not found:
            raise RequestError(
                404, "not_found", "That file is no longer in the library."
            )
        http.server.library_registry.invalidate_cache()
        return {"version": _current_version_locked(http)}


def move_file_person_route(http: Handler, file_id: str, data: object) -> dict[str, Any]:
    """Reassign a catalogued file to another existing or newly named person."""
    mygenomes_root = _require_mygenomes(http)
    if not isinstance(data, dict) or not data.keys() <= _MOVE_KEYS:
        raise RequestError(400, "usage", "Expected a library version and destination.")
    person_id = data.get("person_id")
    name = data.get("name")
    target_pid = (
        person_id.strip() if isinstance(person_id, str) and person_id.strip() else None
    )
    new_name = (
        name.strip()
        if isinstance(name, str)
        and name.strip()
        and len(name) <= 120
        and name.isprintable()
        else None
    )
    if (target_pid is None) == (new_name is None):
        raise RequestError(
            400, "usage", "Provide either an existing person_id or a new person name."
        )
    with http.server.library_registry.lock:
        _check_version_locked(http, data.get("version"))
        try:
            moved = move_mygenomes_file_person(
                mygenomes_root,
                file_id,
                target_person_id=target_pid,
                new_name=new_name,
            )
        except WGSExtractError as error:
            raise catalog_error(error) from None
        if moved is None:
            raise RequestError(
                404, "not_found", "That file or destination person was not found."
            )
        new_person_id, _ = moved
        http.server.library_registry.invalidate_cache()
        return {"version": _current_version_locked(http), "person_id": new_person_id}
