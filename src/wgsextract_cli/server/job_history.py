"""The SQLite summary index is derived from the durable job records."""

import json
import logging
import os
import re
import sqlite3
import stat
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.settings_schema import (
    DEFAULT_JOB_HISTORY_MAX_BYTES,
    DEFAULT_JOB_HISTORY_MIN_JOBS,
)

from .download_jobs import is_download
from .job_record import Job, job_timestamp, read_record, save_record
from .operations import RequestError
from .transport import JobHistoryUsage, JobSummary

_PRUNE_BATCH = 64
_NEWEST = "finished DESC, record_mtime DESC, id DESC"
_OLDEST = "finished, record_mtime, id"
_JOB_ID = re.compile(r"[A-Za-z0-9-]+")


@dataclass(frozen=True)
class JobHistoryPolicy:
    min_jobs: int = DEFAULT_JOB_HISTORY_MIN_JOBS
    max_bytes: int = DEFAULT_JOB_HISTORY_MAX_BYTES


def _file_stat(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _published_output(output: object) -> bool:
    if not isinstance(output, dict) or output.get("exists") is False:
        return False
    path = output.get("path")
    artifact = output.get("artifact")
    return bool(isinstance(path, str) and path) and not (
        isinstance(artifact, dict) and artifact.get("retained") is False
    )


def _keep_result(job: Job) -> bool:
    result = job.result or {}
    outputs = result.get("outputs")
    if isinstance(outputs, list) and any(map(_published_output, outputs)):
        return True
    details = result.get("details")
    if isinstance(details, dict) and any(
        isinstance(details.get(key), dict) and details[key]
        for key in ("conversion", "verification")
    ):
        return True
    return (
        job.status in {"failed", "cancelled"}
        and not job.params.get("force")
        and is_download(job.op, job.params)
    )


class JobHistory:
    def __init__(self, directory: Path, policy: JobHistoryPolicy) -> None:
        self.directory = directory
        self.policy = policy
        self.path = directory / "summaries.sqlite"
        self._lock = threading.Lock()
        self._rerun_lock = threading.Lock()
        self._rerun_origins: set[str] = set()
        # The manager holds the folder's exclusive lock during recovery.
        for path in directory.glob("*.json.retired"):
            if _JOB_ID.fullmatch(path.name.removesuffix(".json.retired")):
                self._discard(path)
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".sqlite-journal").unlink(missing_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA auto_vacuum = FULL")
            db.execute(
                "CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT, summary TEXT, "
                "finished TEXT, record_mtime INTEGER, record_bytes INTEGER, "
                "log_bytes INTEGER, keep_record INTEGER)"
            )
            db.execute("CREATE INDEX jobs_status ON jobs (status)")
            db.execute(
                "CREATE INDEX jobs_finished ON jobs (finished, record_mtime, id)"
            )
            db.execute(
                f"CREATE INDEX jobs_prunable ON jobs ({_OLDEST}) WHERE "
                "status != 'interrupted' AND (NOT keep_record OR log_bytes > 0)"
            )
            db.execute("CREATE TABLE usage (jobs INTEGER, bytes INTEGER)")
            db.execute("INSERT INTO usage VALUES (0, 0)")
            db.executescript(
                """
                CREATE TRIGGER job_insert AFTER INSERT ON jobs BEGIN
                    UPDATE usage SET jobs = jobs + 1,
                      bytes = bytes + new.record_bytes + new.log_bytes;
                END;
                CREATE TRIGGER job_update AFTER UPDATE ON jobs BEGIN
                    UPDATE usage SET bytes = bytes + new.record_bytes + new.log_bytes
                      - old.record_bytes - old.log_bytes;
                END;
                CREATE TRIGGER job_delete AFTER DELETE ON jobs BEGIN
                    UPDATE usage SET jobs = jobs - 1,
                      bytes = bytes - old.record_bytes - old.log_bytes;
                END;
                """
            )
            for path in directory.glob("*.json"):
                if not _JOB_ID.fullmatch(path.stem) or _file_stat(path) is None:
                    continue
                job = read_record(path)
                if job is None or job.id != path.stem:
                    continue
                if job.rerun_of is not None:
                    self._rerun_origins.add(job.rerun_of)
                if not job.done:
                    job.status = "interrupted"
                    job.finished = job.finished or job_timestamp()
                    job.error = {
                        "kind": "cancelled",
                        "message": "The server stopped before the job finished; "
                        "rerun it to resume from its completed steps.",
                    }
                    save_record(directory, job.record())
                self._index(db, job)
            db.executemany(
                "UPDATE jobs SET keep_record = 1 WHERE id = ?",
                ((job_id,) for job_id in self._rerun_origins),
            )

    def save_admitted(self, job: Job) -> None:
        if (origin := job.rerun_of) is None:
            save_record(self.directory, job.record())
            return
        with self._rerun_lock:
            if (
                not _JOB_ID.fullmatch(origin)
                or not (self.directory / f"{origin}.json").is_file()
            ):
                raise RequestError(
                    404, "unknown_job", "The previous job is no longer saved."
                )
            save_record(self.directory, job.record())
            self._rerun_origins.add(origin)

    def _index(self, db: sqlite3.Connection, job: Job) -> None:
        path = self.directory / f"{job.id}.json"
        record = path.stat()
        log = _file_stat(self.directory / f"{job.id}.log")
        rerun = _file_stat(path.with_suffix(".rerun"))
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status, "
            "summary = excluded.summary, finished = excluded.finished, "
            "record_mtime = excluded.record_mtime, record_bytes = excluded.record_bytes, "
            "log_bytes = excluded.log_bytes, keep_record = excluded.keep_record",
            (
                job.id,
                job.status,
                json.dumps(job.summary()),
                job.finished or job.created,
                record.st_mtime_ns,
                record.st_size + (rerun.st_size if rerun is not None else 0),
                log.st_size if log is not None else 0,
                rerun is not None or _keep_result(job),
            ),
        )

    @staticmethod
    def _usage(db: sqlite3.Connection) -> tuple[int, int]:
        count, size = db.execute("SELECT jobs, bytes FROM usage").fetchone()
        return int(count), int(size)

    def usage(self) -> JobHistoryUsage:
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            count, size = self._usage(db)
            return {
                "jobs": count,
                "bytes": size + self.path.stat().st_size,
                "min_jobs": self.policy.min_jobs,
                "max_bytes": self.policy.max_bytes,
            }

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logging.warning("Could not remove retired job record %s: %s", path, e)

    def _prune_batch(
        self,
        db: sqlite3.Connection,
        release: Callable[[str, bool], bool],
    ) -> bool:
        jobs, size = self._usage(db)
        if jobs <= self.policy.min_jobs or (
            size + self.path.stat().st_size <= self.policy.max_bytes
        ):
            return False
        cutoff = None
        if self.policy.min_jobs:
            cutoff = db.execute(
                f"SELECT {_OLDEST} FROM jobs WHERE status != 'interrupted' "
                f"ORDER BY {_NEWEST} LIMIT 1 OFFSET ?",
                (self.policy.min_jobs - 1,),
            ).fetchone()
            if cutoff is None:
                return False

        before_cutoff = f"AND ({_OLDEST}) < (?, ?, ?)" if cutoff is not None else ""
        candidates = db.execute(
            "SELECT id, record_bytes, log_bytes, keep_record FROM jobs "
            "WHERE status != 'interrupted' AND (NOT keep_record OR log_bytes > 0) "
            f"{before_cutoff} ORDER BY {_OLDEST} LIMIT ?",
            (*(cutoff or ()), _PRUNE_BATCH),
        ).fetchall()
        records = logs = freed = newly_pinned = 0
        for job_id, record_bytes, log_bytes, keep_record in candidates:
            if size + self.path.stat().st_size <= self.policy.max_bytes:
                break
            with self._rerun_lock:
                pinned = job_id in self._rerun_origins
                remove_record = not (keep_record or pinned)
                if not release(job_id, remove_record):
                    continue
                try:
                    (self.directory / f"{job_id}.log").unlink(missing_ok=True)
                    if remove_record:
                        self._retire(db, job_id)
                    else:
                        with db:
                            db.execute(
                                "UPDATE jobs SET keep_record = 1, log_bytes = 0 WHERE id = ?",
                                (job_id,),
                            )
                        newly_pinned += not keep_record
                except (OSError, sqlite3.Error) as e:
                    logging.warning("Could not prune job %s: %s", job_id, e)
                    break
            reclaimed = log_bytes + (record_bytes if remove_record else 0)
            size -= reclaimed
            freed += reclaimed
            logs += bool(log_bytes)
            records += remove_record
        if records or logs:
            logging.info(
                "Pruned job history: %d records and %d logs (%d bytes).",
                records,
                logs,
                freed,
            )
        return len(candidates) == _PRUNE_BATCH and bool(records or logs or newly_pinned)

    def _retire(self, db: sqlite3.Connection, job_id: str) -> None:
        record = self.directory / f"{job_id}.json"
        retired = record.with_suffix(".json.retired")
        # The rename is the durable deletion point. After a crash the index
        # is rebuilt from live records and the retired file is discarded.
        os.replace(record, retired)
        try:
            with db:
                db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        except sqlite3.Error:
            os.replace(retired, record)
            raise
        self._discard(retired)

    def prune(self, release: Callable[[str, bool], bool]) -> bool:
        """Prune one bounded batch; return whether to schedule another."""
        try:
            with self._lock, closing(sqlite3.connect(self.path, timeout=0)) as db:
                return self._prune_batch(db, release)
        except (OSError, sqlite3.Error) as e:
            logging.warning("Could not prune job history: %s", e)
            return False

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
