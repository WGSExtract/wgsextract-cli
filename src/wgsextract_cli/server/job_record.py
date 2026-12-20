"""Job records, bounded event histories and detached client snapshots."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import sys
import tempfile
from collections import deque
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import reference_library_of
from wgsextract_cli.core.region_selection import READS_EXTRACT_PRESETS
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.y_lineage_gate import Y_LINEAGE_COMMANDS
from wgsextract_cli.policy import load_default_policy

from .analysis_downloads import can_review
from .download_jobs import is_download
from .job_failure import advice_for, closing_notes
from .job_identity import analysis_key
from .job_paths import display_inputs
from .operation_specs import job_deletes_data
from .transport import Job as JobView
from .transport import (
    JobDetail,
    JobError,
    JobEvent,
    JobInvocation,
    JobOrigin,
    JobProgress,
    JobQueue,
    JobSummary,
    Kind,
    ReferenceDownload,
    Status,
    WorkingCopyUsage,
)

if TYPE_CHECKING:
    from wgsextract_cli.core.working_copies import WorkingCopyOverrides

    from .library_lineage import PathResolver

FINISHED = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
RECORD_SCHEMA = "wgsextract.job/1"
MAX_JOB_EVENTS = load_default_policy().limits.jobs.max_job_events
_VERBOSE_RESULT_FIELDS = ("provenance", "schema")


def job_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_log_note(path: Path, message: str) -> None:
    """End a job log with why the job stopped: a killed worker cannot say so.

    Best effort: a note that cannot be written must never keep a job from finishing.
    """
    try:
        log = open(path, "a", encoding="utf-8", newline="\n")  # noqa: SIM115
        try:
            log.write(f"{job_timestamp()} WGS Extract: {message}\n")
        finally:
            log.close()
    except Exception as e:
        logging.warning("Could not add a note to %s: %s", path, e)


def append_completion_notes(path: Path, job: Job) -> None:
    for note in closing_notes(job.status, job.error, job.exit_code, job.op):
        append_log_note(path, note)


@dataclass
class Job:
    id: str
    op: str
    kind: Kind
    params: dict[str, Any]
    status: Status = "queued"
    created: str = field(default_factory=job_timestamp)
    started: str | None = None
    finished: str | None = None
    exit_code: int | None = None
    error: JobError | None = None
    progress: JobProgress | None = None
    working_copy: WorkingCopyUsage | None = None
    result: dict[str, Any] | None = None
    cancel_requested: str | None = None
    rerun_of: str | None = None
    card: bool | None = (
        None  # its result card, as the request asked; None: the server's default
    )
    server_pid: int = field(default_factory=os.getpid)
    conversion_signature: str | None = None
    conversion_evidence: dict[str, Any] | None = field(default=None, repr=False)
    approved_download_plan: str | None = field(default=None, repr=False)
    # The disclosed online-only files the user approved: the worker's
    # execution_context.approved_online_only.
    approved_online_only: tuple[str, ...] = field(default=(), repr=False)
    batch_member: bool = False
    invocation: JobInvocation | None = field(default=None, repr=False)
    origin: JobOrigin | None = None
    pinned_outputs: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    read_only: bool = field(default=False, repr=False)
    _reference_identity: ReferenceDownload | None = field(
        default=None, init=False, repr=False
    )
    events: deque[JobEvent] = field(
        default_factory=lambda: deque(maxlen=MAX_JOB_EVENTS), repr=False
    )

    @property
    def done(self) -> bool:
        return self.status in FINISHED

    def events_after(self, after: int) -> list[JobEvent]:
        if self.done and not self.events:
            # The record persists, but its sequence history does not.
            return [
                {
                    "seq": max(0, after) + 1,
                    "type": "status",
                    "time": self.finished or self.created,
                    "status": self.status,
                }
            ]
        return [event.copy() for event in self.events if event["seq"] > after]

    @property
    def is_download(self) -> bool:
        return is_download(self.op, self.params)

    def worker_request(
        self,
        workspace: str,
        config: Path | None,
        debug: bool,
        allowed: list[str] | None,
        card: bool | None,
        *,
        allowed_files: Iterable[str] = (),
        working_copy_overrides: WorkingCopyOverrides,
        library_registry_path: Path | None = None,
        catalog_root: Path | None = None,
    ) -> dict[str, Any]:
        return {
            "op": self.op,
            "workspace_lease": workspace,
            "params": self.params,
            "conversion_evidence": self.conversion_evidence,
            "library_registry_path": str(library_registry_path)
            if library_registry_path is not None
            else None,
            "catalog_root": str(catalog_root) if catalog_root is not None else None,
            "approved_download_plan": self.approved_download_plan,
            "approved_online_only": list(self.approved_online_only),
            "config": str(config) if config else None,
            "working_copy_overrides": working_copy_overrides,
            "debug": debug,
            "allowed": allowed,
            "allowed_files": list(allowed_files),
            "pinned_outputs": self.pinned_outputs,
            "read_only": self.read_only,
            "log_invocation": self.origin is not None,
            # A read-only MCP server writes no card, whatever the job asks.
            "card": False
            if self.read_only or card is False
            else self.card
            if self.card is not None
            else card,
        }

    def record(self) -> dict[str, Any]:
        """What is saved: everything but the event history and transient state."""
        data = {
            k: v
            for k, v in vars(self).items()
            if k
            not in {
                "events",
                "pinned_outputs",
                "conversion_evidence",
                "approved_download_plan",
                "approved_online_only",
                "read_only",
                "_reference_identity",
            }
        }
        if self.conversion_signature is None:
            data.pop("conversion_signature", None)
        if self.working_copy is None:
            data.pop("working_copy", None)
        if not self.batch_member:
            data.pop("batch_member", None)
        if self.invocation is None:
            data.pop("invocation", None)
        if self.origin is None:
            data.pop("origin", None)
        return {"schema": RECORD_SCHEMA, **data}

    def summary(self) -> JobSummary:
        data: JobSummary = {
            "id": self.id,
            "op": self.op,
            "status": self.status,
            "created": self.created,
        }
        if self.finished is not None:
            data["finished"] = self.finished
        if self.is_download:
            data["lane"] = "download"
        return data

    def view(self, *, full: bool = False) -> JobView:
        """The job as a client sees it: unset fields left out and, unless
        ``full``, the result without its provenance."""
        data: JobView = {
            "id": self.id,
            "op": self.op,
            "kind": self.kind,
            "status": self.status,
            "created": self.created,
        }
        data["params"] = self.params
        if job_deletes_data(self.op, self.params):
            data["destructive"] = True
        if not self.is_download and can_review(self.op, self.params):
            data["review_download"] = True
        if self.is_download:
            data["lane"] = "download"
        if self.started is not None:
            data["started"] = self.started
        if self.finished is not None:
            data["finished"] = self.finished
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        if self.error is not None:
            data["error"] = self.error
        if self.progress is not None:
            data["progress"] = self.progress
        if self.working_copy is not None:
            data["working_copy"] = self.working_copy
        if self.cancel_requested is not None:
            data["cancel_requested"] = self.cancel_requested
        if self.result is not None:
            data["result"] = self.result
        if self.rerun_of is not None:
            data["rerun_of"] = self.rerun_of
        if self.invocation is not None:
            data["invocation"] = self.invocation
        if self.batch_member:
            data["batch_member"] = True
        if self.origin is not None:
            data["origin"] = self.origin
        if advice := advice_for(self.status, self.error, self.exit_code, self.op):
            data["failure"] = advice
        return data if full else _compact_view(data)

    def prepare_reference_identity(self, resolve: PathResolver) -> None:
        """Resolve guarded identity before publishing or indexing this record."""
        if self.op == "ref/get" and self.is_download:
            self._reference_identity = _reference_download(self.params, resolve)

    def detail(self) -> JobDetail:
        result = self.result or {}
        outputs, warnings = result.get("outputs"), result.get("warnings")
        data: JobDetail = {
            "id": self.id,
            "op": self.op,
            "kind": self.kind,
            "status": self.status,
            "created": self.created,
            "supports_step_resume": supports_step_resume(self.params),
            "output_count": len(outputs) if isinstance(outputs, list) else 0,
            "warning_count": len(warnings) if isinstance(warnings, list) else 0,
        }
        if self.is_download:
            data["lane"] = "download"
            if self._reference_identity is not None:
                data["reference_download"] = self._reference_identity.copy()
        if self.started is not None:
            data["started"] = self.started
        if self.finished is not None:
            data["finished"] = self.finished
        if self.cancel_requested is not None:
            data["cancel_requested"] = self.cancel_requested
        if self.rerun_of is not None:
            data["rerun_of"] = self.rerun_of
        if self.progress is not None:
            data["progress"] = deepcopy(self.progress)
        if self.error is not None:
            data["error"] = deepcopy(self.error)
        if inputs := display_inputs(self.op, self.params):
            data["inputs"] = inputs
        if not self.is_download and self.kind == "job":
            if can_review(self.op, self.params):
                data["review_download"] = True
            if self.done and (key := analysis_key(self.op, self.params)):
                data["analysis_key"] = key
        if self.batch_member:
            data["batch_member"] = True
        if self.origin is not None:
            data["origin"] = deepcopy(self.origin)
        if job_deletes_data(self.op, self.params):
            data["destructive"] = True
        if selector := _recipe_selector(self.op, self.params):
            data["recipe_selector"] = selector
        if advice := advice_for(self.status, self.error, self.exit_code, self.op):
            data["failure"] = advice
        return data

    def snapshot(self, queue: JobQueue | None = None) -> JobSnapshot:
        data = self.view(full=True)
        if queue is not None:
            data["queue"] = queue
        return JobSnapshot(deepcopy(data), self.card)


def supports_step_resume(params: Mapping[str, object]) -> bool:
    return {"restart", "force_steps"} <= params.keys() and not params.get("dry_run")


def _reference_download(
    params: Mapping[str, object], resolve: PathResolver
) -> ReferenceDownload | None:
    selector, ref = params.get("genome"), params.get("ref")
    if (
        not isinstance(selector, str)
        or not isinstance(ref, str)
        or params.get("network") == "off"
        or params.get("force")
    ):
        return None
    try:
        resolved = resolve(ref, None)
        if resolved is None:
            return None
        expected = None
        try:
            # Path.is_file() suppresses stat errors on newer Python versions.
            Path(resolved).stat()
        except FileNotFoundError:
            # Use the entered spelling for the realpath comparison on APFS.
            library = str(absolute_path(ref))
            destination = _missing_directory_target(Path(library))
            if destination is None:
                return None
            expected = str(destination)
        else:
            library = reference_library_of(ref)
        if resolve(library, expected) is not None and (
            code := _reference_download_code(selector)
        ):
            return {"code": code, "library": library}
    except (OSError, ValueError):
        # An inaccessible saved input must not make Jobs unreadable.
        return None
    return None


def _missing_directory_target(path: Path) -> Path | None:
    """Project a missing destination from its nearest existing directory."""
    for parent in path.parents:
        try:
            ancestor = Path(os.path.realpath(parent, strict=True))
            mode = ancestor.stat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode):
            return ancestor / path.relative_to(parent)
        return None
    return None


def _reference_download_code(selector: str) -> str | None:
    if not selector.isdigit():
        return selector
    from wgsextract_cli.core.ref_library.catalog import library_mirrors

    # Resolve only the display identity; retry must keep the numeric mirror selector.
    try:
        return library_mirrors(selector)[0]["code"]
    except (ValueError, WGSExtractError):
        return None


@dataclass(frozen=True)
class JobSnapshot:
    """A point-in-time job view; client-owned copies of nested data."""

    _data: JobView = field(repr=False)
    card: bool | None

    @property
    def id(self) -> str:
        return self._data["id"]

    @property
    def op(self) -> str:
        return self._data["op"]

    @property
    def status(self) -> Status:
        return self._data["status"]

    @property
    def started(self) -> str | None:
        return self._data.get("started")

    @property
    def done(self) -> bool:
        return self.status in FINISHED

    @property
    def is_download(self) -> bool:
        return self._data.get("lane") == "download"

    @property
    def params(self) -> dict[str, Any]:
        return deepcopy(self._data.get("params", {}))

    @property
    def origin(self) -> JobOrigin | None:
        return deepcopy(self._data.get("origin"))

    @property
    def error(self) -> JobError | None:
        return deepcopy(self._data.get("error"))

    @property
    def exit_code(self) -> int | None:
        return self._data.get("exit_code")

    def view(
        self, *, full: bool = False, invocation: bool = False, inputs: bool = False
    ) -> JobView:
        data = self._data.copy() if full else _compact_view(self._data)
        if not invocation:
            data.pop("invocation", None)
        if inputs and (files := display_inputs(self.op, self._data.get("params", {}))):
            data["inputs"] = files
        if not inputs and "origin" in data:
            origin = data["origin"].copy()
            origin.pop("people", None)
            data["origin"] = origin
        return deepcopy(data)


def _recipe_selector(op: str, params: Mapping[str, object]) -> str | None:
    """Only known recipe selectors belong in the compact view, not paths."""
    if op == "reads/extract":
        region = params.get("region")
        if isinstance(region, str) and region in READS_EXTRACT_PRESETS:
            return region
    if op == "reads/convert":
        to = params.get("to")
        if isinstance(to, str) and to in ("cram", "bam", "fastq", "ubam"):
            return to
    if op == "call/small":
        caller = params.get("caller")
        if isinstance(caller, str) and caller in (
            "deepvariant",
            "clair3",
            "gatk",
            "freebayes",
        ):
            return caller
        if caller in (None, "bcftools") and params.get("variants") == "indel":
            return "indel"
    if op == "vcf/repair" and params.get("source") == "ftdna":
        return "ftdna"
    if op == "qc/vcf":
        engine = params.get("engine")
        if isinstance(engine, str) and engine in ("variantqc", "granite"):
            return engine
    if op == "qc/multiqc" and params.get("metrics_only") is True:
        return "metrics"
    if op == "reads/merge":
        if (
            params.get("merge_lanes")
            or params.get("merge_runs")
            or params.get("interleave")
        ):
            return "fastq"
    if op == "reads/align":
        species = params.get("species")
        if isinstance(species, str) and species in ("dog", "cat"):
            return species
    if op == "qc/coverage" and params.get("quick") is True:
        return "quick"
    if op == "library/examples":
        if params.get("test_genome") is True:
            if params.get("delete") is True:
                return "test-genome-delete"
            if params.get("install") is True:
                return "test-genome-install"
            return "test-genome-status"
        if params.get("download") is True:
            return "download"
    if op == "ref/index" and params.get("dense_sa"):
        return "dense-sa"
    if op == "ref/check" and params.get("count_ns"):
        return "count-ns"
    if op in ("data/get", "data/check", "data/remove"):
        dataset = params.get("dataset")
        if isinstance(dataset, str) and dataset:
            return dataset
    return None


def _compact_view(data: JobView) -> JobView:
    data = data.copy()
    params = data.pop("params", None)
    if params and (selector := _recipe_selector(data["op"], params)):
        data["recipe_selector"] = selector
    if (
        data["op"].replace("/", " ") in Y_LINEAGE_COMMANDS
        and params
        and params.get("force") is True
    ):
        data["y_sex_override"] = True
    if "result" in data:
        data["result"] = {
            k: v
            for k, v in data["result"].items()
            if k not in _VERBOSE_RESULT_FIELDS and v not in (None, [], {})
        }
    return data


def read_record(path: Path) -> Job | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("schema", None)
        job = Job(**data, rerun_of=_rerun_origin(path))
        if job.id != path.stem:
            raise ValueError("Job record ID does not match its filename.")
        return job
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, AttributeError) as e:
        logging.warning(f"Ignoring unreadable job record {path}: {e}")
        return None


def _rerun_origin(path: Path) -> str | None:
    # Older servers read the job document strictly but ignore sidecars.
    with contextlib.suppress(OSError, ValueError):
        body = json.loads(path.with_suffix(".rerun").read_text(encoding="utf-8"))
        if isinstance(body, dict) and isinstance(origin := body.get("id"), str):
            return origin
    return None


def _sync_directory(directory: Path) -> None:
    """Best-effort POSIX directory fsync after an atomic rename."""
    if sys.platform == "win32":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def save_record(directory: Path, record: Mapping[str, Any]) -> None:
    path = directory / f"{record['id']}.json"
    data = dict(record)
    if origin := data.pop("rerun_of", None):
        write_private_json(path.with_suffix(".rerun"), {"id": origin})
    else:
        path.with_suffix(".rerun").unlink(missing_ok=True)
    write_private_json(path, data)


def _restrict_windows_acl(target: Path, *, is_directory: bool) -> None:
    """Apply a protected owner-only DACL on Windows; fail closed on any error."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

    def fail(step: str, code: int | str) -> NoReturn:
        raise WGSExtractError(
            f"Cannot enforce owner-only Windows permissions on {target} "
            f"({step} failed: {code}). Move the WGS Extract state directory "
            "to an NTFS or ReFS volume where your account can manage ACLs."
        )

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    except OSError as error:
        fail("WinDLL", str(error))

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
        fail("OpenProcessToken", ctypes.get_last_error())
    sd = ctypes.c_void_p()
    sid_text_ptr = ctypes.c_void_p()
    try:
        size = wintypes.DWORD()
        token_info(token, token_user, None, 0, ctypes.byref(size))
        if not size.value:
            fail("GetTokenInformation(size)", ctypes.get_last_error())
        buf = ctypes.create_string_buffer(size.value)
        if not token_info(token, token_user, buf, size, ctypes.byref(size)):
            fail("GetTokenInformation", ctypes.get_last_error())
        user = _SidAndAttributes.from_buffer(buf)
        if not sid_to_string(user.sid, ctypes.byref(sid_text_ptr)):
            fail("ConvertSidToStringSidW", ctypes.get_last_error())
        if sid_text_ptr.value is None:
            fail("ConvertSidToStringSidW", "null SID string")
        user_sid = ctypes.wstring_at(sid_text_ptr.value)
        ace_flags = "OICI" if is_directory else ""
        sddl = f"D:P(A;{ace_flags};FA;;;{user_sid})"
        if not string_to_sd(sddl, sddl_revision_1, ctypes.byref(sd), None):
            fail(
                "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                ctypes.get_last_error(),
            )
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
            or dacl.value is None
        ):
            fail("GetSecurityDescriptorDacl", ctypes.get_last_error())
        result = set_named_security(
            str(target),
            se_file_object,
            dacl_security_information | protected_dacl_security_information,
            None,
            None,
            dacl,
            None,
        )
        if result != 0:
            fail("SetNamedSecurityInfoW", int(result))
    except OSError as error:
        fail("Windows ACL", str(error))
    finally:
        if sd.value is not None:
            local_free(sd)
        if sid_text_ptr.value is not None:
            local_free(sid_text_ptr)
        close_handle(token)


def ensure_private_directory(directory: Path) -> Path:
    """Create ``directory`` and enforce owner-only permissions (fail closed)."""
    if sys.platform != "win32":
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        return directory
    directory.mkdir(parents=True, exist_ok=True)
    _restrict_windows_acl(directory, is_directory=True)
    return directory


def write_private_json(path: Path, data: Mapping[str, Any]) -> None:
    """Atomically publish ``data`` readable by this user only."""
    ensure_private_directory(path.parent)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            if sys.platform != "win32":
                os.fchmod(f.fileno(), 0o600)
            else:
                _restrict_windows_acl(Path(temporary), is_directory=False)
            json.dump(data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
