"""Server-local assignments for library files; the source folders stay untouched."""

import json
import threading
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from wgsextract_cli.core.atomic_output import atomic_write

from .library import _id, list_library
from .library_browse import genome_selection
from .operations import PathGuard, RequestError
from .transport import Library, LibraryFile, LibraryPerson, LibraryRegistration

MAX_ASSIGNMENTS = 2_000
_PREVIEW_REGISTRY_LIMIT = 4 << 20


class Assignment(TypedDict):
    root: str
    path: str
    person: str
    name: str
    fingerprint: str


def _registration_values(value: object) -> dict[str, str]:
    if (
        not isinstance(value, dict)
        or set(value) not in ({"root", "path", "person_id"}, {"root", "path", "name"})
        or any(
            not isinstance(item, str) or not item or len(item) > 4096
            for item in value.values()
        )
    ):
        raise RequestError(400, "usage", "Invalid genome selection.")
    return cast("dict[str, str]", value)


class LibraryRegistry:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()

    def _read(self) -> dict[str, Assignment]:
        try:
            data: dict[str, Assignment] = json.loads(
                self.path.read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            return {}
        return data

    def preview_assignments(self) -> dict[str, Assignment]:
        # The comparison worker shares the atomically published registry, not
        # the HTTP process's lock. Never read unbounded local state.
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(_PREVIEW_REGISTRY_LIMIT + 1)
            if len(raw) <= _PREVIEW_REGISTRY_LIMIT:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return cast("dict[str, Assignment]", data)
        except (OSError, ValueError, RecursionError):
            pass
        return {}

    def snapshot(self, guard: PathGuard, browse_guard: PathGuard) -> Library:
        scanned = list_library(guard)
        with self.lock:
            assignments = self._read()
        return self._combine(scanned, assignments, browse_guard)

    def _combine(
        self,
        scanned: Library,
        assignments: dict[str, Assignment],
        guard: PathGuard,
    ) -> Library:
        people = {person["id"]: person for person in scanned["people"]}
        files = {
            file["id"]: file for person in people.values() for file in person["files"]
        }
        added: dict[str, str] = {}
        for file_id, assignment in assignments.items():
            try:
                chosen = genome_selection(guard, assignment["root"], assignment["path"])
                if _id(chosen.path) != file_id or chosen.fingerprint != assignment.get(
                    "fingerprint"
                ):
                    continue
                file = files.get(file_id)
                if file is None:
                    file = LibraryFile(
                        id=file_id,
                        name=chosen.path.name,
                        kind=chosen.kind,
                        status="ready",
                        size_bytes=chosen.info.st_size,
                    )
                person_id = assignment["person"]
                if person_id not in people:
                    people[person_id] = LibraryPerson(
                        id=person_id, name=assignment["name"], files=[]
                    )
                if not any(
                    item["id"] == file_id for item in people[person_id]["files"]
                ):
                    people[person_id]["files"].append(file)
                added[file_id] = person_id
            except (OSError, RequestError):
                continue
        for person in people.values():
            person["files"] = sorted(
                (
                    file
                    for file in person["files"]
                    if added.get(file["id"], person["id"]) == person["id"]
                ),
                key=lambda file: (file["name"].casefold(), file["id"]),
            )
        scanned["people"] = sorted(
            (person for person in people.values() if person["files"]),
            key=lambda person: (person["name"].casefold(), person["id"]),
        )
        return scanned

    def register(
        self, parameters: object, guard: PathGuard, browse_guard: PathGuard
    ) -> LibraryRegistration:
        data = _registration_values(parameters)
        selection = genome_selection(browse_guard, data["root"], data["path"])
        file_id = _id(selection.path)
        person_id, name = data.get("person_id"), data.get("name", "").strip()
        if not person_id and (
            not name or len(data["name"]) > 120 or not name.isprintable()
        ):
            raise RequestError(
                400,
                "usage",
                "Choose a person or enter a name of at most 120 characters.",
            )
        scanned = list_library(guard) if person_id else None
        with self.lock:
            assignments = self._read()
            if file_id not in assignments and len(assignments) >= MAX_ASSIGNMENTS:
                raise RequestError(
                    409, "conflict", "This library has reached its assignment limit."
                )
            if person_id and scanned:
                people = self._combine(scanned, assignments, browse_guard)["people"]
                person = next(
                    (person for person in people if person["id"] == person_id), None
                )
                if not person:
                    raise RequestError(
                        404, "not_found", "This person is no longer available."
                    )
                name = person["name"]
            elif (
                (current := assignments.get(file_id))
                and current["name"] == name
                and current.get("fingerprint") == selection.fingerprint
            ):
                # If the response was lost, retrying this association keeps the same ID.
                person_id = current["person"]
            else:
                person_id = uuid4().hex
            current_selection = genome_selection(
                browse_guard, data["root"], data["path"]
            )
            if selection.fingerprint != current_selection.fingerprint:
                raise RequestError(
                    409, "file_changed", "The genome file changed; choose it again."
                )
            assignments[file_id] = {
                "root": data["root"],
                "path": data["path"],
                "person": person_id,
                "name": name,
                "fingerprint": selection.fingerprint,
            }
            atomic_write(
                self.path, (json.dumps(assignments, sort_keys=True) + "\n").encode()
            )
        return {"person_id": person_id, "file_id": file_id}
