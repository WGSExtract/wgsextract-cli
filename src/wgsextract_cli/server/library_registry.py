"""Server-local assignments for library files; the source folders stay untouched."""

import json
import threading
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from wgsextract_cli.core.atomic_output import atomic_write

from .library import _id, _kind, list_library
from .library_browse import genome_selection
from .operations import PathGuard, RequestError
from .transport import Library, LibraryFile, LibraryPerson, LibraryRegistration

MAX_ASSIGNMENTS = 2_000


class Assignment(TypedDict):
    root: str
    path: str
    person: str
    name: str


def selection_values(value: object, fields: set[str]) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) - fields or any(
        not isinstance(item, str) or not item or len(item) > 4096
        for item in value.values()
    ):
        raise RequestError(400, "usage", "Invalid genome selection.")
    if not value.get("root") or not value.get("path"):
        raise RequestError(400, "usage", "Choose a genome file.")
    return cast("dict[str, str]", value)


class LibraryRegistry:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()

    def _read(self) -> dict[str, Assignment]:
        try:
            data: dict[str, Assignment] = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return data

    def snapshot(
        self, guard: PathGuard, browse_guard: PathGuard, *, locations: dict[str, Path] | None = None
    ) -> Library:
        scanned = list_library(guard, locations=locations)
        with self.lock:
            assignments = self._read()
        return self._combine(scanned, assignments, browse_guard, locations=locations)

    def _combine(
        self, scanned: Library, assignments: dict[str, Assignment], guard: PathGuard,
        *, locations: dict[str, Path] | None = None,
    ) -> Library:
        people = {person["id"]: person for person in scanned["people"]}
        files = {
            file["id"]: file
            for person in people.values()
            for file in person["files"]
        }
        added: dict[str, str] = {}
        for file_id, assignment in assignments.items():
            try:
                chosen = genome_selection(guard, assignment["root"], assignment["path"])
                if _id(chosen) != file_id:
                    continue
                file = files.get(file_id)
                if file is None:
                    kind = _kind(chosen)
                    if kind is None:
                        continue
                    file = LibraryFile(
                        id=file_id,
                        name=chosen.name,
                        kind=kind,
                        status="ready",
                        size_bytes=chosen.stat().st_size,
                    )
                person_id = assignment["person"]
                if person_id not in people:
                    people[person_id] = LibraryPerson(
                        id=person_id, name=assignment["name"], files=[]
                    )
                if not any(item["id"] == file_id for item in people[person_id]["files"]):
                    people[person_id]["files"].append(file)
                added[file_id] = person_id
                if locations is not None:
                    locations[file_id] = chosen
            except (OSError, RequestError):
                continue
        for person in people.values():
            person["files"] = sorted(
                (file for file in person["files"] if added.get(file["id"], person["id"]) == person["id"]),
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
        data = selection_values(parameters, {"root", "path", "person_id", "name"})
        selection = genome_selection(browse_guard, data["root"], data["path"])
        file_id = _id(selection)
        person_id, name = data.get("person_id"), data.get("name", "").strip()
        if person_id and name or not person_id and (not name or len(name) > 120):
            raise RequestError(400, "usage", "Choose a person or enter a name of at most 120 characters.")
        if any(ord(ch) < 32 for ch in name):
            raise RequestError(400, "usage", "The name cannot contain control characters.")
        scanned = list_library(guard) if person_id else None
        with self.lock:
            assignments = self._read()
            if file_id not in assignments and len(assignments) >= MAX_ASSIGNMENTS:
                raise RequestError(409, "conflict", "This library has reached its assignment limit.")
            if person_id and scanned:
                people = self._combine(scanned, assignments, browse_guard)["people"]
                person = next((person for person in people if person["id"] == person_id), None)
                if not person:
                    raise RequestError(404, "not_found", "This person is no longer available.")
                name = person["name"]
            else:
                person_id = uuid4().hex
            assignments[file_id] = {
                "root": data["root"], "path": data["path"], "person": person_id, "name": name,
            }
            atomic_write(self.path, (json.dumps(assignments, sort_keys=True) + "\n").encode())
        return {"person_id": person_id, "file_id": file_id}
