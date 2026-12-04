"""The SQLite summary index is derived from the durable job records."""

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Collection, Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, TypeVar

from wgsextract_cli.api._specs._server_bam import REMOVE

from .guided_results import source_path
from .job_record import Job, job_timestamp, read_record, save_record
from .library_lineage import (
    AlignmentEvidence,
    AlignmentVerificationCache,
    LibraryIdentity,
    LibraryResult,
    PathResolver,
    library_results,
    lineage_path_resolver,
)
from .transport import JobDetail, JobSummary

Listing = TypeVar("Listing", JobSummary, JobDetail)


def merge_listings(
    live: Iterable[Listing], saved: Iterable[Listing], status: str | None
) -> list[Listing]:
    # Saved terminal records can be newer than the live snapshot.
    indexed = {job["id"]: job for job in saved}
    for job in live:
        indexed.setdefault(job["id"], job)
    return sorted(
        (job for job in indexed.values() if status is None or job["status"] == status),
        key=lambda job: job["created"],
    )


class JobHistory:
    def __init__(self, directory: Path, allowed: Iterable[str]) -> None:
        self.directory = directory
        self.path = directory / "summaries.sqlite"
        self._lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, Job] = {}
        self._resolve = lineage_path_resolver(allowed)
        self._alignment_verification = AlignmentVerificationCache()
        # The manager holds the folder's exclusive lock during recovery.
        self.path.unlink(missing_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE jobs "
                "(id TEXT PRIMARY KEY, status TEXT, summary TEXT, detail TEXT)"
            )
            db.execute("CREATE INDEX jobs_status ON jobs (status)")
            db.execute(
                "CREATE TABLE library_outputs (path BLOB, size INTEGER, mtime TEXT, "
                "finished TEXT, job_id TEXT, sources TEXT, complete_sources INTEGER, "
                "person_safe INTEGER, alignments TEXT, "
                "PRIMARY KEY (path, size, mtime, finished, job_id))"
            )
            db.execute(
                "CREATE TABLE guided_sources (path BLOB, finished TEXT, job_id TEXT, "
                "PRIMARY KEY (path, finished, job_id))"
            )
            for path in directory.glob("*.json"):
                job = read_record(path)
                if job is None:
                    continue
                if not job.done:
                    job.status = "interrupted"
                    job.finished = job.finished or job_timestamp()
                    job.error = {
                        "kind": "cancelled",
                        "message": (
                            "Source removal was interrupted. Check the original path and the recovery folder before trying again."
                            if job.op == REMOVE
                            else "The server stopped before the job finished; "
                            "rerun it to resume from its completed steps."
                        ),
                    }
                    save_record(directory, job.record())
                job.prepare_reference_identity(self._resolve)
                self._index(db, job, library_results(job, self._resolve))

    def save_admitted(self, job: Job) -> None:
        """Prepare display metadata and persist a new job before publishing it."""
        job.prepare_reference_identity(self._resolve)
        save_record(self.directory, job.record())

    def _index(
        self, db: sqlite3.Connection, job: Job, results: list[LibraryResult]
    ) -> None:
        db.execute(
            "INSERT OR REPLACE INTO jobs VALUES (?, ?, ?, ?)",
            (
                job.id,
                job.status,
                json.dumps(job.summary()),
                json.dumps(job.detail()),
            ),
        )
        db.executemany(
            "INSERT OR REPLACE INTO library_outputs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    os.fsencode(result.output.path),
                    result.output.size,
                    result.output.mtime,
                    result.finished,
                    result.job_id,
                    json.dumps(result.sources),
                    result.complete_sources,
                    result.person_safe,
                    json.dumps(result.alignments),
                )
                for result in results
            ),
        )
        if (source := source_path(job, self._resolve)) is not None:
            db.execute(
                "INSERT OR REPLACE INTO guided_sources VALUES (?, ?, ?)",
                (os.fsencode(source), job.finished or "", job.id),
            )

    def guided_candidates(self, path: str) -> list[str]:
        # A terminal event can reach the client before its durable index row.
        with self._pending_lock:
            pending = tuple(self._pending.values())
        candidates = [
            (job.finished or "", job.id)
            for job in pending
            if source_path(job, self._resolve) == path
        ]
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            candidates.extend(
                db.execute(
                    "SELECT finished, job_id FROM guided_sources WHERE path = ?",
                    (os.fsencode(path),),
                )
            )
        return [job_id for _, job_id in sorted(set(candidates), reverse=True)]

    def matches_guided_alignment(
        self, record: Mapping[str, object], resolve: PathResolver
    ) -> bool:
        return self._alignment_verification.matches_single_sample(record, resolve)

    def library_results(
        self, files: Collection[LibraryIdentity]
    ) -> list[LibraryResult]:
        self._alignment_verification.retain(files)
        if not files:
            return []
        # Snapshot before reading SQLite so a racing save is in one view or both.
        with self._pending_lock:
            pending = tuple(self._pending.values())
        results = [
            row
            for job in pending
            for row in library_results(job, self._resolve)
            if row.output in files
        ]
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            find = db.cursor()
            for identity in files:
                row = find.execute(
                    "SELECT finished, job_id, sources, complete_sources, person_safe, alignments "
                    "FROM library_outputs "
                    "WHERE path = ? AND size = ? AND mtime = ? "
                    "ORDER BY finished DESC, job_id DESC LIMIT 1",
                    (os.fsencode(identity.path), identity.size, identity.mtime),
                ).fetchone()
                if row is not None:
                    finished, job_id, sources, complete, person_safe, alignments = row
                    results.append(
                        LibraryResult(
                            identity,
                            finished,
                            job_id,
                            tuple(
                                LibraryIdentity(*source)
                                for source in json.loads(sources)
                            ),
                            bool(complete),
                            bool(person_safe),
                            tuple(
                                AlignmentEvidence(LibraryIdentity(*saved), digest, kind)
                                for saved, digest, kind in json.loads(alignments)
                            ),
                        )
                    )
        return [
            result.with_verified_person_sources(
                files, self._resolve, self._alignment_verification
            )
            for result in results
        ]

    def note_finished(self, job: Job) -> None:
        # A terminal event may reach clients before the record writer runs.
        if job.status == "succeeded" and job.result:
            with self._pending_lock:
                self._pending[job.id] = job

    def summaries(self, status: str | None) -> list[JobSummary]:
        return self._rows("summary", status)

    def details(self, status: str | None) -> list[JobDetail]:
        return self._rows("detail", status)

    def _rows(
        self, column: Literal["summary", "detail"], status: str | None
    ) -> list[Any]:
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            rows = (
                db.execute(f"SELECT {column} FROM jobs")
                if status is None
                else db.execute(
                    f"SELECT {column} FROM jobs WHERE status = ?", (status,)
                )
            )
            return [json.loads(document) for (document,) in rows]

    def save(self, job: Job) -> bool:
        try:
            save_record(self.directory, job.record())
        except OSError as e:
            logging.warning(f"Could not save job {job.id}'s record: {e}")
            return False
        try:
            results = library_results(job, self._resolve)
            with self._lock, closing(sqlite3.connect(self.path, timeout=0)) as db, db:
                self._index(db, job, results)
        except (OSError, sqlite3.Error) as e:
            logging.warning(f"Could not list job {job.id}: {e}")
            return False
        with self._pending_lock:
            self._pending.pop(job.id, None)
        return True
