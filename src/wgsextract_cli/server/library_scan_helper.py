"""Domain helpers for native Go ``/v1/library/scan`` and ``/v1/library/import``."""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePath
from typing import Any, TextIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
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
from wgsextract_cli.core.mygenomes.walk import (
    DEEP_LIMITS,
    QUICK_LIMITS,
    FolderWalk,
    ScanCancelled,
)
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_reparse_link,
    online_only_message,
)
from wgsextract_cli.core.pinned_folder import StagedPathError
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _id
from .library_mygenomes import _GENOME_ROLES, canonical_dir, canonical_file
from .operations import PathGuard, RequestError

_Listing = dict[str, str]
SCAN_DEPTHS = ("quick", "deep")


def _catalog_error(error: WGSExtractError) -> RequestError:
    return RequestError(409, "conflict", f"My Genomes couldn't be updated: {error}")


def _check_entry_writable(entry: Entry) -> None:
    """Refuse linked, non-regular or online-only catalogs before writing."""
    for path in (entry.folder, entry.config_path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise RequestError(
                409,
                "conflict",
                f"Could not read {GENOME_CONFIG_NAME} in {entry.folder}: {error}",
            ) from error
        if is_reparse_link(info) or (
            path == entry.config_path and not stat.S_ISREG(info.st_mode)
        ):
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to write a My Genomes catalog through a symbolic link "
                "or non-regular file.",
            )
        if path == entry.config_path and is_cloud_offline(info):
            raise RequestError(
                409,
                "online_only",
                f"{GENOME_CONFIG_NAME} in {entry.folder} is online-only; make it "
                "available offline before updating it.",
            )
    if entry.config_online_only:
        raise RequestError(
            409,
            "online_only",
            f"{GENOME_CONFIG_NAME} in {entry.folder} is online-only; make it "
            "available offline before updating it.",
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


def _allowed_root_pairs(
    guards: Sequence[PathGuard],
) -> tuple[tuple[str, Path], ...]:
    roots = {
        root
        for guard in guards
        for root in guard.roots
        if not is_network_path(os.fspath(root))
    }
    pairs = {str(root): root for root in roots}
    for guard in guards:
        for lex in guard._lexical_roots:
            if lex in pairs or is_network_path(lex):
                continue
            real_target = Path(os.path.realpath(lex))
            if real_target in roots:
                pairs[lex] = real_target
    return tuple(sorted(pairs.items(), key=lambda item: len(item[0]), reverse=True))


def _relative_parts_under_root(
    raw_path: str, root_pairs: tuple[tuple[str, Path], ...]
) -> tuple[Path, tuple[str, ...]]:
    cleaned = raw_path.strip()
    if not cleaned or "\0" in cleaned or is_network_path(cleaned):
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


def _name_key(name: str) -> str:
    return name.lower() if os.name == "nt" else name


def _matching_name(
    folder: Path, part: str, listings: dict[Path, _Listing] | None
) -> str | None:
    key = _name_key(part)
    if listings is None:
        with os.scandir(folder) as entries:
            return next(
                (entry.name for entry in entries if _name_key(entry.name) == key), None
            )
    if (listed := listings.get(folder)) is None:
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


def _parse_origin_marks(raw: object) -> dict[str, Origin]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise RequestError(400, "usage", "'registry_origins' must be a JSON object.")
    marks: dict[str, Origin] = {}
    for k, v in raw.items():
        if isinstance(k, str) and v in ("lab", "generated"):
            marks[k] = v
    return marks


def _registry_origin(marks: dict[str, Origin]) -> Callable[[Path], Origin | None]:
    def marked(path: Path) -> Origin | None:
        if (mark := marks.get(_id(path))) is not None:
            return mark
        resolved = canonical_file(path)
        return marks.get(_id(resolved[0])) if resolved is not None else None

    return marked


def _require_mygenomes_root(req: Mapping[str, Any]) -> Path:
    raw = req.get("mygenomes_root")
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise RequestError(
            400, "usage", "My Genomes library is not configured on this server."
        )
    return canonical_dir(Path(raw))


def _scan_guards(req: Mapping[str, Any]) -> tuple[PathGuard, ...]:
    raw_roots = req.get("scan_roots")
    if not isinstance(raw_roots, list) or not all(
        isinstance(item, str) for item in raw_roots
    ):
        raise RequestError(400, "usage", "'scan_roots' must be a list of paths.")
    return (PathGuard(raw_roots),)


def _build_scan_runner(
    req: Mapping[str, Any],
) -> Callable[[FolderWalk], dict[str, Any]]:
    mygenomes_root = _require_mygenomes_root(req)
    raw_path = req.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
        raise RequestError(400, "usage", "Choose a local folder to scan.")
    layout_raw = req.get("layout", "auto")
    origin_raw = req.get("origin_mode", "auto")
    depth = req.get("depth", "quick")
    if layout_raw not in LAYOUT_MODES:
        raise RequestError(400, "usage", f"Unsupported layout: {layout_raw!r}.")
    if origin_raw not in ORIGIN_MODES:
        raise RequestError(400, "usage", f"Unsupported origin mode: {origin_raw!r}.")
    if depth not in SCAN_DEPTHS:
        raise RequestError(400, "usage", f"Unsupported scan depth: {depth!r}.")
    layout: LayoutMode = layout_raw
    origin_mode: OriginMode = origin_raw

    guards = _scan_guards(req)
    target = _walk_allowed_path(raw_path, _allowed_root_pairs(guards), want_dir=True)
    marks = _parse_origin_marks(req.get("registry_origins"))
    try:
        known = mygenomes_entries(mygenomes_root, include_removed=False)
    except WGSExtractError as error:
        raise _catalog_error(error) from None
    person_by_entry_id = {e.id: _id(canonical_dir(e.folder)) for e in known}

    def allowed(path: str) -> bool:
        return any(guard.allows(path) for guard in guards)

    def run(walk: FolderWalk) -> dict[str, Any]:
        try:
            with (
                without_dataless_materialization(),
                read_scope.limited_to(allowed),
            ):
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
        listed = (
            f
            for section in ("entries", "singlets")
            for proposal in result[section]
            for f in proposal["files"]
        )
        fingerprints: dict[str, str] = {}
        for number, file in enumerate(listed):
            file["id"] = number
            fingerprint = file.pop("fingerprint")
            if fingerprint is not None:
                fingerprints[str(number)] = fingerprint
        result["fingerprints"] = fingerprints
        if "limited" in plan:
            result["limited"] = plan["limited"]
        if "skipped_links" in plan:
            result["skipped_links"] = plan["skipped_links"]
        return result

    return run


def handle_library_scan_quick(req: Mapping[str, Any]) -> dict[str, Any]:
    """Run a bounded quick folder scan synchronously and return ``{plan, progress}``."""
    runner = _build_scan_runner(req)
    walk = FolderWalk(QUICK_LIMITS)
    plan = runner(walk)
    return {"plan": plan, "progress": walk.progress()}


def handle_library_scan_validate(req: Mapping[str, Any]) -> dict[str, Any]:
    """Validate scan path, layout, origin_mode, and catalog readability synchronously."""
    _build_scan_runner(req)
    return {"ok": True}


def run_library_scan_stream(
    req: Mapping[str, Any], stdin: TextIO, stdout: TextIO
) -> None:
    """Run a cancellable deep scan streaming NDJSON progress events to ``stdout``."""
    write_lock = threading.Lock()

    def emit(event: dict[str, Any]) -> None:
        with write_lock:
            stdout.write(json.dumps(event, separators=(",", ":"), default=str) + "\n")
            stdout.flush()

    try:
        runner = _build_scan_runner(req)
    except RequestError as err:
        emit(
            {
                "event": "error",
                "error": {"status": err.status, "code": err.code, "message": str(err)},
            }
        )
        return
    except Exception as exc:
        emit(
            {
                "event": "error",
                "error": {
                    "status": 500,
                    "code": "internal",
                    "message": f"The scan failed: {exc}",
                },
            }
        )
        return

    cancel = threading.Event()
    done = threading.Event()
    walk = FolderWalk(DEEP_LIMITS, cancel=cancel)

    def watch_stdin() -> None:
        try:
            for line in stdin:
                if line.strip() == "cancel":
                    break
        except OSError:
            pass
        cancel.set()

    watcher = threading.Thread(target=watch_stdin, daemon=True)
    watcher.start()

    outcome: list[dict[str, Any]] = []

    def worker() -> None:
        try:
            walk.check_cancel()
            plan = runner(walk)
            if cancel.is_set():
                outcome.append({"event": "cancelled", "progress": walk.progress()})
            else:
                outcome.append(
                    {"event": "done", "plan": plan, "progress": walk.progress()}
                )
        except ScanCancelled:
            outcome.append({"event": "cancelled", "progress": walk.progress()})
        except RequestError as err:
            outcome.append(
                {
                    "event": "error",
                    "error": {
                        "status": err.status,
                        "code": err.code,
                        "message": str(err),
                    },
                    "progress": walk.progress(),
                }
            )
        except Exception:
            outcome.append(
                {
                    "event": "error",
                    "error": {
                        "status": 500,
                        "code": "internal",
                        "message": "The scan failed.",
                    },
                    "progress": walk.progress(),
                }
            )
        finally:
            done.set()

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    last_progress: dict[str, Any] | None = None
    while not done.wait(timeout=0.05):
        prog = dict(walk.progress())
        if prog != last_progress:
            emit({"event": "progress", "progress": prog})
            last_progress = prog
    t.join()
    if outcome:
        emit(outcome[0])


def _validated_plan_files(
    raw_files: object,
    root_pairs: tuple[tuple[str, Path], ...],
    listings: dict[Path, _Listing],
    *,
    retained: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_files, list):
        raise RequestError(400, "usage", "Expected a list of files in each proposal.")
    validated: list[dict[str, Any]] = []
    for listed in raw_files:
        if not isinstance(listed, Mapping) or listed.get("include") is False:
            continue
        raw_path = listed.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
            raise RequestError(400, "usage", "Invalid file path in scan plan.")
        name = PurePath(raw_path.strip()).name
        if suffix_role(name) not in _GENOME_ROLES and not needs_contents(name):
            continue
        candidate = _walk_allowed_path(
            raw_path, root_pairs, want_dir=False, listings=listings
        )
        expected = listed.get("fingerprint") if retained else ""
        if not isinstance(expected, str) or (retained and not expected):
            raise RequestError(403, "path_not_allowed", "Scan that folder again.")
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
    by_id = {entry.id: entry for entry in known}
    for section in ("entries", "singlets"):
        for item in plan[section]:
            if (target := by_id.get(item.get("merge_into", ""))) is not None:
                _check_entry_writable(target)


@without_dataless_materialization()
def handle_library_import(req: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and apply a reviewed My Genomes scan plan."""
    mygenomes_root = _require_mygenomes_root(req)
    plan = req.get("plan")
    retained = bool(req.get("retained"))
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise RequestError(400, "usage", f"Expected a valid scan plan ({PLAN_SCHEMA}).")
    guards = _scan_guards(req)
    marks = _parse_origin_marks(req.get("registry_origins"))

    try:
        known = mygenomes_entries(mygenomes_root, include_removed=False)
    except WGSExtractError as error:
        raise _catalog_error(error) from None
    entry_id_by_person = {_id(canonical_dir(e.folder)): e.id for e in known}

    normalized: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "entries": [],
        "singlets": [],
    }
    root_pairs = _allowed_root_pairs(guards)
    listings: dict[Path, _Listing] = {}
    for section in ("entries", "singlets"):
        raw_items = plan.get(section, [])
        if not isinstance(raw_items, list):
            raise RequestError(400, "usage", f"Expected list for {section}.")
        for item in raw_items:
            if not isinstance(item, Mapping) or item.get("include") is False:
                continue
            files = _validated_plan_files(
                item.get("files", []),
                root_pairs,
                listings,
                retained=retained,
            )
            if not files:
                continue
            target_pid = item.get("merge_into_person_id")
            entry_name = str(item.get("name") or item.get("sample_id") or "").strip()
            if len(entry_name) > 120 or (entry_name and not entry_name.isprintable()):
                raise RequestError(400, "usage", "Invalid person name in scan plan.")
            copy: dict[str, Any] = {
                "name": entry_name,
                "sample_id": str(item.get("sample_id") or ""),
                "include": True,
                "files": files,
            }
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
    try:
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
    return {"imported": imported}
