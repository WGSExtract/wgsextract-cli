"""The SQLite summary index is derived from the durable job records."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.core.settings_schema import (
    DEFAULT_JOB_HISTORY_MAX_BYTES,
    DEFAULT_JOB_HISTORY_MIN_JOBS,
)

from .coverage_results import Source, coverage_receipt, current_digest
from .download_jobs import is_download
from .guided_results import source_paths
from .job_paths import check_fallback_destination, unchanged_destination
from .job_record import (
    FINISHED,
    Job,
    append_completion_notes,
    job_timestamp,
    read_record,
    save_record,
)
from .library import MAX_FILES
from .library_lineage import (
    AlignmentEvidence,
    AlignmentVerificationCache,
    LibraryIdentity,
    LibraryResult,
    PathResolver,
    library_results,
    lineage_path_resolver,
)
from .operations import RequestError
from .transport import CoverageSummary, JobDetail, JobHistoryUsage, JobSummary

if TYPE_CHECKING:
    from .jobs import JobManager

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


_PRUNE_BATCH = 64
_NEWEST = "finished DESC, record_mtime DESC, id DESC"
_OLDEST = "finished, record_mtime, id"
_JOB_ID = re.compile(r"[A-Za-z0-9-]+")
MAX_JOB_ID_LENGTH = 128
MAX_HISTORY_REMOVE_IDS = 10_000
REMOVE_BUSY_TIMEOUT_SECONDS = 10.0


def validate_job_id(job_id: object) -> str:
    if (
        not isinstance(job_id, str)
        or not job_id
        or len(job_id) > MAX_JOB_ID_LENGTH
        or not _JOB_ID.fullmatch(job_id)
    ):
        raise RequestError(400, "invalid_job_id", "Invalid job ID.")
    return os.path.normcase(job_id)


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
        for key in ("conversion", "verification", "removal")
    ):
        return True
    return (
        job.status in {"failed", "cancelled"}
        and not job.params.get("force")
        and is_download(job.op, job.params)
    )


class JobHistory:
    def __init__(
        self,
        directory: Path,
        allowed: Iterable[str] | Callable[[], Iterable[str] | None],
        policy: JobHistoryPolicy,
        *,
        fallback_root: Path | None = None,
    ) -> None:
        self.directory = directory
        self.policy = policy
        self._fallback_root = fallback_root
        self.path = directory / "summaries.sqlite"
        self._lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, Job] = {}
        if callable(allowed):
            cache: (
                tuple[tuple[str, ...] | None, Callable[[str, str | None], str | None]]
                | None
            ) = None

            def resolve(value: str, root: str | None = None) -> str | None:
                nonlocal cache
                raw = allowed()
                current = None if raw is None else tuple(raw)
                cached = cache
                if cached is None or cached[0] != current:
                    cached = (current, lineage_path_resolver(current or ()))
                    cache = cached
                return cached[1](value, root)

            self._resolve: Callable[[str, str | None], str | None] = resolve
        else:
            self._resolve = lineage_path_resolver(allowed)
        self._alignment_verification = AlignmentVerificationCache()
        self._rerun_lock = threading.Lock()
        self._rerun_origins: set[str] = set()
        self._pending_cleanup: set[str] = set()
        # The manager holds the folder's exclusive lock during recovery.
        for path in directory.glob("*.json.retired"):
            job_id = path.name.removesuffix(".json.retired")
            if _JOB_ID.fullmatch(job_id):
                self._cleanup_retired_job(job_id)
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".sqlite-journal").unlink(missing_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA auto_vacuum = FULL")
            db.execute(
                "CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT, summary TEXT, "
                "detail TEXT, finished TEXT, record_mtime INTEGER, record_bytes INTEGER, "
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
            db.execute(
                "CREATE TABLE library_outputs (path BLOB, size INTEGER, mtime TEXT, "
                "finished TEXT, job_id TEXT, sources TEXT, complete_sources INTEGER, "
                "person_safe INTEGER, alignments TEXT, exact_copy INTEGER, fallback_destination TEXT, "
                "PRIMARY KEY (path, size, mtime, finished, job_id))"
            )
            db.execute(
                "CREATE INDEX library_outputs_job_id ON library_outputs (job_id)"
            )
            db.execute(
                "CREATE TABLE guided_sources (path BLOB, finished TEXT, job_id TEXT, "
                "PRIMARY KEY (path, finished, job_id))"
            )
            db.execute("CREATE INDEX guided_sources_job_id ON guided_sources (job_id)")
            db.execute(
                "CREATE TABLE coverage_sources (path BLOB, size INTEGER, mtime TEXT, "
                "digest TEXT, finished TEXT, record_mtime INTEGER, job_id TEXT, "
                "coverage TEXT, PRIMARY KEY (path, size, mtime, digest, job_id))"
            )
            db.execute(
                "CREATE INDEX coverage_sources_job_id ON coverage_sources (job_id)"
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
                        "message": (
                            "Source removal was interrupted. Check the original path and the recovery folder before trying again."
                            if job.op == REMOVE
                            else "The server stopped before the job finished; "
                            "rerun it to resume from its completed steps."
                        ),
                    }
                    append_completion_notes(directory / f"{job.id}.log", job)
                    save_record(directory, job.record())
                job.prepare_reference_identity(self._resolve)
                self._index(db, job, self._library_results(job))
            db.executemany(
                "UPDATE jobs SET keep_record = 1 WHERE id = ?",
                ((job_id,) for job_id in self._rerun_origins),
            )

    def save_admitted(self, job: Job) -> None:
        """Prepare display metadata and persist a new job before publishing it."""
        job.prepare_reference_identity(self._resolve)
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

    def _fallback_destination(self, job: Job) -> Path | None:
        notice = job.output_fallback
        if notice is not None and job.params.get("outdir") == notice["destination"]:
            destination = Path(notice["destination"])
            with suppress(RequestError):
                check_fallback_destination(destination, self._fallback_root)
                return destination
        return None

    def _library_results(self, job: Job) -> list[tuple[LibraryResult, str | None]]:
        ordinary = library_results(job, self._resolve)
        results: list[tuple[LibraryResult, str | None]] = [
            (row, None) for row in ordinary
        ]
        if (destination := self._fallback_destination(job)) is not None:
            private = lineage_path_resolver([str(destination)])

            def output_path(path: str, expected: str | None) -> str | None:
                return self._resolve(path, expected) or private(path, expected)

            public_paths = {row.output.path for row in ordinary}
            results.extend(
                (row, str(destination))
                for row in library_results(job, self._resolve, output_path)
                if row.output.path not in public_paths
            )
        return results

    def _index(
        self,
        db: sqlite3.Connection,
        job: Job,
        results: list[tuple[LibraryResult, str | None]],
    ) -> None:
        path = self.directory / f"{job.id}.json"
        record = path.stat()
        log = _file_stat(self.directory / f"{job.id}.log")
        rerun = _file_stat(path.with_suffix(".rerun"))
        keep_result = _keep_result(job)
        guided_paths = source_paths(job, self._resolve) if keep_result else ()
        coverage = coverage_receipt(job.view(full=True), self._resolve)
        if coverage is not None and (
            coverage[1]["scope"] != "whole_file" or "mean_depth" not in coverage[1]
        ):
            coverage = None
        keep = (
            rerun is not None
            or job.batch_member
            or bool(results)
            or keep_result
            or coverage is not None
        )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status, "
            "summary = excluded.summary, detail = excluded.detail, finished = excluded.finished, "
            "record_mtime = excluded.record_mtime, record_bytes = excluded.record_bytes, "
            "log_bytes = excluded.log_bytes, keep_record = excluded.keep_record",
            (
                job.id,
                job.status,
                json.dumps(job.summary()),
                json.dumps(job.detail()),
                job.finished or job.created,
                record.st_mtime_ns,
                record.st_size + (rerun.st_size if rerun is not None else 0),
                log.st_size if log is not None else 0,
                keep,
            ),
        )
        db.executemany(
            "INSERT OR REPLACE INTO library_outputs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    result.exact_copy,
                    destination,
                )
                for result, destination in results
            ),
        )
        if guided_paths:
            db.executemany(
                "INSERT OR REPLACE INTO guided_sources VALUES (?, ?, ?)",
                (
                    (os.fsencode(source), job.finished or "", job.id)
                    for source in guided_paths
                ),
            )
        if coverage is not None:
            evidence, summary = coverage
            identity = evidence.identity
            db.execute(
                "INSERT OR REPLACE INTO coverage_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    os.fsencode(identity.path),
                    identity.size,
                    identity.mtime,
                    evidence.digest,
                    job.finished or "",
                    record.st_mtime_ns,
                    summary["job_id"],
                    json.dumps(summary),
                ),
            )

    def library_coverage(
        self, files: Collection[LibraryIdentity]
    ) -> dict[LibraryIdentity, CoverageSummary]:
        if not files:
            return {}
        with self._pending_lock:
            pending = tuple(self._pending.values())
        unpublished: dict[Source, tuple[tuple[str, int, str], CoverageSummary]] = {}
        for job in pending:
            receipt = coverage_receipt(job.view(full=True), self._resolve)
            if receipt is None:
                continue
            source, summary = receipt
            finished = job.finished or ""
            if (
                source.identity in files
                and summary["scope"] == "whole_file"
                and "mean_depth" in summary
            ):
                order = (finished, 1, summary["job_id"])
                previous = unpublished.get(source)
                if previous is None or order >= previous[0]:
                    unpublished[source] = order, summary

        candidates: dict[LibraryIdentity, set[str]] = {}
        for source in unpublished:
            candidates.setdefault(source.identity, set()).add(source.digest)
        saved: dict[Source, tuple[tuple[str, int, str], CoverageSummary]] = {}
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            for identity in files:
                rows = db.execute(
                    "SELECT digest, finished, job_id, coverage FROM ("
                    "  SELECT digest, finished, record_mtime, job_id, coverage, "
                    "    ROW_NUMBER() OVER ("
                    "      PARTITION BY digest "
                    "      ORDER BY finished DESC, record_mtime DESC, job_id DESC"
                    "    ) AS rank "
                    "  FROM coverage_sources "
                    "  WHERE path = ? AND size = ? AND mtime = ?"
                    ") WHERE rank = 1 "
                    "ORDER BY finished DESC, record_mtime DESC, job_id DESC LIMIT 16",
                    (os.fsencode(identity.path), identity.size, identity.mtime),
                )
                for digest, finished, job_id, payload in rows:
                    candidates.setdefault(identity, set()).add(digest)
                    saved[Source(identity, digest)] = (
                        (finished, 0, job_id),
                        json.loads(payload),
                    )

        summaries: dict[LibraryIdentity, CoverageSummary] = {}
        for identity, digests in candidates.items():
            digest = current_digest(identity, self._resolve)
            if digest is None or digest not in digests:
                continue
            source = Source(identity, digest)
            newest = max(
                (
                    item
                    for item in (unpublished.get(source), saved.get(source))
                    if item is not None
                ),
                key=lambda item: item[0],
            )
            summaries[identity] = newest[1]
        return summaries

    def guided_candidates(self, path: str) -> list[str]:
        # A terminal event can reach the client before its durable index row.
        with self._pending_lock:
            pending = tuple(self._pending.values())
        candidates = [
            (job.finished or "", job.id)
            for job in pending
            if path in source_paths(job, self._resolve)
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

    def _current_private_output(self, path: str, destination: str) -> bool:
        with suppress(RequestError):
            root = Path(destination)
            check_fallback_destination(root, self._fallback_root)
            file = Path(path)
            return (
                file != root
                and file.is_relative_to(root)
                and unchanged_destination(file, file)
            )
        return False

    def private_library_outputs(self) -> set[Path]:
        with self._pending_lock:
            pending = tuple(self._pending.values())
        paths = {
            Path(row.output.path)
            for job in pending
            for row, destination in self._library_results(job)
            if destination is not None
            and self._current_private_output(row.output.path, destination)
        }
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            for path, destination in db.execute(
                "SELECT DISTINCT path, fallback_destination FROM library_outputs "
                "WHERE fallback_destination IS NOT NULL LIMIT ?",
                (MAX_FILES,),
            ):
                name = os.fsdecode(path)
                if self._current_private_output(name, destination):
                    paths.add(Path(name))
        return paths

    def library_results(
        self, files: Collection[LibraryIdentity], *, desktop_session: bool = False
    ) -> list[LibraryResult]:
        self._alignment_verification.retain(files)
        if not files:
            return []
        # Snapshot before reading SQLite so a racing save is in one view or both.
        with self._pending_lock:
            pending = tuple(self._pending.values())
        results = [
            (row, destination)
            for job in pending
            for row, destination in self._library_results(job)
            if row.output in files and (destination is None or desktop_session)
        ]
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            find = db.cursor()
            for identity in files:
                rows = find.execute(
                    "SELECT finished, job_id, sources, complete_sources, person_safe, alignments, exact_copy, fallback_destination "
                    "FROM library_outputs "
                    "WHERE path = ? AND size = ? AND mtime = ? "
                    "AND (fallback_destination IS NULL OR ?) "
                    "ORDER BY finished DESC, job_id DESC",
                    (
                        os.fsencode(identity.path),
                        identity.size,
                        identity.mtime,
                        desktop_session,
                    ),
                )
                for row in rows:
                    (
                        finished,
                        job_id,
                        sources,
                        complete,
                        person_safe,
                        alignments,
                        exact_copy,
                        destination,
                    ) = row
                    if destination is not None and not self._current_private_output(
                        identity.path, destination
                    ):
                        continue
                    result = LibraryResult(
                        identity,
                        finished,
                        job_id,
                        tuple(
                            LibraryIdentity(*source) for source in json.loads(sources)
                        ),
                        bool(complete),
                        bool(person_safe),
                        tuple(
                            AlignmentEvidence(LibraryIdentity(*saved), digest, kind)
                            for saved, digest, kind in json.loads(alignments)
                        ),
                        bool(exact_copy),
                    )
                    results.append((result, destination))
                    break

        def verify(result: LibraryResult, destination: str | None) -> LibraryResult:
            if destination is None:
                resolve = self._resolve
            else:
                private_destination = destination

                def resolve(path: str, expected: str | None) -> str | None:
                    if (
                        path == result.output.path
                        and expected in (None, path)
                        and self._current_private_output(path, private_destination)
                    ):
                        return path
                    return self._resolve(path, expected)

            return result.with_verified_person_sources(
                files, resolve, self._alignment_verification
            )

        return [verify(result, destination) for result, destination in results]

    def note_finished(self, job: Job) -> None:
        # A terminal event may reach clients before the record writer runs.
        if job.status == "succeeded" and job.result:
            with self._pending_lock:
                self._pending[job.id] = job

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
    def _unlink_file(path: Path) -> bool:
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logging.warning("Could not remove retired job file %s: %s", path, e)
            return False
        return True

    def _cleanup_retired_job(self, job_id: str) -> bool:
        """Delete sidecars for a retired job, keeping ``.json.retired`` until all are gone."""
        record = self.directory / f"{job_id}.json"
        retired = record.with_suffix(".json.retired")
        try:
            record.lstat()
        except FileNotFoundError:
            has_record = False
        except OSError as e:
            logging.warning("Could not inspect job record %s: %s", record, e)
            self._pending_cleanup.add(job_id)
            return False
        else:
            has_record = True
        if has_record:
            cleaned = self._unlink_file(retired)
        else:
            log_cleaned = self._unlink_file(self.directory / f"{job_id}.log")
            rerun_cleaned = self._unlink_file(self.directory / f"{job_id}.rerun")
            if log_cleaned and rerun_cleaned:
                cleaned = self._unlink_file(retired)
            else:
                try:
                    retired.lstat()
                except FileNotFoundError:
                    with suppress(OSError):
                        retired.touch(mode=0o600)
                except OSError:
                    pass
                cleaned = False
        if cleaned:
            self._pending_cleanup.discard(job_id)
        else:
            self._pending_cleanup.add(job_id)
        return cleaned

    def _retry_pending_cleanups(self) -> None:
        for job_id in list(self._pending_cleanup):
            self._cleanup_retired_job(job_id)

    def check_saved_id(self, job_id: str) -> None:
        """Reject IDs with an existing record or pending sidecar cleanup."""
        directory = os.path.abspath(self.directory)
        record = os.path.abspath(os.path.join(directory, f"{job_id}.json"))
        if not record.startswith(directory.rstrip(os.sep) + os.sep):
            raise RequestError(
                400, "invalid_job_id", "Job ID is outside the job store."
            )
        # A record name is occupied even if it is a dangling link.
        try:
            os.lstat(record)
        except FileNotFoundError:
            with self._lock:
                if not self._pending_cleanup:
                    return
                key = os.path.normcase(job_id)
                if not any(
                    os.path.normcase(pending) == key
                    for pending in self._pending_cleanup
                ):
                    return
                self._retry_pending_cleanups()
                if not any(
                    os.path.normcase(pending) == key
                    for pending in self._pending_cleanup
                ):
                    return
            raise RequestError(
                409, "job_id_in_use", "Job ID is already in use."
            ) from None
        raise RequestError(409, "job_id_in_use", "Job ID is already in use.")

    def _prune_batch(
        self,
        db: sqlite3.Connection,
        release: Callable[[str, bool], bool],
    ) -> bool:
        self._retry_pending_cleanups()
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
                self._delete_index_rows(db, job_id)
        except sqlite3.Error:
            os.replace(retired, record)
            raise
        self._cleanup_retired_job(job_id)

    @staticmethod
    def _delete_index_rows(db: sqlite3.Connection, job_id: str) -> None:
        db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        db.execute("DELETE FROM library_outputs WHERE job_id = ?", (job_id,))
        db.execute("DELETE FROM guided_sources WHERE job_id = ?", (job_id,))
        db.execute("DELETE FROM coverage_sources WHERE job_id = ?", (job_id,))

    @staticmethod
    def _delete_index_rows_batch(
        db: sqlite3.Connection, job_ids: Collection[str]
    ) -> None:
        payload = json.dumps(list(job_ids))
        db.execute(
            "DELETE FROM jobs WHERE id IN (SELECT value FROM json_each(?))",
            (payload,),
        )
        db.execute(
            "DELETE FROM library_outputs WHERE job_id IN (SELECT value FROM json_each(?))",
            (payload,),
        )
        db.execute(
            "DELETE FROM guided_sources WHERE job_id IN (SELECT value FROM json_each(?))",
            (payload,),
        )
        db.execute(
            "DELETE FROM coverage_sources WHERE job_id IN (SELECT value FROM json_each(?))",
            (payload,),
        )

    def finished_ids(self) -> list[str]:
        with self._pending_lock:
            pending = [
                job_id
                for job_id, job in self._pending.items()
                if job.status in FINISHED
            ]
        with self._lock, closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                "SELECT id FROM jobs WHERE status IN ('succeeded', 'failed', 'cancelled', 'interrupted')"
            ).fetchall()
        return list(dict.fromkeys([*(row[0] for row in rows), *pending]))

    def _removable_targets(
        self, db: sqlite3.Connection, candidates: list[str]
    ) -> list[tuple[str, Path, bool]]:
        statuses = dict(
            db.execute(
                "SELECT id, status FROM jobs "
                "WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(candidates),),
            ).fetchall()
        )
        with self._pending_lock:
            pending_ids = {job_id for job_id in candidates if job_id in self._pending}
        targets: list[tuple[str, Path, bool]] = []
        for job_id in candidates:
            status = statuses.get(job_id)
            if status is not None and status not in FINISHED:
                continue
            record = self.directory / f"{job_id}.json"
            has_record = _file_stat(record) is not None
            if status is None and has_record:
                saved = read_record(record)
                if saved is None or saved.id != job_id or not saved.done:
                    continue
            if has_record or status is not None or job_id in pending_ids:
                targets.append((job_id, record, has_record))
        return targets

    def remove(self, job_ids: Iterable[str]) -> list[str]:
        """Remove durable history records and logs without touching output files."""
        candidates = [
            job_id for job_id in dict.fromkeys(job_ids) if _JOB_ID.fullmatch(job_id)
        ]
        if not candidates:
            with self._lock:
                self._retry_pending_cleanups()
            return []
        with (
            self._lock,
            self._rerun_lock,
            closing(sqlite3.connect(self.path)) as db,
        ):
            self._retry_pending_cleanups()
            targets = self._removable_targets(db, candidates)
            if not targets:
                return []
            target_ids = [job_id for job_id, _, _ in targets]
            retired_records: list[tuple[Path, Path]] = []
            try:
                for _, record, has_record in targets:
                    if has_record:
                        retired = record.with_suffix(".json.retired")
                        os.replace(record, retired)
                        retired_records.append((record, retired))
                with db:
                    self._delete_index_rows_batch(db, target_ids)
            except (OSError, sqlite3.Error):
                for record, retired in reversed(retired_records):
                    with suppress(OSError):
                        os.replace(retired, record)
                raise
            with self._pending_lock:
                for job_id in target_ids:
                    self._pending.pop(job_id, None)
            for job_id in target_ids:
                self._rerun_origins.discard(job_id)
                self._cleanup_retired_job(job_id)
            return target_ids

    def prune(self, release: Callable[[str, bool], bool]) -> bool:
        """Prune one bounded batch; return whether to schedule another."""
        try:
            with self._lock, closing(sqlite3.connect(self.path, timeout=0)) as db:
                return self._prune_batch(db, release)
        except (OSError, sqlite3.Error) as e:
            logging.warning("Could not prune job history: %s", e)
            return False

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
            results = self._library_results(job)
            with self._lock:
                with closing(sqlite3.connect(self.path, timeout=0)) as db, db:
                    self._index(db, job, results)
                self._retry_pending_cleanups()
        except (OSError, sqlite3.Error) as e:
            logging.warning(f"Could not list job {job.id}: {e}")
            return False
        with self._pending_lock:
            self._pending.pop(job.id, None)
        return True


def _is_active(manager: JobManager, job_id: str) -> bool:
    key = job_id.lower()
    if (
        any(existing.lower() == key for existing in manager._submitting)
        or any(existing.lower() == key for existing in manager._active)
        or any(existing.lower() == key for existing in manager._queue)
    ):
        return True
    return any(
        existing.lower() == key and not job.done
        for existing, job in manager._jobs.items()
    )


def _is_busy(manager: JobManager, job_id: str) -> bool:
    return (
        job_id in manager._launchers
        or job_id in manager._finishing
        or job_id in manager._record_readers
        or job_id in manager._saving
        or job_id in manager._unsaved
    )


def _wait_condition(
    lock: threading.Condition,
    predicate: Callable[[], bool],
    deadline: float,
) -> None:
    while predicate():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RequestError(
                409, "job_busy", "Job record is temporarily busy; try again."
            )
        lock.wait(remaining)


def _wait_for_removable(
    manager: JobManager, job_ids: list[str], deadline: float
) -> None:
    retryable = manager._unsaved.keys() & job_ids

    def busy() -> bool:
        # If a save is in flight when removal starts, give it a chance to
        # succeed before requesting a retry. Request at most one per job.
        ready = (retryable & manager._unsaved.keys()) - manager._saving
        if ready:
            retryable.difference_update(ready)
            manager._save_requested = True
            manager._lock.notify_all()
        return any(_is_busy(manager, job_id) for job_id in job_ids)

    _wait_condition(manager._lock, busy, deadline)


def _prepare_removal_targets(
    manager: JobManager,
    job_ids: list[str] | None,
    *,
    all_finished: bool,
    saved: list[str],
    deadline: float,
) -> list[str]:
    if all_finished:
        live = [job.id for job in manager._jobs.values() if job.done]
        return [
            job_id
            for job_id in dict.fromkeys([*saved, *live])
            if not _is_active(manager, job_id) and job_id not in manager._removing
        ]
    assert job_ids is not None
    _wait_condition(
        manager._lock,
        lambda: any(job_id in manager._removing for job_id in job_ids),
        deadline,
    )
    for job_id in job_ids:
        if _is_active(manager, job_id):
            raise RequestError(
                409,
                "job_active",
                f"Active job {job_id} cannot be removed from history; cancel it first.",
            )
    return job_ids


def remove_job_history(
    manager: JobManager,
    job_ids: Iterable[str] | None = None,
    *,
    all_finished: bool = False,
    strict: bool = False,
) -> list[str]:
    """Remove finished job-history records from memory and disk, never outputs."""
    saved = manager.history.finished_ids() if all_finished else []
    validated: list[str] | None = None
    if not all_finished:
        if job_ids is None:
            raise RequestError(400, "usage", "Expected job IDs to remove.")
        validated = list(dict.fromkeys(validate_job_id(job_id) for job_id in job_ids))
        if not validated or len(validated) > MAX_HISTORY_REMOVE_IDS:
            raise RequestError(
                400,
                "usage",
                f"Expected between 1 and {MAX_HISTORY_REMOVE_IDS} job IDs.",
            )

    reserved: list[str] = []
    in_memory: set[str] = set()
    deadline = time.monotonic() + REMOVE_BUSY_TIMEOUT_SECONDS
    try:
        with manager._lock:
            reserved = _prepare_removal_targets(
                manager,
                validated,
                all_finished=all_finished,
                saved=saved,
                deadline=deadline,
            )
            if not reserved:
                return []
            manager._removing.update(reserved)
            _wait_for_removable(manager, reserved, deadline)
            if all_finished:
                newly_active = [
                    job_id for job_id in reserved if _is_active(manager, job_id)
                ]
                if newly_active:
                    manager._removing.difference_update(newly_active)
                    reserved = [
                        job_id for job_id in reserved if job_id not in newly_active
                    ]
                    if not reserved:
                        return []
            else:
                for job_id in reserved:
                    if _is_active(manager, job_id):
                        raise RequestError(
                            409,
                            "job_active",
                            f"Active job {job_id} cannot be removed from history; cancel it first.",
                        )
            for job_id in reserved:
                if job_id in manager._jobs:
                    in_memory.add(job_id)
                    del manager._jobs[job_id]
                manager._prune_blocked.discard(job_id)
                if job_id in manager._finished:
                    manager._finished.remove(job_id)
        removed_all = set(manager.history.remove(reserved)) | in_memory
        removed = [job_id for job_id in reserved if job_id in removed_all]
        if strict and not removed:
            raise RequestError(404, "unknown_job", f"No job {reserved[0]!r}.")
        return removed
    finally:
        if reserved:
            with manager._lock:
                manager._removing.difference_update(reserved)
                manager._lock.notify_all()
