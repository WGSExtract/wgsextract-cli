"""The SQLite summary index is derived from the durable job records."""

import json
import logging
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from wgsextract_cli.api._specs._server_bam import REMOVE

from .job_record import Job, job_timestamp, read_record, save_record
from .transport import JobSummary


class JobHistory:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "summaries.sqlite"
        self._lock = threading.Lock()
        # The manager holds the folder's exclusive lock during recovery.
        self.path.unlink(missing_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT, summary TEXT)"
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
            "INSERT OR REPLACE INTO jobs (id, status, summary) VALUES (?, ?, ?)",
            (job.id, job.status, json.dumps(job.summary())),
        )

    def summaries(self, status: str | None) -> list[JobSummary]:
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            rows = (
                db.execute("SELECT summary FROM jobs")
                if status is None
                else db.execute("SELECT summary FROM jobs WHERE status = ?", (status,))
            )
            return [json.loads(summary) for (summary,) in rows]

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
