"""Local preview of genotype similarity; never creates a library association."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import zlib
from collections.abc import Callable, Mapping
from dataclasses import astuple, dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, TypedDict

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.ref_library.assets import default_reference_library
from wgsextract_cli.core.storage_placement import StorageInspector

from .library import _id
from .library_browse import GenomeSelection, canonical_library_scope, opened_genome
from .library_fingerprint import (
    MAX_FILE_BYTES,
    Evidence,
    InsufficientData,
    PanelResource,
    compare,
    fingerprint,
    load_panels,
)
from .path_guard import PathGuard, RequestError
from .transport import LibrarySuggestion, LibrarySuggestionEvidence

MAX_COMPARISONS = 6
MAX_CANDIDATES = 2 * MAX_COMPARISONS
MAX_LEGACY_ALIASES = 8
MAX_CACHE_ENTRIES = 128
MAX_CACHE_BYTES = 64 << 10
_PREVIEW_REGISTRY_LIMIT = 4 << 20
_CACHE_VERSION = "3"


class Assignment(TypedDict, total=False):
    root: str
    path: str
    location: str
    fingerprint: str
    person: str


@dataclass
class _PreviewRegistry:
    assignments: dict[str, Assignment] = field(default_factory=dict)
    people: dict[str, dict[str, Any]] = field(default_factory=dict)
    visibility: dict[str, dict[str, Any]] = field(default_factory=dict)

    def is_hidden(self, file_id: str) -> bool:
        entry = self.visibility.get(file_id)
        return isinstance(entry, dict) and entry.get("hidden") is True


def _preview_registry(path: Path) -> _PreviewRegistry | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_PREVIEW_REGISTRY_LIMIT + 1)
        if len(raw) > _PREVIEW_REGISTRY_LIMIT:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        assignments = data.get("assignments")
        people = data.get("people")
        visibility = data.get("visibility")
        if (
            (assignments is not None and not isinstance(assignments, dict))
            or (people is not None and not isinstance(people, dict))
            or (visibility is not None and not isinstance(visibility, dict))
        ):
            return None
        return _PreviewRegistry(
            assignments=assignments or {},
            people=people or {},
            visibility=visibility or {},
        )
    except FileNotFoundError:
        return _PreviewRegistry()
    except (OSError, ValueError, KeyError, RecursionError):
        return None


class LibrarySuggestFile(TypedDict, total=False):
    id: str
    kind: str
    location: str
    size_bytes: int
    status: str


class LibrarySuggestPerson(TypedDict):
    id: str
    files: list[LibrarySuggestFile]


class LibrarySuggestSnapshot(TypedDict, total=False):
    truncated: bool
    people: list[LibrarySuggestPerson]
    unassigned: list[LibrarySuggestFile]


class ComparisonRequest(TypedDict, total=False):
    root: str
    path: str
    library_roots: list[str]
    browse_roots: list[str]
    registry_path: str
    config_path: str | None
    workspace_dir: str | None
    reference: str | None
    panels: list[PanelResource]
    library_snapshot: LibrarySuggestSnapshot


def empty_suggestion() -> LibrarySuggestion:
    return {
        "status": "insufficient_data",
        "reason": None,
        "compared": 0,
        "matches": [],
        "incomplete": False,
    }


def _evidence_input(stream: BinaryIO) -> tuple[str, io.BytesIO]:
    # The browse fingerprint samples three blocks and Windows ctime is creation
    # time. Key the comparison on the same bounded bytes we actually parse.
    data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise InsufficientData
    return hashlib.sha256(data).hexdigest(), io.BytesIO(data)


def _key(source: str, candidate: str, panel_version: str) -> str:
    ordered = ":".join(sorted((source, candidate)))
    return hashlib.sha256(
        f"{_CACHE_VERSION}:{panel_version}:{ordered}".encode()
    ).hexdigest()


class EvidenceCache:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.changed = False
        self.items: dict[str, list[int | float]] = {}
        if path is not None:
            try:
                with path.open("rb") as stream:
                    value = json.loads(stream.read(MAX_CACHE_BYTES + 1))
                if isinstance(value, dict) and len(value) <= MAX_CACHE_ENTRIES:
                    self.items = value
            except (OSError, ValueError, RecursionError):
                pass

    def get(self, key: str) -> Evidence | None:
        item = self.items.get(key)
        if not isinstance(item, list) or len(item) != 4:
            return None
        shared, chromosomes, score, ibs0 = item
        if (
            type(shared) is int
            and type(chromosomes) is int
            and type(score) in (float, int)
            and -1000 <= score <= 1
            and type(ibs0) is int
        ):
            return Evidence(shared, chromosomes, score, ibs0)
        return None

    def put(self, key: str, evidence: Evidence) -> None:
        self.items.pop(key, None)
        self.items[key] = list(astuple(evidence))
        if len(self.items) > MAX_CACHE_ENTRIES:
            self.items.pop(next(iter(self.items)))
        self.changed = True

    def save(self) -> None:
        if self.path is not None and self.changed:
            try:
                atomic_write(self.path, json.dumps(self.items).encode())
            except OSError:
                pass


def _location(guard: PathGuard, path: Path) -> tuple[str, str] | None:
    for root in sorted(guard.roots, key=lambda root: -len(root.parts)):
        if path.is_relative_to(root):
            return _id(root), path.relative_to(root).as_posix()
    return None


def _guard(approved: list[str]) -> PathGuard:
    guard = PathGuard(approved)
    if not set(guard.roots).issubset({Path(value) for value in approved}):
        raise RequestError(403, "path_not_allowed", "An allowed folder changed.")
    return guard


def _assigned_person(
    assignment: Assignment | None,
    candidate: GenomeSelection,
    browse: PathGuard,
    canonical_browse: PathGuard,
    local: Callable[[Path], bool],
) -> str | None:
    if (
        not isinstance(assignment, dict)
        or assignment.get("fingerprint") != candidate.fingerprint
    ):
        return None
    owner = assignment.get("person")
    if not isinstance(owner, str):
        return None
    if absolute := assignment.get("location"):
        if absolute == str(candidate.path) and _location(
            canonical_browse, candidate.path
        ):
            return owner
    elif assignment.get("root") and assignment.get("path"):
        with opened_genome(
            browse, assignment["root"], assignment["path"], allowed_storage=local
        ) as (registered, _):
            if (
                registered.path.parts == candidate.path.parts
                and registered.fingerprint == candidate.fingerprint
            ):
                return owner
    return None


def _legacy_assignments(
    assignments: dict[str, Assignment], browse: PathGuard
) -> dict[str, list[Assignment]]:
    roots = {_id(root): root for root in browse.roots}
    aliases: dict[str, list[Assignment]] = {}
    for assignment in assignments.values():
        if not isinstance(assignment, dict) or assignment.get("location"):
            continue
        root_id, relative = assignment.get("root"), assignment.get("path")
        if isinstance(root_id, str) and isinstance(relative, str) and root_id in roots:
            path = str(roots[root_id] / relative).casefold()
            aliases.setdefault(path, []).append(assignment)
    return aliases


def _compare(
    request: ComparisonRequest,
    result: LibrarySuggestion,
    *,
    storage: StorageInspector | None = None,
) -> EvidenceCache | None:
    storage = storage or StorageInspector()

    def local(path: Path) -> bool:
        return not is_network_path(str(path)) and storage.classify(path) is None

    roots = [root for root in request["library_roots"] if local(Path(root))]
    guard = canonical_library_scope(_guard(roots))
    browse = _guard([root for root in request["browse_roots"] if local(Path(root))])
    canonical_browse = canonical_library_scope(browse)
    registry_path = Path(request["registry_path"])
    records = _preview_registry(registry_path) if local(registry_path) else None
    if records is None:
        result["incomplete"] = True
        return None
    with opened_genome(
        browse, request["root"], request["path"], allowed_storage=local
    ) as (source, stream):
        if records.is_hidden(_id(source.path)):
            result["incomplete"] = True
            return None
        if source.kind != "VCF":
            result["reason"] = "unsupported_format"
            return None
        if source.info.st_size > MAX_FILE_BYTES:
            result["reason"] = "size_limit"
            return None
        reference = Path(
            request.get("reference") or default_reference_library()
        ).expanduser()
        if not local(reference):
            result["reason"] = "panel_unavailable"
            return None
        reference = reference.resolve()
        panels = load_panels(reference, request["panels"], local)
        if not panels:
            result["reason"] = "panel_unavailable"
            return None
        try:
            source_digest, source_data = _evidence_input(stream)
            source_calls = fingerprint(source_data, panels)
        except (InsufficientData, EOFError, OSError, zlib.error):
            return None

        snapshot = request.get("library_snapshot")
        if not isinstance(snapshot, Mapping):
            result["incomplete"] = True
            return None
        aliases = _legacy_assignments(records.assignments, browse)
        exclude_dir = reference / "somalier"

        def _usable_snapshot_file(
            item: Mapping[str, Any],
        ) -> tuple[str, Path, int] | None:
            if item.get("kind") != "VCF" or item.get("status") == "online_only":
                return None
            file_id = item.get("id")
            raw_loc = item.get("location")
            size_bytes = item.get("size_bytes")
            if (
                not isinstance(file_id, str)
                or not isinstance(raw_loc, str)
                or not raw_loc
                or not isinstance(size_bytes, int)
                or isinstance(size_bytes, bool)
            ):
                return None
            path = Path(raw_loc)
            if (
                path == source.path
                or records.is_hidden(file_id)
                or not local(path)
                or not guard.allows(path)
                or path.is_relative_to(exclude_dir)
            ):
                return None
            return file_id, path, size_bytes

        raw_people = snapshot.get("people")
        raw_unassigned = snapshot.get("unassigned")
        candidate_groups: list[tuple[str, list[tuple[str, Path, int]]]] = []
        if isinstance(raw_people, list):
            for person in raw_people:
                if not isinstance(person, Mapping):
                    continue
                person_id = person.get("id")
                raw_files = person.get("files")
                if not isinstance(person_id, str) or not isinstance(raw_files, list):
                    continue
                usable = [
                    parsed
                    for item in raw_files
                    if isinstance(item, Mapping)
                    and (parsed := _usable_snapshot_file(item)) is not None
                ]
                candidate_groups.append((person_id, usable))
        if isinstance(raw_unassigned, list):
            unassigned_usable: list[tuple[str, Path, int]] = []
            for item in raw_unassigned:
                if not isinstance(item, Mapping):
                    continue
                parsed = _usable_snapshot_file(item)
                if parsed is None:
                    continue
                file_id, path, _ = parsed
                if file_id in records.assignments or str(path).casefold() in aliases:
                    unassigned_usable.append(parsed)
            candidate_groups.append(("", unassigned_usable))

        candidates = sorted(
            (index, person, file_id, path, size_bytes)
            for person, files in candidate_groups
            for index, (file_id, path, size_bytes) in enumerate(files)
        )
        eligible = [
            candidate for candidate in candidates if candidate[4] <= MAX_FILE_BYTES
        ]
        result["incomplete"] = (
            bool(snapshot.get("truncated", False))
            or len(eligible) != len(candidates)
            or len(eligible) > MAX_COMPARISONS
            or len(roots) != len(request["library_roots"])
        )
        state_dir = canonical_library_scope(PathGuard([registry_path.parent])).roots[0]
        state = state_dir / "library-suggestion-cache.json"
        cache = EvidenceCache(
            state
            if local(state)
            and not guard.allows(state_dir)
            and not canonical_browse.allows(state_dir)
            else None
        )
        panel_version = ":".join(item["sha256"] for item in request["panels"])
        matches: dict[str, LibrarySuggestionEvidence] = {}
        for _, person_id, file_id, path, _ in eligible[:MAX_CANDIDATES]:
            if result["compared"] >= MAX_COMPARISONS:
                break
            location = _location(guard, path)
            if location is None:
                result["incomplete"] = True
                continue
            try:
                with opened_genome(guard, *location, allowed_storage=local) as (
                    candidate,
                    candidate_stream,
                ):
                    if os.path.samestat(source.info, candidate.info):
                        continue
                    if (
                        candidate.kind != "VCF"
                        or candidate.info.st_size > MAX_FILE_BYTES
                    ):
                        raise InsufficientData
                    try:
                        exact = records.assignments.get(file_id)
                        assigned = _assigned_person(
                            exact, candidate, browse, canonical_browse, local
                        )
                        if not assigned:
                            alternatives = aliases.get(
                                str(candidate.path).casefold(), []
                            )
                            if len(alternatives) > MAX_LEGACY_ALIASES:
                                raise InsufficientData
                            for alternative in alternatives:
                                if alternative is exact:
                                    continue
                                assigned = _assigned_person(
                                    alternative,
                                    candidate,
                                    browse,
                                    canonical_browse,
                                    local,
                                )
                                if assigned:
                                    break
                    except (OSError, RequestError):
                        result["incomplete"] = True
                    else:
                        if assigned:
                            person_id = assigned
                    if not person_id or records.people.get(person_id, {}).get(
                        "removed"
                    ):
                        continue
                    candidate_digest, candidate_data = _evidence_input(candidate_stream)
                    key = _key(source_digest, candidate_digest, panel_version)
                    cached = cache.get(key)
                    evidence = cached or compare(
                        source_calls, fingerprint(candidate_data, panels)
                    )
                if evidence is None:
                    raise InsufficientData
            except (OSError, EOFError, ValueError, RequestError, zlib.error):
                result["incomplete"] = True
                continue
            if cached is None:
                cache.put(key, evidence)
            result["compared"] += 1
            if evidence.similar:
                match: LibrarySuggestionEvidence = {
                    "person_id": person_id,
                    "confidence": "strong_similarity",
                    "shared_sites": evidence.shared_sites,
                    "chromosomes": evidence.chromosomes,
                    "relatedness": evidence.relatedness,
                    "opposing_genotypes": evidence.ibs0,
                }
                previous = matches.get(person_id)
                if previous is None or _rank(match) < _rank(previous):
                    matches[person_id] = match
        result["matches"] = sorted(matches.values(), key=_rank)
        if len(matches) > 1:
            result["status"] = "ambiguous"
        elif matches:
            result["status"] = "match"
        elif result["compared"] and not result["incomplete"]:
            result["status"] = "no_match"
        return cache


def _rank(evidence: LibrarySuggestionEvidence) -> tuple[float, int, str]:
    return -evidence["relatedness"], -evidence["shared_sites"], evidence["person_id"]


def resolve_request_reference(request: ComparisonRequest) -> str | None:
    """Resolve ``reference`` from the active config layers when omitted."""
    existing = request.get("reference")
    if existing is not None:
        return existing
    from wgsextract_cli.core.config import scoped_config, settings

    raw_cfg = request.get("config_path")
    cfg_path = (
        Path(str(raw_cfg)) if isinstance(raw_cfg, str) and raw_cfg.strip() else None
    )
    raw_ws = request.get("workspace_dir")
    ws_dir = Path(str(raw_ws)) if isinstance(raw_ws, str) and raw_ws.strip() else None
    with scoped_config(cfg_path, workspace_dir=ws_dir):
        ref_val = settings.get("reference_library")
        resolved = str(ref_val) if ref_val else None
    request["reference"] = resolved
    return resolved


def main(source: BinaryIO = sys.stdin.buffer) -> None:
    # Read the cached mount table before tightening RLIMIT_AS: on macOS
    # StorageInspector invokes /sbin/mount, which should not run under the
    # worker's virtual-address cap.
    storage = StorageInspector()
    if sys.platform != "win32":
        import resource

        # The parser and state limits also apply on Windows, where RLIMIT_AS
        # is not available. No subprocesses or external tool downloads run
        # after this point.
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = 512 << 20 if sys.platform == "darwin" else 256 << 20
        if sys.platform == "darwin":
            import psutil

            # Darwin counts large system mappings already present at startup
            # and reserves large virtual malloc magazines. Allow bounded
            # additional virtual address space above the startup baseline.
            limit += psutil.Process().memory_info().vms
        if soft != resource.RLIM_INFINITY:
            limit = min(limit, soft)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    request: ComparisonRequest = json.load(source)
    if not request.get("panels"):
        from wgsextract_cli.core.somalier_resources import SITES

        request["panels"] = [
            {"build": build, "name": item.name, "sha256": item.sha256}
            for (build, prefixed), item in SITES.items()
            if prefixed
        ]
    resolve_request_reference(request)
    result = empty_suggestion()
    try:
        cache = _compare(request, result, storage=storage)
        if cache is not None:
            cache.save()
    except RequestError as error:
        print(json.dumps({"error": [error.status, error.code, str(error)]}))
        return
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
