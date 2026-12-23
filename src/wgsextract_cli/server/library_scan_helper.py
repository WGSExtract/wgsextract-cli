"""Domain helpers for native Go ``/v1/library/scan`` and ``/v1/library/import``."""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path, PurePath
from typing import Any, TextIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import SINGLETS_FOLDER, Entry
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
from wgsextract_cli.core.pinned_folder import PinnedFolder, StagedPathError, pin_folder
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _id
from .library_mygenomes import _GENOME_ROLES, canonical_file
from .request_errors import RequestError

_Listing = dict[str, str]
SCAN_DEPTHS = ("quick", "deep")
_PLAN_FILES_CHUNK_SIZE = 256


class AdmittedFolderError(RequestError):
    """Internal provenance from folder admission, never an HTTP request field."""

    def __init__(
        self, status: int, code: str, message: str, path: str, reason: str
    ) -> None:
        super().__init__(status, code, message)
        self.admitted_folder = {"path": path, "reason": reason}


def _catalog_error(error: WGSExtractError) -> RequestError:
    return RequestError(409, "conflict", f"My Genomes couldn't be updated: {error}")


def _link_refusal(
    message: str = (
        "Refusing to write a My Genomes catalog through a symbolic link "
        "or non-regular file."
    ),
) -> RequestError:
    return RequestError(403, "path_not_allowed", message)


def _normalize_configured_root(raw: str) -> str | None:
    """Clean an approved root lexically WITHOUT resolving symlinks or trimming
    significant whitespace, matching daemon/internal/library/scanner.go."""
    if not raw or "\0" in raw or is_network_path(raw):
        return None
    if not os.path.isabs(raw):
        return None
    return os.path.normpath(raw)


def _verify_existing_dir_nofollow(norm: str) -> str:
    """Verify every component of ``norm`` without following symlinks.

    Returns ``"ok"`` when ``norm`` is a verified link-free directory,
    ``"link"`` when any component is a symbolic/reparse link, or ``"missing"``
    when it does not exist or is not a directory.
    """
    try:
        with pin_folder(norm, resolve=False):
            return "ok"
    except StagedPathError:
        return "link"
    except FileNotFoundError:
        return "missing"
    except NotADirectoryError:
        try:
            if is_reparse_link(os.lstat(norm)):
                return "link"
        except OSError:
            pass
        return "missing"
    except OSError:
        return "missing"


def _require_mygenomes_root(req: Mapping[str, Any]) -> Path:
    raw = req.get("mygenomes_root")
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise RequestError(
            400, "usage", "My Genomes library is not configured on this server."
        )
    norm = _normalize_configured_root(raw)
    if norm is None:
        raise _link_refusal("My Genomes library path is not an allowed local path.")
    status = _verify_existing_dir_nofollow(norm)
    if status == "ok":
        return Path(norm)
    if status == "link":
        raise _link_refusal(
            "My Genomes library root must not be or pass through a symbolic link."
        )
    # If the root folder has not been created yet, verify every existing ancestor
    # without following links and refuse if the target itself is a non-directory or link.
    cur = Path(norm)
    try:
        info = os.lstat(cur)
        if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
            raise _link_refusal(
                "My Genomes library root must not be a symbolic link or non-directory."
            )
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise _link_refusal(
            f"My Genomes library root is not accessible: {exc}"
        ) from exc
    ancestor = cur.parent
    while ancestor != ancestor.parent:
        anc_status = _verify_existing_dir_nofollow(str(ancestor))
        if anc_status == "ok":
            return cur
        if anc_status == "link":
            raise _link_refusal(
                "My Genomes library root must not pass through a symbolic link."
            )
        ancestor = ancestor.parent
    return cur


