"""Scope-bound cache of scanned person folders with single-flight rescans."""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.person_photo import is_linked

from .library import LibraryScan
from .library_browse import canonical_library_scope
from .request_paths import PathGuard

FOLDER_INDEX_TTL_SECONDS = 30.0


@dataclass(frozen=True)
class PersonFolderEntry:
    owner: Path
    root: Path
    name: str
    dev: int
    ino: int


@dataclass(frozen=True)
class PersonFolderSnapshot:
    roots: tuple[Path, ...]
    recorded_at: float
    generation: int
    entries: dict[str, PersonFolderEntry]


def folder_entry_valid(entry: PersonFolderEntry, guard: PathGuard) -> bool:
    """Recheck that a cached person folder still exists, is allowed, and is unlinked."""
    if not guard.allows(entry.owner) or not entry.owner.is_relative_to(entry.root):
        return False
    try:
        info = entry.owner.lstat()
        real_owner = Path(os.path.realpath(entry.owner))
        real_info = real_owner.lstat()
    except OSError:
        return False
    if (
        is_linked(info)
        or not stat.S_ISDIR(info.st_mode)
        or is_linked(real_info)
        or not stat.S_ISDIR(real_info.st_mode)
        or not guard.allows(real_owner)
    ):
        return False
    return (
        info.st_dev == entry.dev
        and info.st_ino == entry.ino
        and os.path.samestat(info, real_info)
    )


class PersonFolderIndex:
    """In-memory index mapping person IDs to validated folders for a library scope."""

    def __init__(self, *, ttl_seconds: float = FOLDER_INDEX_TTL_SECONDS) -> None:
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._rescan_lock = threading.Lock()
        self._snapshot: PersonFolderSnapshot | None = None
        self._scan_generation = 0

    @property
    def entries(self) -> Mapping[str, PersonFolderEntry]:
        with self._lock:
            return dict(self._snapshot.entries) if self._snapshot is not None else {}

    def record(
        self, guard: PathGuard, scanned: LibraryScan
    ) -> dict[str, PersonFolderEntry]:
        scanned_names = {person["id"]: person["name"] for person in scanned.people}
        entries: dict[str, PersonFolderEntry] = {}
        for person_id, (owner, root) in scanned.person_folders.items():
            if not guard.allows(owner):
                continue
            try:
                info = owner.lstat()
            except OSError:
                continue
            if is_linked(info) or not stat.S_ISDIR(info.st_mode):
                continue
            entries[person_id] = PersonFolderEntry(
                owner=owner,
                root=root,
                name=scanned_names.get(person_id, owner.name),
                dev=info.st_dev,
                ino=info.st_ino,
            )
        with self._lock:
            self._scan_generation += 1
            self._snapshot = PersonFolderSnapshot(
                roots=guard.roots,
                recorded_at=time.monotonic(),
                generation=self._scan_generation,
                entries=entries,
            )
        return entries

    def evict(self, person_id: str) -> None:
        with self._lock:
            snapshot = self._snapshot
            if snapshot is not None and person_id in snapshot.entries:
                self._snapshot = PersonFolderSnapshot(
                    roots=snapshot.roots,
                    recorded_at=snapshot.recorded_at,
                    generation=snapshot.generation,
                    entries={
                        pid: entry
                        for pid, entry in snapshot.entries.items()
                        if pid != person_id
                    },
                )

    def _invalidate(self, snapshot: PersonFolderSnapshot) -> None:
        with self._lock:
            if self._snapshot is snapshot:
                self._snapshot = None

    def resolve(
        self,
        person_id: str,
        guard: PathGuard,
        *,
        scan: Callable[[PathGuard], LibraryScan],
    ) -> tuple[Path, str] | None:
        """Resolve a person's scanned folder from the scope-bound snapshot index,
        rechecking filesystem safety and coalescing concurrent rescans."""
        guard = canonical_library_scope(guard)
        now = time.monotonic()
        with self._lock:
            snapshot = self._snapshot
            seen_generation = self._scan_generation
        if (
            snapshot is not None
            and snapshot.roots == guard.roots
            and now - snapshot.recorded_at < self._ttl_seconds
            and (entry := snapshot.entries.get(person_id)) is not None
        ):
            if folder_entry_valid(entry, guard):
                return entry.owner, entry.name
            self._invalidate(snapshot)

        with self._rescan_lock:
            with self._lock:
                snapshot = self._snapshot
            if snapshot is not None and snapshot.roots == guard.roots:
                entry = snapshot.entries.get(person_id)
                if entry is not None and (
                    snapshot.generation > seen_generation
                    or time.monotonic() - snapshot.recorded_at < self._ttl_seconds
                ):
                    if folder_entry_valid(entry, guard):
                        return entry.owner, entry.name
                    self._invalidate(snapshot)
                elif entry is None and snapshot.generation > seen_generation:
                    return None

            scanned = scan(guard)
            entries = self.record(guard, scanned)
            entry = entries.get(person_id)
            if entry is None or not folder_entry_valid(entry, guard):
                return None
            return entry.owner, entry.name
