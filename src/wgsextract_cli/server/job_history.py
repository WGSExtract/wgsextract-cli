"""The SQLite summary index is derived from the durable job records."""

import json
import logging
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, TypeVar

from wgsextract_cli.api._specs._server_bam import REMOVE

from .job_record import Job, job_timestamp, read_record, save_record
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
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "summaries.sqlite"
        self._lock = threading.Lock()
        # The manager holds the folder's exclusive lock during recovery.
        self.path.unlink(missing_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE jobs "
                "(id TEXT PRIMARY KEY, status TEXT, summary TEXT, detail TEXT)"
            )
            db.execute("CREATE INDEX jobs_status ON jobs (status)")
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
                self._index(db, job)

    @staticmethod
    def _index(db: sqlite3.Connection, job: Job) -> None:
        db.execute(
            "INSERT OR REPLACE INTO jobs VALUES (?, ?, ?, ?)",
            (job.id, job.status, json.dumps(job.summary()), json.dumps(job.detail())),
        )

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
            with self._lock, closing(sqlite3.connect(self.path, timeout=0)) as db, db:
                self._index(db, job)
        except (OSError, sqlite3.Error) as e:
            logging.warning(f"Could not list job {job.id}: {e}")
            return False
        return True
