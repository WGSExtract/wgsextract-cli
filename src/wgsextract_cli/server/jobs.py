"""Jobs: each request runs in its own worker process, so long operations run in
the background, can be cancelled, and survive in the job list across server
restarts.

A job's record is ``<state>/server/jobs/<id>.json``, its worker's log
``<id>.log``. The worker (``python -m wgsextract_cli.server.worker``) reads
the request from stdin, writes progress and the result as JSON lines to
stdout, and cancels the operation when it reads ``cancel`` or stdin closes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TextIO, cast

from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.workspace_activity import WorkspaceLease, hold_workspace

from . import job_paths
from .conversion_jobs import ConversionJobs
from .disk_reservations import ReservationLedger, estimate_job_disk
from .job_admission import job_admission
from .job_history import (
    JobHistory,
    JobHistoryPolicy,
    Listing,
    merge_listings,
    remove_job_history,
)
from .job_ids import (
    check_job_id,
    check_memory_id,
    claim_submission_id,
    is_submitting,
    reserve_job_id,
)
from .job_origin import start_log
from .job_queue import (
    AnalysisBatch,
    cancel_after_missing_data,
    describe_queue,
    publish_batch,
    pump,
)
from .job_record import (
    FINISHED,
    Job,
    JobSnapshot,
    append_completion_notes,
    read_record,
    save_record,
)
from .job_record import job_timestamp as _now
from .job_record import write_private_json as write_private_json
from .job_waits import job_events, wait_for_job
from .library_active import SourceStamp, preferred_active_sources, realign_source
from .online_only_approval import approval_path_key
from .operations import REFERENCE_REMOVAL, Operation, PathGuard, RequestError, find
from .preflight_callers import CALLER_OPERATIONS
from .shutdown import ServerShutdown, WorkspaceCleanup
from .transport import (
    JobDetail,
    JobError,
    JobEvent,
    JobHistoryUsage,
    JobInvocation,
    JobOrigin,
    JobProgress,
    JobSummary,
    Status,
)
from .worker_process import (
    discard_worker,
    release_worker,
    spawn_worker,
    stop_worker,
    unexpected_exit,
)

SERVER_STOPPED = (
    "Stopped because WGS Extract shut down or restarted before the job finished. "
    "Run it again."
)

# Other Library batch analyses run singly through the ordinary job endpoint.
_SINGLE_BATCH_ANALYSES = frozenset(
    {"ancestry/admixture", "info/coverage-sample", "info"}
)

MAX_FINISHED_JOBS = 128

# How long a cancelled worker may take to stop its tools and write its
# manifest before it is killed.
CANCEL_GRACE_SECONDS = 30.0
SHUTDOWN_FLUSH_SECONDS = 5.0
# A cancelled job's exit code, however it stopped: as for Ctrl-C on the CLI.
CANCELLED_EXIT_CODE = 130


def _restrict_windows_directory(directory: Path) -> None:
    """Apply a protected owner-only DACL on NTFS/ReFS volumes (best-effort)."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    local_free = kernel32.LocalFree
    local_free.argtypes = (ctypes.c_void_p,)
    local_free.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    current_process = kernel32.GetCurrentProcess
    current_process.argtypes = ()
    current_process.restype = wintypes.HANDLE

    open_token = advapi32.OpenProcessToken
    open_token.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    open_token.restype = wintypes.BOOL
    token_info = advapi32.GetTokenInformation
    token_info.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    token_info.restype = wintypes.BOOL
    sid_to_string = advapi32.ConvertSidToStringSidW
    sid_to_string.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    sid_to_string.restype = wintypes.BOOL
    string_to_sd = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    string_to_sd.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    string_to_sd.restype = wintypes.BOOL
    get_sd_dacl = advapi32.GetSecurityDescriptorDacl
    get_sd_dacl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    )
    get_sd_dacl.restype = wintypes.BOOL
    set_named_security = advapi32.SetNamedSecurityInfoW
    set_named_security.argtypes = (
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    set_named_security.restype = wintypes.DWORD

    token_query = 0x0008
    token_user = 1
    sddl_revision_1 = 1
    se_file_object = 1
    dacl_security_information = 0x00000004
    protected_dacl_security_information = 0x80000000

    token = wintypes.HANDLE()
    if not open_token(current_process(), token_query, ctypes.byref(token)):
        logging.warning(
            "Could not open process token to restrict %s (error %s)",
            directory,
            ctypes.get_last_error(),
        )
        return
    sd = ctypes.c_void_p()
    sid_text_ptr = ctypes.c_void_p()
    try:
        size = wintypes.DWORD()
        token_info(token, token_user, None, 0, ctypes.byref(size))
        if not size.value:
            return
        buf = ctypes.create_string_buffer(size.value)
        if not token_info(token, token_user, buf, size, ctypes.byref(size)):
            return
        user = _SidAndAttributes.from_buffer(buf)
        if not sid_to_string(user.sid, ctypes.byref(sid_text_ptr)):
            return
        if sid_text_ptr.value is None:
            return
        user_sid = ctypes.wstring_at(sid_text_ptr.value)
        sddl = f"D:P(A;OICI;FA;;;{user_sid})"
        if not string_to_sd(sddl, sddl_revision_1, ctypes.byref(sd), None):
            return
        dacl_present = wintypes.BOOL()
        dacl_defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if (
            not get_sd_dacl(
                sd,
                ctypes.byref(dacl_present),
                ctypes.byref(dacl),
                ctypes.byref(dacl_defaulted),
            )
            or not dacl_present.value
        ):
            return
        result = set_named_security(
            str(directory),
            se_file_object,
            dacl_security_information | protected_dacl_security_information,
            None,
            None,
            dacl,
            None,
        )
        if result != 0:
            logging.warning(
                "Could not restrict Windows ACL on %s (error %s)", directory, result
            )
    except OSError as error:
        logging.warning("Could not restrict Windows ACL on %s: %s", directory, error)
    finally:
        if sd.value is not None:
            local_free(sd)
        if sid_text_ptr.value is not None:
            local_free(sid_text_ptr)
        close_handle(token)


def ensure_private_directory(directory: Path) -> None:
    """Create ``directory`` and restrict permissions to the current user."""
    if sys.platform != "win32":
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        return
    directory.mkdir(parents=True, exist_ok=True)
    _restrict_windows_directory(directory)


@dataclass
class _Worker:
    process: subprocess.Popen[str]
    stdin_lock: threading.Lock = field(default_factory=threading.Lock)


class JobManager:
    """Starts, tracks and cancels jobs. Thread-safe.

    Queries start at once; analysis and downloads have independent limits.
    Jobs writing to the same folder run one at a time across lanes,
    since commands save fixed file names there. One manager owns a job folder
    at a time (an exclusive lock), so no two servers share their jobs.
    """

    _pump = pump
    publish_batch = publish_batch
    remove_history = remove_job_history
    wait = wait_for_job
    events = job_events
    check_job_id = check_job_id
    reserve_job_id = reserve_job_id
    is_submitting = is_submitting
    _check_memory_id = check_memory_id

    def __init__(
        self,
        directory: Path,
        *,
        config_path: Path | None,
        max_jobs: int = 1,
        max_downloads: int = 3,
        history_policy: JobHistoryPolicy | None = None,
        debug: bool = False,
        default_outdir: str | None = None,
        allowed: Iterable[str | os.PathLike[str]] | None = None,
        catalog_root: Path | None = None,
        worker_command: list[str] | None = None,
        card: bool | None = None,
        network: str | None = None,
        allow_large_download: bool = False,
        ephemeral: bool = False,
        remove_discovery: Callable[[], None] | None = None,
        owner_lock_timeout: float = 0.0,
    ) -> None:
        from wgsextract_cli.core.working_copies import working_copy_overrides

        self.directory = directory
        self.allowed = None if allowed is None else [os.fspath(a) for a in allowed]
        self.catalog_root = catalog_root
        self.default_outdir = default_outdir
        self.config_path = config_path
        self.working_copy_overrides = working_copy_overrides()
        self.max_jobs = max(1, max_jobs)
        self.max_downloads = max(1, max_downloads)
        self.debug = debug
        self.card = card  # each job's result card; None: as config.toml says
        self.network = network
        self.allow_large_download = allow_large_download
        self.worker_command = worker_command or [
            sys.executable,
            "-m",
            "wgsextract_cli.server.worker",
        ]
        self._lock = threading.Condition()
        self._jobs: dict[str, Job] = {}
        self._submitting: set[str] = set()
        self._conversions = ConversionJobs()
        self._record_readers: Counter[str] = Counter()
        self._finished: deque[str] = deque()
        self._queue: list[str] = []
        self._active: dict[str, _Worker | None] = {}
        self._launchers: set[str] = set()
        # Folders each queued or running job writes in, for _pump.
        self._writes: dict[str, frozenset[str]] = {}
        self._realign_inputs: dict[str, SourceStamp] = {}
        self.disk_reservations = ReservationLedger()
        self._workspace_leases: dict[str, WorkspaceLease] = {}
        self._finishing: set[str] = set()
        self._cancelling: set[str] = set()
        self._stop_threads: set[str] = set()
        # Finished jobs whose record or summary is not saved yet (a full
        # disk), in order: kept in memory and retried, never evicted.
        self._unsaved: dict[str, None] = {}
        self._saving: set[str] = set()
        self._removing: set[str] = set()
        self._save_requested = False
        self._prune_blocked: set[str] = set()
        self._writer_closing = False
        self._ephemeral = ephemeral
        self._remove_discovery = remove_discovery
        # Job records and logs hold results and paths: this user's only.
        ensure_private_directory(directory)
        self.log_root = directory.resolve(strict=True)
        self._owner = contextlib.ExitStack()
        try:
            lock = exclusive_lock(directory / "owner", timeout=owner_lock_timeout)
            self._owner.enter_context(lock)
        except WGSExtractError:
            raise WGSExtractError(
                f"Another wgsextract server is using {directory}; stop it first."
            ) from None
        cleaner = None
        try:
            self.history = JobHistory(
                directory,
                self._effective_allowed if self.catalog_root else (self.allowed or ()),
                history_policy or JobHistoryPolicy(),
            )
            self._prune_requested = not ephemeral and self.history.prune(
                self._release_history
            )
            self._writer = threading.Thread(target=self._save_finished, daemon=True)
            self._writer.start()
            self._workspace_cleaner = cleaner = WorkspaceCleanup()
            self._shutdown = ServerShutdown(self._close)
        except BaseException:
            if cleaner is not None:
                cleaner.stop()
            with self._lock:
                self._writer_closing = True
                self._lock.notify_all()
            self._owner.close()
            raise

    def log_path(self, job_id: str) -> Path:
        return self.directory / f"{job_id}.log"

    # Queries ---------------------------------------------------------------

    def history_usage(self) -> JobHistoryUsage:
        return self.history.usage()

    def get(self, job_id: str) -> JobSnapshot | None:
        job = self._get(job_id)
        with self._lock:
            return self._snapshot(job) if job is not None else None

    def _snapshot(self, job: Job) -> JobSnapshot:
        queue = describe_queue(self).get(job.id) if job.status == "queued" else None
        return job.snapshot(queue)

    def _get(self, job_id: str) -> Job | None:
        job_id = os.path.normcase(job_id)
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is not None
                or job_id in self._submitting
                or job_id in self._removing
                or not re.fullmatch(r"[A-Za-z0-9-]+", job_id)
            ):
                return job
            self._record_readers[job_id] += 1
        try:
            saved = read_record(self.directory / f"{job_id}.json")
            return saved if saved is not None and saved.done else None
        finally:
            # Windows cannot replace a record while a lookup has it open.
            with self._lock:
                self._record_readers[job_id] -= 1
                if not self._record_readers[job_id]:
                    del self._record_readers[job_id]
                    self._retry_history(job_id)
                    self._lock.notify_all()

    def summaries(self, status: str | None = None) -> list[JobSummary]:
        return self._list(status, Job.summary, self.history.summaries)

    def details(self, status: str | None = None) -> list[JobDetail]:
        with self._lock:
            queue = describe_queue(self)
            live = [job.detail() for job in self._jobs.values()]
        for detail in live:
            if waiting := queue.get(detail["id"]):
                detail["queue"] = waiting
        saved = (
            self.history.details(status) if status is None or status in FINISHED else []
        )
        return merge_listings(live, saved, status)

    def active_library_sources(self) -> dict[SourceStamp, str]:
        with self._lock:
            return preferred_active_sources(self._realign_inputs, self._jobs)

    def _list(
        self,
        status: str | None,
        project: Callable[[Job], Listing],
        history: Callable[[str | None], list[Listing]],
    ) -> list[Listing]:
        with self._lock:
            jobs = [project(job) for job in self._jobs.values()]
        saved = history(status) if status is None or status in FINISHED else []
        return merge_listings(jobs, saved, status)

    # Changes ---------------------------------------------------------------

    def submit(
        self,
        op: Operation,
        params: object,
        *,
        guard: PathGuard | None = None,
        card: bool | None = None,
        job_id: str | None = None,
        rerun_of: str | None = None,
        approved_download_plan: str | None = None,
        batch: AnalysisBatch | None = None,
        origin: JobOrigin | None = None,
        allow_online_only: bool = False,
        online_only_digest: str | None = None,
    ) -> JobSnapshot:
        submission = self.prepare_submission(
            op,
            params,
            guard,
            rerun=rerun_of is not None,
            allow_online_only=allow_online_only,
            job_id=job_id,
            origin=origin,
        )
        return self.submit_prepared(
            op,
            submission,
            card=card,
            job_id=job_id,
            rerun_of=rerun_of,
            approved_download_plan=approved_download_plan,
            batch=batch,
            origin=origin,
            approved_online_only=submission.require_admissible(
                allow_online_only=allow_online_only,
                online_only_digest=online_only_digest,
            ),
        )

    def submit_prepared(
        self,
        op: Operation,
        submission: job_paths.Submission,
        *,
        card: bool | None = None,
        job_id: str | None = None,
        rerun_of: str | None = None,
        approved_download_plan: str | None = None,
        batch: AnalysisBatch | None = None,
        origin: JobOrigin | None = None,
        approved_online_only: frozenset[str] = frozenset(),
        reserved: bool = False,
    ) -> JobSnapshot:
        """Queue ``submission`` if ``approved_online_only``, the keys
        ``require_online_only_approval`` returned for this request, covers it."""
        submission.require_approved(approved_online_only)
        try:
            workspace = hold_workspace()
        except WGSExtractError as error:
            raise RequestError(409, "workspace_busy", str(error)) from error
        with workspace.cleanup:
            return self._submit(
                op,
                submission.values,
                card=card,
                job_id=job_id,
                workspace=workspace,
                rerun_of=rerun_of,
                approved_download_plan=approved_download_plan,
                batch=batch,
                origin=origin,
                approved_online_only=submission.online_only,
                pinned_outputs=submission.pinned_outputs,
                reserved=reserved,
            )

    def _effective_allowed(self) -> list[str] | None:
        if self.allowed is None or self.catalog_root is None:
            return self.allowed
        from .library_mygenomes import catalogued_allowed_paths

        extra = catalogued_allowed_paths(self.catalog_root)
        return [*self.allowed, *sorted(extra)] if extra else self.allowed

    def prepare_submission(
        self,
        op: Operation,
        raw: object,
        guard: PathGuard | None,
        *,
        rerun: bool = False,
        allow_online_only: bool = False,
        job_id: str | None = None,
        origin: JobOrigin | None = None,
        batch_job_id: str | None = None,
    ) -> job_paths.Submission:
        return job_paths.prepare_submission(
            op,
            raw,
            guard,
            allowed=self._effective_allowed(),
            network=self.network,
            allow_large_download=self.allow_large_download,
            rerun=rerun,
            default_outdir=self.default_outdir,
            allow_online_only=allow_online_only,
            guided_job_id=job_id if origin and origin["surface"] == "guided" else None,
            batch_job_id=batch_job_id
            or (
                job_id
                if origin
                and origin["surface"] == "batch"
                and (
                    op.name in _SINGLE_BATCH_ANALYSES
                    or op.name in job_paths.DURABLE_BATCH_ANALYSES
                    or op.name in CALLER_OPERATIONS
                )
                else None
            ),
        )

    def _submit(
        self,
        op: Operation,
        params: dict[str, Any],
        *,
        card: bool | None,
        job_id: str | None,
        workspace: WorkspaceLease,
        rerun_of: str | None,
        approved_download_plan: str | None,
        batch: AnalysisBatch | None,
        origin: JobOrigin | None,
        approved_online_only: tuple[Path, ...] = (),
        pinned_outputs: tuple[tuple[str, str], ...] = (),
        reserved: bool = False,
    ) -> JobSnapshot:
        if job_id is not None and not reserved:
            self.check_job_id(job_id)
        job = Job(
            id=job_id
            or time.strftime("%Y%m%d-%H%M%S-", time.gmtime()) + secrets.token_hex(3),
            op=op.name,
            kind=op.kind,
            # Locks and workers see the folders the path checks approved.
            params=params,
            card=card,
            rerun_of=rerun_of,
            approved_download_plan=approved_download_plan,
            approved_online_only=tuple(map(approval_path_key, approved_online_only)),
            batch=batch,
            batch_member=batch is not None,
            origin=origin,
            pinned_outputs=pinned_outputs,
        )
        folders = job_paths.write_folders(op, job.params, self.default_outdir)
        with self._lock:
            other_submitting = claim_submission_id(self, job.id, reserved=reserved)
            self._conversions.reserve(
                job, busy=bool(other_submitting or self._active or self._queue)
            )
            self._submitting.add(job.id)
        try:
            self._conversions.prepare(job, self._get)
            workspace.cleanup.enter_context(
                job_admission(exclusive=job.op in (REMOVE, REFERENCE_REMOVAL))
            )
            self.history.check_saved_id(job.id)
            with self._lock:
                self._lock.wait_for(
                    lambda: (
                        job.id not in self._record_readers
                        or self._shutdown.requested.is_set()
                    )
                )
                if self._shutdown.requested.is_set():
                    raise RequestError(503, "stopping", "The server is stopping.")
            self.history.save_admitted(job)
            source = realign_source(job, self._effective_allowed())
            with self._lock:
                self._jobs[job.id] = job
                if source is not None:
                    self._realign_inputs[job.id] = source
                self._writes[job.id] = folders
                self._event(job, "status", status="queued")
                self._workspace_leases[job.id] = WorkspaceLease(
                    workspace.name, workspace.cleanup.pop_all()
                )
                if self._shutdown.requested.is_set():
                    self._finish(job, "interrupted", error=SERVER_STOPPED)
                elif op.kind == "query":
                    self._start(job)
                else:
                    self._queue.append(job.id)
                    self._pump()
                return job.snapshot() if batch is not None else self._snapshot(job)
        finally:
            with self._lock:
                if not reserved or job.id in self._jobs:
                    self._submitting.discard(job.id)
                if job.id not in self._jobs:
                    self._conversions.release(job.id)
                self._lock.notify_all()

    def cancel(self, job_id: str, *, strict: bool = False) -> JobSnapshot | None:
        """Cancel a job: a queued one at once, a running one in the background
        (its tools are stopped and it finishes as cancelled). Transport
        requests use strict mode; internal cancellation is best-effort."""
        stop_here = None
        job = self._get(job_id) if strict else None
        with self._lock:
            if not strict:
                job = self._jobs.get(job_id)
            if job is None:
                if strict:
                    raise RequestError(404, "unknown_job", f"No job {job_id!r}.")
                return None
            if job.done:
                if strict:
                    raise RequestError(
                        409,
                        "finished",
                        f"Job {job.id} already finished ({job.status}).",
                    )
                return job.snapshot()
            if job.id in self._queue:
                self._queue.remove(job.id)
                self._finish(job, "cancelled", error="Cancelled before it started.")
                if strict:
                    self._lock.wait_for(
                        lambda: (
                            job.id not in self._finishing
                            or self._shutdown.requested.is_set()
                        )
                    )
            elif job.id not in self._cancelling:
                stop_here = self._request_stop(job)
            snapshot = job.snapshot()
        if stop_here is not None:
            self._stop_worker(job_id, stop_here)
        return snapshot

    def _request_stop(self, job: Job) -> _Worker | None:
        self._cancelling.add(job.id)
        job.cancel_requested = _now()
        self._event(job, "status", status="cancelling")
        worker = self._active[job.id]
        if worker is None:
            return None
        self._stop_threads.add(job.id)
        try:
            threading.Thread(
                target=self._stop_worker, args=(job.id, worker), daemon=True
            ).start()
        except RuntimeError:
            # If no thread is available, the caller stops it outside the lock.
            return worker
        return None

    def begin_shutdown(
        self, wait_for_clients: Callable[[], None] | None = None
    ) -> float:
        """Stop admitting work and return the shared monotonic deadline."""
        return self._shutdown.begin(
            CANCEL_GRACE_SECONDS + SHUTDOWN_FLUSH_SECONDS,
            wait_for_clients,
        )

    def shutdown(self, *, wait_for_clients: Callable[[], None] | None = None) -> None:
        """Wait within the shared shutdown budget."""
        self._shutdown.wait(self.begin_shutdown(wait_for_clients), self.directory)

    def _close(self, wait_for_clients: Callable[[], None] | None) -> None:
        # A filesystem call can outlive shutdown's deadline, including an atomic
        # replace already inside the kernel. Do not hand the directory to a new
        # owner until every old writer has stopped, even after shutdown returns.
        self._drain()
        if wait_for_clients is not None:
            wait_for_clients()
        try:
            if self._remove_discovery is not None:
                self._remove_discovery()
        finally:
            self._owner.close()
        if self._ephemeral:
            shutil.rmtree(self.directory, ignore_errors=True)

    def _drain(self) -> None:
        stop_here = []
        deadline = time.monotonic() + CANCEL_GRACE_SECONDS
        with self._lock:
            self._lock.notify_all()
            for job_id in self._active:
                if job_id not in self._cancelling:
                    fallback = self._request_stop(self._jobs[job_id])
                    if fallback is not None:
                        stop_here.append((job_id, fallback))
            for job_id in self._queue:
                self._finish(self._jobs[job_id], "interrupted", error=SERVER_STOPPED)
            self._queue.clear()
        for job_id, worker in stop_here:
            self._stop_worker(job_id, worker)
        with self._lock:
            self._lock.wait_for(
                lambda: None not in self._active.values(),
                timeout=max(0, deadline - time.monotonic()),
            )
            for job_id, active_worker in list(self._active.items()):
                if active_worker is None:
                    # A blocked launcher hasn't sent the request and cannot
                    # send it once its reservation is removed.
                    self._complete(self._jobs[job_id], False, None, None, None)
            self._lock.wait_for(
                lambda: (
                    not any(
                        (
                            self._active,
                            self._stop_threads,
                            self._submitting,
                            self._finishing,
                        )
                    )
                )
            )
            self._writer_closing = True
            self._lock.notify_all()
        self._writer.join()
        self._workspace_cleaner.stop()
        with self._lock:
            self._lock.wait_for(lambda: not self._launchers)

    # Internals (called with the lock held unless noted) --------------------

    def _event(
        self,
        job: Job,
        kind: Literal["status", "progress"],
        *,
        status: Status | Literal["cancelling"] | None = None,
        progress: JobProgress | None = None,
    ) -> None:
        seq = job.events[-1]["seq"] + 1 if job.events else 1
        event = cast(
            JobEvent, {**(progress or {}), "seq": seq, "type": kind, "time": _now()}
        )
        if status is not None:
            event["status"] = status
        job.events.append(event)
        self._lock.notify_all()

    def _start(self, job: Job) -> bool:
        """Reserve the slot and folders before starting blocking worker I/O."""
        self._active[job.id] = None
        self._launchers.add(job.id)
        job.status = "running"
        job.started = _now()
        if job.kind == "job":
            self.disk_reservations.start(job.id)
        self._event(job, "status", status="running")
        try:
            threading.Thread(
                target=self._launch,
                args=(job, job.record(), self._workspace_leases[job.id].name),
                daemon=True,
            ).start()
        except RuntimeError as e:
            del self._active[job.id]
            self._launchers.remove(job.id)
            self._retry_history(job.id)
            job.started = None
            self._finish(job, "failed", error=f"Could not start the job: {e}")
            return False
        return True

    def _launch(self, job: Job, record: dict[str, Any], workspace: str) -> None:
        """Own a worker from launch through reaping, without holding the job lock."""
        request = job.worker_request(
            workspace,
            self.config_path,
            self.debug,
            self._effective_allowed(),
            self.card,
            working_copy_overrides=self.working_copy_overrides,
        )
        log: TextIO | None = None
        worker: _Worker | None = None
        started = False
        code: int | None = None
        result: dict[str, Any] | None = None
        error = None
        phase = "open the job log"
        try:
            with self._lock:
                if self._shutdown.requested.is_set() or job.id in self._cancelling:
                    return
                folders = self._writes[job.id]
            if job.kind == "job":
                budget = estimate_job_disk(
                    find(job.op), job.params, self.default_outdir, folders
                )
                self.disk_reservations.publish(job.id, budget)
            log = open(self.log_path(job.id), "a", encoding="utf-8", newline="\n")  # noqa: SIM115
            phase = "write the job log header"
            start_log(
                log,
                job,
                job_paths.output_folder(find(job.op), job.params, self.default_outdir)
                if job.origin is not None
                else "",
            )
            phase = "start a worker"
            worker = _Worker(
                spawn_worker(
                    self.worker_command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=log,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            )
            phase = "start the job"
            with worker.stdin_lock:
                with self._lock:
                    if self._shutdown.requested.is_set() or job.id in self._cancelling:
                        return  # The worker has not received a request.
                    self._active[job.id] = worker
                save_record(self.directory, record)
                with self._lock:
                    if self._shutdown.requested.is_set() or job.id in self._cancelling:
                        return
                assert worker.process.stdin is not None
                worker.process.stdin.write(json.dumps(request) + "\n")
                worker.process.stdin.flush()
                started = True
            phase = "read worker output"
            result = self._follow(job, worker.process, log)
            code = worker.process.wait()
        except Exception as e:
            error = f"Could not {phase}: {e}"
            logging.warning("Job %s: %s", job.id, error)
        finally:
            try:
                if worker is not None:
                    try:
                        with worker.stdin_lock:
                            if code is None:
                                discard_worker(worker.process, CANCEL_GRACE_SECONDS)
                            else:
                                for pipe in (
                                    worker.process.stdin,
                                    worker.process.stdout,
                                ):
                                    if pipe is not None:
                                        with contextlib.suppress(OSError, ValueError):
                                            pipe.close()
                    finally:
                        release_worker(worker.process)
            finally:
                try:
                    if log is not None:
                        with contextlib.suppress(OSError):
                            log.close()
                finally:
                    with self._lock:
                        try:
                            self._complete(job, started, code, result, error)
                        finally:
                            self._launchers.remove(job.id)
                            self._retry_history(job.id)
                            self._lock.notify_all()

    def _follow(
        self,
        job: Job,
        worker: subprocess.Popen[str],
        log: TextIO,
    ) -> dict[str, Any] | None:
        """Read a worker's events until it exits (runs without the lock)."""
        assert worker.stdout is not None
        result: dict[str, Any] | None = None
        for line in worker.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if not isinstance(message, dict) or "event" not in message:
                log.write(line)
                log.flush()
                continue
            if message["event"] == "progress":
                with self._lock:
                    progress = cast(
                        JobProgress,
                        {
                            key: message[key]
                            for key in JobProgress.__annotations__
                            if message.get(key) is not None
                        },
                    )
                    # Tools often run in many short steps with the same message.
                    if progress != job.progress:
                        job.progress = progress
                        if "working_copy" in progress:
                            job.working_copy = progress["working_copy"]
                        self._event(job, "progress", progress=progress)
            elif message["event"] == "result":
                result = message.get("result")
            elif message["event"] == "invocation":
                with self._lock:
                    job.invocation = cast(JobInvocation, message["invocation"])
        return result

    def _complete(
        self,
        job: Job,
        started: bool,
        code: int | None,
        result: dict[str, Any] | None,
        error: str | None,
    ) -> None:
        with self._lock:
            if job.id not in self._active:
                return  # Shutdown already finished this job before publication.
            try:
                if not started:
                    job.started = None
                status: Status
                if isinstance(result, dict) and error is None:
                    match result.get("status"):
                        case "ok":
                            status = "succeeded"
                        case "cancelled":
                            status = (
                                "interrupted"
                                if self._shutdown.requested.is_set()
                                else "cancelled"
                            )
                        case _:
                            status = "failed"
                    repair = result.pop("job_repair", None)
                    job.result = result
                    job.exit_code = result.get("exit_code", code)
                    if status == "succeeded" and code == job.exit_code == 0:
                        self._conversions.seal(job)
                    worker_error: JobError | None = result.get("error")
                    if status == "interrupted":
                        # The worker reports a shutdown as an ordinary cancel.
                        worker_error = {
                            **(worker_error or {}),
                            "kind": "cancelled",
                            "message": SERVER_STOPPED,
                        }
                    if status == "failed" and isinstance(worker_error, dict) and repair:
                        worker_error = {
                            **worker_error,
                            "repair_op": repair["op"],
                            "repair": repair,
                        }
                    self._finish(
                        job,
                        status,
                        error_record=worker_error
                        if isinstance(worker_error, dict)
                        else None,
                    )
                    cancel_after_missing_data(self, job)
                    return
                job.exit_code = code
                cancelled = job.id in self._cancelling
                # A service restart signals every process at once, so a worker can
                # die from SIGTERM before the server knows it is stopping.
                signalled, exit_message = unexpected_exit(code)
                self._finish(
                    job,
                    "interrupted"
                    if self._shutdown.requested.is_set()
                    else "cancelled"
                    if cancelled
                    else "interrupted"
                    if signalled and error is None
                    else "failed",
                    error=error
                    or (
                        SERVER_STOPPED
                        if self._shutdown.requested.is_set()
                        else "Stopped on request before writing a result."
                        if cancelled
                        else exit_message
                    ),
                )
            finally:
                self._active.pop(job.id, None)
                self._cancelling.discard(job.id)
                self._lock.notify_all()
                self._pump()

    def _stop_worker(self, job_id: str, worker: _Worker) -> None:
        try:
            stop_worker(worker.process, worker.stdin_lock, job_id, CANCEL_GRACE_SECONDS)
        finally:
            with self._lock:
                self._stop_threads.discard(job_id)
                self._lock.notify_all()

    def _finish(
        self,
        job: Job,
        status: Status,
        *,
        error: str | None = None,
        error_record: JobError | None = None,
    ) -> None:
        workspace = self._workspace_leases.pop(job.id, None)
        self._conversions.release(job.id)
        if workspace is not None:
            self._finishing.add(job.id)

            def cleanup_done() -> None:
                with self._lock:
                    self._finishing.remove(job.id)
                    self._retry_history(job.id)
                    self._lock.notify_all()

            self._workspace_cleaner.put(job.id, workspace.cleanup.close, cleanup_done)
        job.status = status
        job.finished = _now()
        if status == "cancelled":
            job.exit_code = CANCELLED_EXIT_CODE
        if error_record:
            job.error = error_record.copy()
        elif error:
            job.error = {
                "kind": "failure" if status == "failed" else "cancelled",
                "message": error,
            }
        append_completion_notes(self.log_path(job.id), job)
        self._writes.pop(job.id, None)
        self._realign_inputs.pop(job.id, None)
        self.disk_reservations.finish(job.id)
        self.history.note_finished(job)
        self._unsaved[job.id] = None
        # One writer retries old failures when another job finishes.
        self._save_requested = True
        self._event(job, "status", status=status)

    def _save_finished(self) -> None:
        while True:
            with self._lock:
                self._lock.wait_for(
                    lambda: (
                        self._save_requested
                        or self._prune_requested
                        or self._writer_closing
                    )
                )
                if self._writer_closing and not self._save_requested:
                    return
                saving = self._save_requested
                self._save_requested = False
                self._prune_requested = False
                batch = (
                    [self._jobs[job_id] for job_id in self._unsaved] if saving else []
                )
                self._saving.update(job.id for job in batch)
            for job in batch:
                saved = self.history.save(job)
                with self._lock:
                    self._saving.discard(job.id)
                    if saved:
                        self._unsaved.pop(job.id, None)
                        self._retry_history(job.id)
                        if job.id in self._jobs:
                            self._finished.append(job.id)
                            if len(self._finished) > MAX_FINISHED_JOBS:
                                del self._jobs[self._finished.popleft()]
                    self._lock.notify_all()
            if not self._ephemeral and self.history.prune(self._release_history):
                with self._lock:
                    self._prune_requested = True

    def _retry_history(self, job_id: str) -> None:
        # A release that races a sweep must leave its request set for the next pass.
        if job_id in self._prune_blocked:
            self._prune_blocked.remove(job_id)
            self._prune_requested = True
            self._lock.notify_all()

    def _release_history(self, job_id: str, remove_record: bool) -> bool:
        with self._lock:
            if (
                job_id in self._record_readers
                or job_id in self._launchers
                or job_id in self._finishing
                or job_id in self._unsaved
                or job_id in self._removing
            ):
                self._prune_blocked.add(job_id)
                return False
            if remove_record and job_id in self._finished:
                self._finished.remove(job_id)
                del self._jobs[job_id]
            return True
