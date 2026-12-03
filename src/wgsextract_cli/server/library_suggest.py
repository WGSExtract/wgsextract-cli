"""Local preview of genotype similarity; never creates a library association."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import zlib
from dataclasses import astuple
from pathlib import Path
from typing import BinaryIO, TypedDict

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.ref_library.assets import default_reference_library
from wgsextract_cli.core.storage_placement import StorageInspector

from .library import _id, list_library
from .library_browse import GenomeSelection, opened_genome
from .library_fingerprint import (
    MAX_FILE_BYTES,
    Evidence,
    InsufficientData,
    PanelResource,
    compare,
    fingerprint,
    load_panels,
)
from .library_registry import LibraryRegistry
from .operations import PathGuard, RequestError
from .transport import LibrarySuggestion, LibrarySuggestionEvidence

MAX_COMPARISONS = 6
MAX_CACHE_ENTRIES = 128
MAX_CACHE_BYTES = 64 << 10
_CACHE_VERSION = "2"


class ComparisonRequest(TypedDict):
    root: str
    path: str
    library_roots: list[str]
    browse_roots: list[str]
    registry_path: str
    reference: str | None
    panels: list[PanelResource]


def empty_suggestion() -> LibrarySuggestion:
    return {
        "status": "insufficient_data",
        "reason": None,
        "compared": 0,
        "matches": [],
        "incomplete": False,
    }


def _key(
    source: GenomeSelection, candidate: GenomeSelection, panel_version: str
) -> str:
    def stamp(item: GenomeSelection) -> str:
        info = item.info
        return f"{_id(item.path)}:{item.fingerprint}:{info.st_ctime_ns}:{info.st_ino}:{info.st_dev}"

    ordered = ":".join(sorted((stamp(source), stamp(candidate))))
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


def _compare(
    request: ComparisonRequest, result: LibrarySuggestion
) -> EvidenceCache | None:
    storage = StorageInspector()

    def local(path: Path) -> bool:
        return not is_network_path(str(path)) and storage.classify(path) is None

    roots = [root for root in request["library_roots"] if local(Path(root))]
    guard = _guard(roots)
    browse = _guard([root for root in request["browse_roots"] if local(Path(root))])
    registry = LibraryRegistry(Path(request["registry_path"]))
    with opened_genome(
        browse, request["root"], request["path"], allowed_storage=local
    ) as (source, stream):
        if source.kind != "VCF":
            result["reason"] = "unsupported_format"
            return None
        if source.info.st_size > MAX_FILE_BYTES:
            result["reason"] = "size_limit"
            return None
        reference = Path(
            request["reference"] or default_reference_library()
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
            source_calls = fingerprint(stream, panels)
        except (InsufficientData, EOFError, OSError, zlib.error):
            return None

        paths: dict[str, Path] = {}
        listed = list_library(
            guard,
            vcf_paths=paths,
            preview_allowed=local,
            preview_exclude=reference / "somalier",
        )
        candidates = sorted(
            (index, person["id"], item["id"], paths[item["id"]], item["size_bytes"])
            for person in listed["people"]
            for index, item in enumerate(person["files"])
            if paths[item["id"]] != source.path
        )
        eligible = [
            candidate for candidate in candidates if candidate[4] <= MAX_FILE_BYTES
        ]
        result["incomplete"] = (
            listed["truncated"]
            or len(eligible) != len(candidates)
            or len(eligible) > MAX_COMPARISONS
            or len(roots) != len(request["library_roots"])
        )
        state = registry.path.with_name("library-suggestion-cache.json")
        cache = EvidenceCache(
            state
            if local(state)
            and not any(state.is_relative_to(root) for root in guard.roots)
            else None
        )
        assignments = registry.preview_assignments() if local(registry.path) else {}
        panel_version = ":".join(item["sha256"] for item in request["panels"])
        matches: dict[str, LibrarySuggestionEvidence] = {}
        for _, person, file_id, path, _ in eligible[:MAX_COMPARISONS]:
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
                    key = _key(source, candidate, panel_version)
                    cached = cache.get(key)
                    evidence = cached or compare(
                        source_calls, fingerprint(candidate_stream, panels)
                    )
                if evidence is None:
                    raise InsufficientData
            except (OSError, EOFError, ValueError, RequestError, zlib.error):
                result["incomplete"] = True
                continue
            if cached is None:
                cache.put(key, evidence)
            result["compared"] += 1
            if isinstance(assignment := assignments.get(file_id), dict):
                assigned_root = assignment.get("root")
                assigned_path = assignment.get("path")
                owner = assignment.get("person")
                if (
                    isinstance(assigned_root, str)
                    and isinstance(assigned_path, str)
                    and isinstance(owner, str)
                ):
                    try:
                        with opened_genome(
                            browse, assigned_root, assigned_path, allowed_storage=local
                        ) as (registered, _):
                            if (
                                registered.path == candidate.path
                                and registered.fingerprint
                                == candidate.fingerprint
                                == assignment.get("fingerprint")
                            ):
                                person = owner
                    except (OSError, RequestError):
                        result["incomplete"] = True
            if evidence.similar:
                match: LibrarySuggestionEvidence = {
                    "person_id": person,
                    "confidence": "strong_similarity",
                    "shared_sites": evidence.shared_sites,
                    "chromosomes": evidence.chromosomes,
                    "relatedness": evidence.relatedness,
                    "opposing_genotypes": evidence.ibs0,
                }
                previous = matches.get(person)
                if previous is None or _rank(match) < _rank(previous):
                    matches[person] = match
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


def main(source: BinaryIO = sys.stdin.buffer) -> None:
    if sys.platform != "win32":
        import resource

        # The parser and state limits also apply on Windows, where RLIMIT_AS
        # is not available. No subprocesses or external tool downloads run.
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = 256 << 20
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    request: ComparisonRequest = json.load(source)
    result = empty_suggestion()
    try:
        cache = _compare(request, result)
        if cache is not None:
            cache.save()
    except RequestError as error:
        print(json.dumps({"error": [error.status, error.code, str(error)]}))
        return
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
