"""The SQLite summary index is derived from the durable job records."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from time import time_ns as _time_ns
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.core.settings_schema import (
    DEFAULT_JOB_HISTORY_MAX_BYTES,
    DEFAULT_JOB_HISTORY_MIN_JOBS,
)
from wgsextract_cli.policy import load_default_policy

from .coverage_results import Source, coverage_receipt, current_digest
from .download_jobs import is_download
from .guided_results import source_paths
from .job_record import (
    FINISHED,
    Job,
    append_completion_notes,
    job_timestamp,
    read_record,
    save_record,
)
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
_SCHEMA_VERSION = 3
_RACY_CTIME_NS = 100_000_000
_NEWEST = "finished DESC, record_mtime DESC, id DESC"
_OLDEST = "finished, record_mtime, id"
_JOB_LIMITS = load_default_policy().limits.jobs
_JOB_ID = re.compile(r"[A-Za-z0-9-]+")
MAX_JOB_ID_LENGTH = _JOB_LIMITS.max_job_id_length
MAX_HISTORY_REMOVE_IDS = _JOB_LIMITS.max_history_remove_ids
REMOVE_BUSY_TIMEOUT_SECONDS = 10.0


def _normalize_scope_paths(items: Iterable[str]) -> list[list[str]]:
    return [
        [
            os.path.normcase(os.path.abspath(expanded)),
            os.path.normcase(os.path.realpath(expanded)),
        ]
        for item in items
        for expanded in (os.path.expanduser(item),)
    ]


def _allowed_fingerprint(
    raw: Iterable[str] | None,
    files: Iterable[str] = (),
) -> str:
    payload: dict[str, object] = {
        "roots": None if raw is None else _normalize_scope_paths(raw),
        "files": _normalize_scope_paths(files),
    }
    encoded = json.dumps(payload, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _record_stat_token(info: os.stat_result) -> str:
    return (
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:"
        f"{info.st_mtime_ns}:{info.st_ctime_ns}"
    )


def _file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _rerun_content_token(path: Path) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    except OSError:
        return "err"
    if not stat.S_ISREG(info.st_mode):
        return ""
    digest = _file_sha256(path)
    return digest if digest is not None else "err"


def _needs_content_check(info: os.stat_result, indexed_ns: int, now_ns: int) -> bool:
    return (
        os.name == "nt"
        or sys.platform == "win32"
        or info.st_ino == 0
        or (now_ns - info.st_ctime_ns) < _RACY_CTIME_NS
        or (indexed_ns - info.st_ctime_ns) < _RACY_CTIME_NS
    )


def _scan_job_files(
    directory: Path,
) -> tuple[dict[str, os.stat_result], dict[str, os.stat_result], dict[str, int]]:
    """Collect regular ``.json``, ``.rerun`` and ``.log`` stats in one scandir pass."""
    records: dict[str, os.stat_result] = {}
    reruns: dict[str, os.stat_result] = {}
    logs: dict[str, int] = {}
    try:
        with os.scandir(directory) as listing:
            for entry in listing:
                name = entry.name
                if name.endswith(".json"):
                    job_id = name[:-5]
                    target = "json"
                elif name.endswith(".rerun"):
                    job_id = name[:-6]
                    target = "rerun"
                elif name.endswith(".log"):
                    job_id = name[:-4]
                    target = "log"
                else:
                    continue
                if not _JOB_ID.fullmatch(job_id):
                    continue
                try:
                    info = (
                        Path(entry.path).lstat()
                        if sys.platform == "win32"
                        else entry.stat(follow_symlinks=False)
                    )
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if target == "json":
                    records[job_id] = info
                elif target == "rerun":
                    reruns[job_id] = info
                else:
                    logs[job_id] = info.st_size
    except FileNotFoundError:
        pass
    return records, reruns, logs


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
        allowed_files: Iterable[str] | Callable[[], Iterable[str]] = (),
    ) -> None:
        self.directory = directory
        self.policy = policy
        self.path = directory / "summaries.sqlite"
        self._lock = threading.Lock()
        self._scope_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, Job] = {}
        if callable(allowed) or callable(allowed_files):
            scope_cache: (
                tuple[
                    tuple[tuple[str, ...] | None, tuple[str, ...]],
                    str,
                    PathResolver,
                ]
                | None
            ) = None
            static_roots = None if callable(allowed) else tuple(allowed)
            static_files = None if callable(allowed_files) else tuple(allowed_files)

            def current_scope() -> tuple[str, PathResolver]:
                nonlocal scope_cache
                raw_roots = allowed() if callable(allowed) else static_roots
                current_roots = None if raw_roots is None else tuple(raw_roots)
                current_files = (
                    tuple(allowed_files())
                    if callable(allowed_files)
                    else (static_files or ())
                )
                key = (current_roots, current_files)
                with self._scope_lock:
                    cached = scope_cache
                    if cached is None or cached[0] != key:
                        cached = (
                            key,
                            _allowed_fingerprint(current_roots, current_files),
                            lineage_path_resolver(
                                current_roots or (), files=current_files
                            ),
                        )
                        scope_cache = cached
                    return cached[1], cached[2]

            def resolve(value: str, root: str | None = None) -> str | None:
                return self._current_scope()[1](value, root)

            self._current_scope: Callable[[], tuple[str, PathResolver]] = current_scope
            self._resolve: PathResolver = resolve
        else:
            allowed_tuple = tuple(allowed)
            allowed_files_tuple = tuple(allowed_files)
            fixed_fp = _allowed_fingerprint(allowed_tuple, allowed_files_tuple)
            fixed_resolver = lineage_path_resolver(
                allowed_tuple, files=allowed_files_tuple
            )
            self._current_scope = lambda: (fixed_fp, fixed_resolver)
            self._resolve = fixed_resolver
        allowed_fp, resolver = self._current_scope()
        self._alignment_verification = AlignmentVerificationCache()
        self._rerun_lock = threading.Lock()
        self._rerun_origins: set[str] = set()
        self._pending_cleanup: set[str] = set()
        # The manager holds the folder's exclusive lock during recovery.
        for path in directory.glob("*.json.retired"):
            job_id = path.name.removesuffix(".json.retired")
            if _JOB_ID.fullmatch(job_id):
                self._cleanup_retired_job(job_id)
        disk_json, disk_rerun, disk_log = _scan_job_files(directory)
        if not self._try_reconcile(
            allowed_fp, resolver, disk_json, disk_rerun, disk_log
        ):
            self._rerun_origins.clear()
            self._rebuild(allowed_fp, resolver, disk_json)

    def _recover_and_index(
        self,
        db: sqlite3.Connection,
        job_id: str,
        *,
        resolver: PathResolver,
        allowed_fp: str,
    ) -> None:
        path = self.directory / f"{job_id}.json"
        job = read_record(path)
        if job is None or job.id != job_id:
            self._delete_index_rows(db, job_id)
            return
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
            append_completion_notes(self.directory / f"{job.id}.log", job)
            save_record(self.directory, job.record())
        job.prepare_reference_identity(resolver)
        self._index(
            db,
            job,
            library_results(job, resolver),
            resolver=resolver,
            allowed_fp=allowed_fp,
        )

    def _try_reconcile(
        self,
        allowed_fp: str,
        resolver: PathResolver,
        disk_json: dict[str, os.stat_result],
        disk_rerun: dict[str, os.stat_result],
        disk_log: dict[str, int],
    ) -> bool:
        try:
            info = self.path.lstat()
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode):
            return False
        try:
            with closing(sqlite3.connect(self.path)) as db:
                version_row = db.execute("PRAGMA user_version").fetchone()
                if version_row is None or int(version_row[0]) != _SCHEMA_VERSION:
                    return False
                check_row = db.execute("PRAGMA quick_check(1)").fetchone()
                if check_row != ("ok",):
                    return False
                usage_row = db.execute("SELECT jobs FROM usage").fetchone()
                count_row = db.execute("SELECT COUNT(*) FROM jobs").fetchone()
                if (
                    usage_row is None
                    or count_row is None
                    or int(usage_row[0]) != int(count_row[0])
                ):
                    return False
                rows = db.execute(
                    "SELECT id, status, record_mtime, record_bytes, log_bytes, "
                    "rerun_of, keep_record, record_token, record_sha256, "
                    "rerun_token, indexed_ns, allowed_fp FROM jobs"
                ).fetchall()
                existing: dict[
                    str,
                    tuple[
                        str,
                        int,
                        int,
                        int,
                        str | None,
                        int,
                        str,
                        str,
                        str,
                        int,
                        str,
                    ],
                ] = {
                    row[0]: (
                        row[1],
                        row[2],
                        row[3],
                        row[4],
                        row[5],
                        row[6],
                        row[7],
                        row[8],
                        row[9],
                        row[10],
                        row[11],
                    )
                    for row in rows
                }
                now_ns = _time_ns()
                removed_ids = [jid for jid in existing if jid not in disk_json]
                changed_ids: list[str] = []
                changed_set: set[str] = set()
                for jid, json_info in disk_json.items():
                    rerun_info = disk_rerun.get(jid)
                    expected_record_bytes = json_info.st_size + (
                        rerun_info.st_size if rerun_info is not None else 0
                    )
                    expected_log_bytes = disk_log.get(jid, 0)
                    row = existing.get(jid)
                    stale = (
                        row is None
                        or row[0] not in FINISHED
                        or row[10] != allowed_fp
                        or row[1] != json_info.st_mtime_ns
                        or row[2] != expected_record_bytes
                        or row[3] != expected_log_bytes
                        or row[6] != _record_stat_token(json_info)
                        or ((rerun_info is None) != (row[8] == ""))
                    )
                    if not stale and row is not None and rerun_info is not None:
                        if (
                            _rerun_content_token(self.directory / f"{jid}.rerun")
                            != row[8]
                        ):
                            stale = True
                    if (
                        not stale
                        and row is not None
                        and _needs_content_check(json_info, row[9], now_ns)
                    ):
                        if _file_sha256(self.directory / f"{jid}.json") != row[7]:
                            stale = True
                    if stale:
                        changed_ids.append(jid)
                        changed_set.add(jid)
                # Any removed or changed child may have dropped or switched its
                # rerun origin, so re-evaluate its old parent's keep_record pin.
                recheck_origins: set[str] = set()
                for jid in removed_ids:
                    if (origin := existing[jid][4]) is not None:
                        recheck_origins.add(origin)
                for jid in changed_ids:
                    if (saved := existing.get(jid)) is not None and (
                        origin := saved[4]
                    ) is not None:
                        recheck_origins.add(origin)
                for jid, row in existing.items():
                    if jid in disk_json and jid not in changed_set:
                        if row[4] is not None:
                            self._rerun_origins.add(row[4])
                meta_row = db.execute(
                    "SELECT value FROM meta WHERE key = 'allowed_roots'"
                ).fetchone()
                meta_stale = meta_row != (allowed_fp,)
                if not removed_ids and not changed_ids:
                    missing_pin = [
                        jid
                        for jid in self._rerun_origins
                        if (saved := existing.get(jid)) is not None and not saved[5]
                    ]
                    if missing_pin or meta_stale:
                        with db:
                            if missing_pin:
                                db.executemany(
                                    "UPDATE jobs SET keep_record = 1 WHERE id = ?",
                                    ((jid,) for jid in missing_pin),
                                )
                            if meta_stale:
                                db.execute(
                                    "INSERT OR REPLACE INTO meta VALUES ('allowed_roots', ?)",
                                    (allowed_fp,),
                                )
                    return True
                with db:
                    if meta_stale:
                        db.execute(
                            "INSERT OR REPLACE INTO meta VALUES ('allowed_roots', ?)",
                            (allowed_fp,),
                        )
                    if removed_ids:
                        self._delete_index_rows_batch(db, removed_ids)
                    for jid in changed_ids:
                        if jid in existing:
                            self._delete_secondary_rows(db, jid)
                        self._recover_and_index(
                            db, jid, resolver=resolver, allowed_fp=allowed_fp
                        )
                    for origin in recheck_origins:
                        if (
                            origin in disk_json
                            and origin not in changed_set
                            and origin not in self._rerun_origins
                        ):
                            if origin in existing:
                                self._delete_secondary_rows(db, origin)
                            self._recover_and_index(
                                db, origin, resolver=resolver, allowed_fp=allowed_fp
                            )
                    if self._rerun_origins:
                        db.executemany(
                            "UPDATE jobs SET keep_record = 1 WHERE id = ?",
                            ((job_id,) for job_id in self._rerun_origins),
                        )
                return True
        except (OSError, sqlite3.Error):
            return False

    def _rebuild(
        self,
        allowed_fp: str,
        resolver: PathResolver,
        disk_json: dict[str, os.stat_result],
    ) -> None:
        self.path.unlink(missing_ok=True)
        for suffix in (".sqlite-journal", ".sqlite-wal", ".sqlite-shm"):
            self.path.with_suffix(suffix).unlink(missing_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA auto_vacuum = FULL")
            with db:
                db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
                db.execute(
                    "INSERT INTO meta VALUES ('allowed_roots', ?)", (allowed_fp,)
                )
                db.execute(
                    "CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT, summary TEXT, "
                    "detail TEXT, finished TEXT, record_mtime INTEGER, record_bytes INTEGER, "
                    "log_bytes INTEGER, keep_record INTEGER, rerun_of TEXT, "
                    "record_token TEXT, record_sha256 TEXT, rerun_token TEXT, "
                    "indexed_ns INTEGER, allowed_fp TEXT)"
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
                db.execute(
                    "CREATE TRIGGER job_insert AFTER INSERT ON jobs BEGIN "
                    "UPDATE usage SET jobs = jobs + 1, "
                    "bytes = bytes + new.record_bytes + new.log_bytes; END"
                )
                db.execute(
                    "CREATE TRIGGER job_update AFTER UPDATE ON jobs BEGIN "
                    "UPDATE usage SET bytes = bytes + new.record_bytes + new.log_bytes "
                    "- old.record_bytes - old.log_bytes; END"
                )
                db.execute(
                    "CREATE TRIGGER job_delete AFTER DELETE ON jobs BEGIN "
                    "UPDATE usage SET jobs = jobs - 1, "
                    "bytes = bytes - old.record_bytes - old.log_bytes; END"
                )
                db.execute(
                    "CREATE TABLE library_outputs (path BLOB, size INTEGER, mtime TEXT, "
                    "finished TEXT, job_id TEXT, sources TEXT, complete_sources INTEGER, "
                    "person_safe INTEGER, alignments TEXT, exact_copy INTEGER, "
                    "PRIMARY KEY (path, size, mtime, finished, job_id))"
                )
                db.execute(
                    "CREATE INDEX library_outputs_job_id ON library_outputs (job_id)"
                )
                db.execute(
                    "CREATE TABLE guided_sources (path BLOB, finished TEXT, job_id TEXT, "
                    "PRIMARY KEY (path, finished, job_id))"
                )
                db.execute(
                    "CREATE INDEX guided_sources_job_id ON guided_sources (job_id)"
                )
                db.execute(
                    "CREATE TABLE coverage_sources (path BLOB, size INTEGER, mtime TEXT, "
                    "digest TEXT, finished TEXT, record_mtime INTEGER, job_id TEXT, "
                    "coverage TEXT, PRIMARY KEY (path, size, mtime, digest, job_id))"
                )
                db.execute(
                    "CREATE INDEX coverage_sources_job_id ON coverage_sources (job_id)"
                )
                for job_id in disk_json:
                    self._recover_and_index(
                        db, job_id, resolver=resolver, allowed_fp=allowed_fp
                    )
                db.executemany(
                    "UPDATE jobs SET keep_record = 1 WHERE id = ?",
                    ((job_id,) for job_id in self._rerun_origins),
                )
                db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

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

    def _index(
        self,
        db: sqlite3.Connection,
        job: Job,
        results: list[LibraryResult],
        *,
        resolver: PathResolver,
        allowed_fp: str,
    ) -> None:
        path = self.directory / f"{job.id}.json"
        record = path.lstat()
        record_sha256 = _file_sha256(path) or ""
        indexed_ns = _time_ns()
        log = _file_stat(self.directory / f"{job.id}.log")
        rerun_path = path.with_suffix(".rerun")
        rerun = _file_stat(rerun_path)
        rerun_token = _rerun_content_token(rerun_path) if rerun is not None else ""
        keep_result = _keep_result(job)
        guided_paths = source_paths(job, resolver) if keep_result else ()
        coverage = coverage_receipt(job.view(full=True), resolver)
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
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status, "
            "summary = excluded.summary, detail = excluded.detail, finished = excluded.finished, "
            "record_mtime = excluded.record_mtime, record_bytes = excluded.record_bytes, "
            "log_bytes = excluded.log_bytes, keep_record = excluded.keep_record, "
            "rerun_of = excluded.rerun_of, record_token = excluded.record_token, "
            "record_sha256 = excluded.record_sha256, rerun_token = excluded.rerun_token, "
            "indexed_ns = excluded.indexed_ns, allowed_fp = excluded.allowed_fp",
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
                job.rerun_of,
                _record_stat_token(record),
                record_sha256,
                rerun_token,
                indexed_ns,
                allowed_fp,
            ),
        )
        db.executemany(
            "INSERT OR REPLACE INTO library_outputs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                )
                for result in results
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
                    "SELECT finished, job_id, sources, complete_sources, person_safe, alignments, exact_copy "
                    "FROM library_outputs "
                    "WHERE path = ? AND size = ? AND mtime = ? "
                    "ORDER BY finished DESC, job_id DESC LIMIT 1",
                    (os.fsencode(identity.path), identity.size, identity.mtime),
                ).fetchone()
                if row is not None:
                    (
                        finished,
                        job_id,
                        sources,
                        complete,
                        person_safe,
                        alignments,
                        exact_copy,
                    ) = row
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
                            bool(exact_copy),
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
    def _delete_secondary_rows(db: sqlite3.Connection, job_id: str) -> None:
        db.execute("DELETE FROM library_outputs WHERE job_id = ?", (job_id,))
        db.execute("DELETE FROM guided_sources WHERE job_id = ?", (job_id,))
        db.execute("DELETE FROM coverage_sources WHERE job_id = ?", (job_id,))

    @staticmethod
    def _delete_index_rows(db: sqlite3.Connection, job_id: str) -> None:
        db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        JobHistory._delete_secondary_rows(db, job_id)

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
            allowed_fp, resolver = self._current_scope()
            results = library_results(job, resolver)
            with self._lock:
                with closing(sqlite3.connect(self.path, timeout=0)) as db, db:
                    self._delete_secondary_rows(db, job.id)
                    self._index(
                        db, job, results, resolver=resolver, allowed_fp=allowed_fp
                    )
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