def _verified_scan_roots(
    req: Mapping[str, Any],
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Verify configured scan roots without following symlinks.

    Returns ``(verified_roots, replaced_roots)``, each sorted longest path first.
    A root (or root ancestor) replaced by a symlink is placed in
    ``replaced_roots`` so paths under it are explicitly refused instead of
    resolving to the replacement target.
    """
    raw_roots = req.get("scan_roots")
    if not isinstance(raw_roots, list) or not all(
        isinstance(item, str) for item in raw_roots
    ):
        raise RequestError(400, "usage", "'scan_roots' must be a list of paths.")
    verified: dict[str, Path] = {}
    replaced: dict[str, Path] = {}
    for raw in raw_roots:
        norm = _normalize_configured_root(raw)
        if norm is None:
            continue
        if norm in verified or norm in replaced:
            continue
        status = _verify_existing_dir_nofollow(norm)
        if status == "ok":
            verified[norm] = Path(norm)
        elif status == "link":
            replaced[norm] = Path(norm)
    verified_sorted = tuple(
        sorted(verified.values(), key=lambda p: len(str(p)), reverse=True)
    )
    replaced_sorted = tuple(
        sorted(replaced.values(), key=lambda p: len(str(p)), reverse=True)
    )
    return verified_sorted, replaced_sorted


def _lexical_relative_under(lexical: str, root: Path) -> tuple[str, ...] | None:
    root_str = str(root)
    prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    if os.name == "nt":
        lex_cmp = os.path.normcase(lexical)
        root_cmp = os.path.normcase(root_str)
        prefix_cmp = os.path.normcase(prefix)
        if lex_cmp == root_cmp:
            return ()
        if lex_cmp.startswith(prefix_cmp):
            rel = lexical[len(prefix) :]
            parts = PurePath(rel).parts
            if any(part in ("", ".", "..") for part in parts):
                return None
            return parts
        return None
    if lexical == root_str:
        return ()
    if lexical.startswith(prefix):
        rel = lexical[len(prefix) :]
        parts = PurePath(rel).parts
        if any(part in ("", ".", "..") for part in parts):
            return None
        return parts
    return None


def _match_root_for_path(
    raw_path: str,
    verified_roots: tuple[Path, ...],
    replaced_roots: tuple[Path, ...],
) -> tuple[Path, tuple[str, ...]]:
    cleaned = raw_path.strip()
    if not cleaned or "\0" in cleaned or is_network_path(cleaned):
        raise RequestError(403, "path_not_allowed", "Choose an allowed local path.")
    expanded = os.path.expanduser(cleaned)
    if not os.path.isabs(expanded):
        raise RequestError(403, "path_not_allowed", "Choose an allowed local path.")
    lexical = os.path.normpath(os.path.abspath(expanded))

    best_verified: tuple[int, Path, tuple[str, ...]] | None = None
    for root in verified_roots:
        rel = _lexical_relative_under(lexical, root)
        if rel is not None:
            best_verified = (len(str(root)), root, rel)
            break

    best_replaced: int = -1
    for root in replaced_roots:
        if _lexical_relative_under(lexical, root) is not None:
            best_replaced = len(str(root))
            break

    if best_replaced >= 0 and (
        best_verified is None or best_replaced >= best_verified[0]
    ):
        raise AdmittedFolderError(
            403,
            "path_not_allowed",
            "Symlinks cannot be scanned or imported.",
            lexical,
            "link",
        )
    if best_verified is not None:
        return best_verified[1], best_verified[2]

    raise RequestError(
        403,
        "path_not_allowed",
        "That folder is outside the allowed folders. Allow it in Settings or Add files first.",
    )


def _name_key(name: str) -> str:
    return name.lower() if os.name == "nt" else name


def _matching_name(
    folder: PinnedFolder, part: str, listings: dict[Path, _Listing] | None
) -> str | None:
    key = _name_key(part)
    if listings is None:
        names = folder.iter_names()
        try:
            return next((name for name in names if _name_key(name) == key), None)
        finally:
            names.close()
    if (listed := listings.get(folder.path)) is None:
        listed = {}
        names = folder.iter_names()
        try:
            for name in names:
                listed.setdefault(_name_key(name), name)
        finally:
            names.close()
        listings[folder.path] = listed
    return listed.get(key)


def _walk_allowed_path(
    raw_path: str,
    verified_roots: tuple[Path, ...],
    replaced_roots: tuple[Path, ...],
    *,
    want_dir: bool,
    listings: dict[Path, _Listing] | None = None,
) -> Path:
    """Anchor traversal directly to a verified link-free approved root and walk
    each relative segment without following any symbolic link."""

    def missing(reason: str = "missing") -> RequestError:
        if want_dir:
            return AdmittedFolderError(
                404, "not_found", "Folder not found.", admitted_path, reason
            )
        return RequestError(
            404 if want_dir else 403,
            "not_found" if want_dir else "path_not_allowed",
            "Folder not found." if want_dir else "File not accessible.",
        )

    root, parts = _match_root_for_path(raw_path, verified_roots, replaced_roots)
    admitted_path = str(root.joinpath(*parts))
    if not want_dir and not parts:
        raise RequestError(
            403,
            "path_not_allowed",
            "Only regular local non-symlink files can be imported.",
        )
    try:
        with ExitStack() as stack:
            pinned = stack.enter_context(pin_folder(root, resolve=False))
            current = pinned.path
            for idx, part in enumerate(parts):
                matched = _matching_name(pinned, part, listings)
                if matched is None:
                    raise missing()
                info = pinned.lstat(matched)
                if is_reparse_link(info):
                    raise AdmittedFolderError(
                        403,
                        "path_not_allowed",
                        "Symlinks cannot be scanned or imported.",
                        admitted_path,
                        "link",
                    )
                is_last = idx == len(parts) - 1
                if is_last and not want_dir:
                    if not stat.S_ISREG(info.st_mode):
                        raise RequestError(
                            403,
                            "path_not_allowed",
                            "Only regular local non-symlink files can be imported.",
                        )
                    return current / matched
                if not stat.S_ISDIR(info.st_mode):
                    if is_last:
                        raise RequestError(
                            400, "usage", "Choose an existing local folder to scan."
                        )
                    raise RequestError(
                        404 if want_dir else 403,
                        "not_found" if want_dir else "path_not_allowed",
                        "Folder not found." if want_dir else "File not accessible.",
                    )
                pinned = stack.enter_context(pinned.child(matched, create=False))
                current = pinned.path
            return current
    except RequestError:
        raise
    except StagedPathError:
        raise AdmittedFolderError(
            403,
            "path_not_allowed",
            "Symlinks cannot be scanned or imported.",
            admitted_path,
            "link",
        ) from None
    except OSError as exc:
        raise missing(
            "missing" if isinstance(exc, FileNotFoundError) else "unreadable"
        ) from None


def _check_entry_writable(entry: Entry, mygenomes_root: Path) -> None:
    """Refuse linked, non-regular or online-only catalogs before writing."""
    parts = [p for p in entry.id.rstrip("/").split("/") if p]
    if not parts or any(p in (".", "..") or "\\" in p or "\0" in p for p in parts):
        raise _link_refusal()
    try:
        with ExitStack() as stack:
            pinned = stack.enter_context(pin_folder(mygenomes_root, resolve=False))
            for part in parts:
                try:
                    info = pinned.lstat(part)
                except FileNotFoundError:
                    return
                if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
                    raise _link_refusal()
                pinned = stack.enter_context(pinned.child(part, create=False))
            try:
                cfg_info = pinned.lstat(GENOME_CONFIG_NAME)
            except FileNotFoundError:
                cfg_info = None
            if cfg_info is not None:
                if is_reparse_link(cfg_info) or not stat.S_ISREG(cfg_info.st_mode):
                    raise _link_refusal()
                if is_cloud_offline(cfg_info):
                    raise RequestError(
                        409,
                        "online_only",
                        f"{GENOME_CONFIG_NAME} in {entry.folder} is online-only; "
                        "make it available offline before updating it.",
                    )
    except RequestError:
        raise
    except StagedPathError:
        raise _link_refusal() from None
    except OSError as error:
        raise RequestError(
            409,
            "conflict",
            f"Could not read {GENOME_CONFIG_NAME} in {entry.folder}: {error}",
        ) from error
    if entry.config_online_only:
        raise RequestError(
            409,
            "online_only",
            f"{GENOME_CONFIG_NAME} in {entry.folder} is online-only; make it "
            "available offline before updating it.",
        )


def _check_singlets_parent_writable(mygenomes_root: Path) -> None:
    """Refuse creating a new singlet when ``Microarray Singlets`` is a link or
    non-directory."""
    try:
        with pin_folder(mygenomes_root, resolve=False) as root_pinned:
            try:
                info = root_pinned.lstat(SINGLETS_FOLDER)
            except FileNotFoundError:
                return
            if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
                raise _link_refusal()
    except FileNotFoundError:
        return
    except RequestError:
        raise
    except StagedPathError:
        raise _link_refusal() from None
    except OSError as error:
        raise RequestError(
            409,
            "conflict",
            f"Could not access {SINGLETS_FOLDER} in {mygenomes_root}: {error}",
        ) from error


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


def _confined_scope_predicate(
    verified_roots: tuple[Path, ...],
) -> Callable[[str], bool]:
    def allowed(path: str) -> bool:
        if not path or "\0" in path or is_network_path(path):
            return False
        if not os.path.isabs(path):
            return False
        lexical = os.path.normpath(path)
        return any(
            _lexical_relative_under(lexical, root) is not None
            for root in verified_roots
        )

    return allowed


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

    verified_roots, replaced_roots = _verified_scan_roots(req)
    target = _walk_allowed_path(raw_path, verified_roots, replaced_roots, want_dir=True)
    marks = _parse_origin_marks(req.get("registry_origins"))
    try:
        known = mygenomes_entries(mygenomes_root, include_removed=False, no_follow=True)
    except StagedPathError:
        raise _link_refusal(
            "My Genomes library root must not be or pass through a symbolic link."
        ) from None
    except WGSExtractError as error:
        raise _catalog_error(error) from None
    person_by_entry_id = {e.id: _id(e.folder) for e in known}

    allowed = _confined_scope_predicate(verified_roots)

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
                    resolve_roots=False,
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
    walk = FolderWalk(QUICK_LIMITS, resolve_roots=False)
    plan = runner(walk)
    return {"plan": plan, "progress": walk.progress()}


def handle_library_scan_validate(req: Mapping[str, Any]) -> dict[str, Any]:
    """Validate scan path, layout, origin_mode, and catalog readability synchronously."""
    _build_scan_runner(req)
    return {"ok": True}


def _emit_chunked_plan(
    emit: Callable[[dict[str, Any]], None],
    plan: dict[str, Any],
    progress: Mapping[str, Any],
) -> None:
    """Emit a deep-scan plan as bounded NDJSON lines so arbitrarily large scans
    never exceed Go's per-line scanner buffer."""
    meta = {
        k: v
        for k, v in plan.items()
        if k not in ("entries", "singlets", "fingerprints")
    }
    emit({"event": "plan_meta", "meta": meta})
    fingerprints = plan.get("fingerprints")
    fp_map = fingerprints if isinstance(fingerprints, Mapping) else {}
    for section in ("entries", "singlets"):
        proposals = plan.get(section)
        if not isinstance(proposals, list):
            continue
        for idx, prop in enumerate(proposals):
            if not isinstance(prop, Mapping):
                continue
            files = prop.get("files")
            file_list = files if isinstance(files, list) else []
            prop_header = {k: v for k, v in prop.items() if k != "files"}
            prop_header["files"] = []
            emit(
                {
                    "event": "plan_proposal",
                    "section": section,
                    "proposal": prop_header,
                }
            )
            for start in range(0, len(file_list), _PLAN_FILES_CHUNK_SIZE):
                chunk = file_list[start : start + _PLAN_FILES_CHUNK_SIZE]
                fp_chunk: dict[str, Any] = {}
                for f in chunk:
                    if isinstance(f, Mapping) and "id" in f:
                        fid = str(f["id"])
                        if fid in fp_map:
                            fp_chunk[fid] = fp_map[fid]
                emit(
                    {
                        "event": "plan_files",
                        "section": section,
                        "index": idx,
                        "files": chunk,
                        "fingerprints": fp_chunk,
                    }
                )
    emit({"event": "done", "progress": dict(progress)})


def run_library_scan_stream(
    req: Mapping[str, Any], stdin: TextIO, stdout: TextIO
) -> None:
    """Run a cancellable deep scan streaming bounded NDJSON events to ``stdout``."""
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
    walk = FolderWalk(DEEP_LIMITS, cancel=cancel, resolve_roots=False)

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
        result = outcome[0]
        if result.get("event") == "done" and isinstance(result.get("plan"), dict):
            _emit_chunked_plan(emit, result["plan"], result.get("progress", {}))
        else:
            emit(result)


def _validated_plan_files(
    raw_files: object,
    verified_roots: tuple[Path, ...],
    replaced_roots: tuple[Path, ...],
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
            raw_path,
            verified_roots,
            replaced_roots,
            want_dir=False,
            listings=listings,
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


def _check_plan_catalogs_writable(
    plan: dict[str, Any], known: list[Entry], mygenomes_root: Path
) -> None:
    by_id = {entry.id: entry for entry in known}
    needs_new_singlet = False
    for section in ("entries", "singlets"):
        for item in plan[section]:
            merge_into = item.get("merge_into", "")
            if (target := by_id.get(merge_into)) is not None:
                _check_entry_writable(target, mygenomes_root)
            elif section == "singlets":
                needs_new_singlet = True
    if needs_new_singlet:
        _check_singlets_parent_writable(mygenomes_root)


@without_dataless_materialization()
def handle_library_import(req: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and apply a reviewed My Genomes scan plan."""
    mygenomes_root = _require_mygenomes_root(req)
    plan = req.get("plan")
    retained = bool(req.get("retained"))
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise RequestError(400, "usage", f"Expected a valid scan plan ({PLAN_SCHEMA}).")
    verified_roots, replaced_roots = _verified_scan_roots(req)
    marks = _parse_origin_marks(req.get("registry_origins"))

    try:
        known = mygenomes_entries(mygenomes_root, include_removed=False, no_follow=True)
    except StagedPathError:
        raise _link_refusal(
            "My Genomes library root must not be or pass through a symbolic link."
        ) from None
    except WGSExtractError as error:
        raise _catalog_error(error) from None
    entry_id_by_person = {_id(e.folder): e.id for e in known}

    normalized: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "entries": [],
        "singlets": [],
    }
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
                verified_roots,
                replaced_roots,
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

    _check_plan_catalogs_writable(normalized, known, mygenomes_root)
    allowed = _confined_scope_predicate(verified_roots)
    try:
        with read_scope.limited_to(allowed):
            imported = apply_plan(
                normalized,
                mygenomes_root,
                marked=_registry_origin(marks) if marks else None,
                confined=True,
            )
    except StagedPathError:
        raise _link_refusal() from None
    except PlanFileChanged as exc:
        raise RequestError(403, "path_not_allowed", str(exc)) from None
    except OnlineOnlyError as exc:
        raise RequestError(409, "online_only", str(exc)) from None
    except (UsageError, WGSExtractError) as exc:
        raise RequestError(400, "usage", str(exc)) from None
    return {"imported": imported}
