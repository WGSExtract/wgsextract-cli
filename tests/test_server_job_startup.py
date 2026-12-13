"""Server job startup regressions (#1226): a job whose worker starts but
whose bookkeeping then fails must not leave the worker or its slot behind."""

import builtins
import errno
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.server_helpers import client as client
from tests.server_helpers import work as work
from wgsextract_cli.core.workspace_activity import desktop_data_dir
from wgsextract_cli.server import job_history, job_record, jobs
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import find

# A fake worker: it reads its request and marks its outdir as run; a job
# whose outdir ends in "hold" waits for a cancel line. While the file it is given exists,
# it closes its control pipe unread instead and lingers.
_STARTUP_WORKER = (
    "import json, os, sys, time\n"
    "if os.path.exists(sys.argv[1]):\n"
    "    os.close(0)\n"
    "    time.sleep(60)\n"
    "request = json.loads(sys.stdin.readline())\n"
    "open(os.path.join(request['params']['outdir'], 'ran'), 'w').close()\n"
    "if request['params']['outdir'].endswith('hold'):\n"
    '    print(\'{"event":"progress","stage":"ready"}\', flush=True)\n'
    "    sys.stdin.readline()\n"
    "print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))\n"
)


@pytest.fixture
def worker_processes(monkeypatch):
    workers: list[subprocess.Popen] = []

    class RecordedWorker(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            workers.append(self)

    monkeypatch.setattr(subprocess, "Popen", RecordedWorker)
    return workers


def _outdir(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    return {"outdir": str(folder)}


def test_1226_failing_to_record_a_started_job_frees_its_slot(
    tmp_path, worker_processes, monkeypatch
):
    jobs_dir = tmp_path / "jobs"
    worker = [sys.executable, "-c", _STARTUP_WORKER, str(tmp_path / "closed")]
    manager = JobManager(jobs_dir, config_path=None, worker_command=worker)
    op = find("qc/fake-data")
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    real_save = jobs.save_record
    blocked = False

    def maybe_fail(directory: Path, record: dict[str, Any]) -> None:
        if blocked and record["id"] == job_id:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_save(directory, record)

    monkeypatch.setattr(jobs, "save_record", maybe_fail)
    try:
        holder = manager.submit(op, _outdir(tmp_path, "hold"))
        events, _ = manager.events(holder.id, 2, 10)
        assert events and events[0]["stage"] == "ready"
        queued = manager.submit(op, _outdir(tmp_path, "queued"), job_id=job_id)
        assert (holder.status, queued.status) == ("running", "queued")
        # Its record can't be written once its worker has started.
        blocked = True
        manager.cancel(holder.id)
        failed = manager.wait(job_id, 10)
        assert failed is not None and failed.status == "failed"
        assert failed.error is not None
        assert "Could not start the job" in failed.error["message"]
        # Its worker never got the job, so nothing ran in its folder.
        assert not (tmp_path / "queued" / "ran").exists()
        assert (job_id, "failed") in {
            (job["id"], job["status"]) for job in manager.summaries()
        }

        blocked = False
        later = manager.submit(op, _outdir(tmp_path, "later"))
        done = manager.wait(later.id, 10)
        assert done is not None and done.status == "succeeded"
        assert len(worker_processes) == 3
        # Windows can still report an exited PID while a process handle is open.
        assert all(worker.returncode is not None for worker in worker_processes)
        assert worker_processes[1].wait(timeout=5) != 0
    finally:
        manager.shutdown()
    # Once the disk recovered, the failure was saved too.
    restarted = JobManager(jobs_dir, config_path=None)
    try:
        saved = restarted.get(job_id)
        assert saved is not None and saved.status == "failed"
        assert saved.error is not None
        assert "Could not start the job" in saved.error["message"]
    finally:
        restarted.shutdown()


def test_1226_a_worker_that_closes_its_control_pipe_is_stopped(
    tmp_path, worker_processes
):
    closed = tmp_path / "closed"
    closed.touch()
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        # A request larger than a pipe's buffer: writing it fails once the
        # worker closes the pipe, however soon that is.
        allowed=[str(tmp_path / ("x" * 200) / str(i)) for i in range(1000)],
        worker_command=[sys.executable, "-c", _STARTUP_WORKER, str(closed)],
    )
    op = find("qc/fake-data")
    try:
        job = manager.submit(op, _outdir(tmp_path, "first"))
        failed = manager.wait(job.id, 10)
        assert failed is not None and failed.status == "failed"
        assert failed.error is not None
        assert "Could not start the job" in failed.error["message"]
        assert worker_processes[0].returncode is not None
        assert worker_processes[0].wait(timeout=5) != 0

        closed.unlink()
        later = manager.submit(op, _outdir(tmp_path, "later"))
        done = manager.wait(later.id, 10)
        assert done is not None and done.status == "succeeded"
        assert [(job["id"], job["status"]) for job in manager.summaries()] == [
            (failed.id, "failed"),
            (later.id, "succeeded"),
        ]
    finally:
        manager.shutdown()


def test_1226_a_job_that_cannot_be_recorded_is_refused_without_a_trace(
    tmp_path, monkeypatch
):
    jobs_dir = tmp_path / "jobs"
    worker = [sys.executable, "-c", _STARTUP_WORKER, str(tmp_path / "closed")]
    manager = JobManager(jobs_dir, config_path=None, worker_command=worker)
    op = find("qc/fake-data")
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    real_save = job_history.save_record
    blocked = True

    def maybe_fail(directory: Path, record: dict[str, Any]) -> None:
        if blocked and record["id"] == job_id:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_save(directory, record)

    monkeypatch.setattr(job_history, "save_record", maybe_fail)
    try:
        with pytest.raises(OSError):
            manager.submit(op, _outdir(tmp_path, "first"), job_id=job_id)
        assert manager.summaries() == []

        blocked = False
        retried = manager.submit(op, _outdir(tmp_path, "again"), job_id=job_id)
        done = manager.wait(retried.id, 10)
        assert done is not None and done.status == "succeeded"
    finally:
        manager.shutdown()


def test_2646_save_record_uses_private_unique_temp_file_and_fsyncs_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    job_id = "job-2646-atomic"
    # A pre-existing fixed .json.tmp decoy (or symlink) must never be written or followed.
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    decoy = jobs_dir / f"{job_id}.json.tmp"
    if sys.platform != "win32":
        decoy.symlink_to(outside)
    else:
        decoy.write_text("decoy", encoding="utf-8")

    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def track_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def track_replace(src: Any, dst: Any) -> None:
        src_path = Path(src)
        assert src_path.name != f"{job_id}.json.tmp"
        assert src_path.name.startswith(f".{job_id}.json.")
        if sys.platform != "win32":
            assert src_path.stat().st_mode & 0o777 == 0o600
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", track_fsync)
    monkeypatch.setattr(os, "replace", track_replace)

    job_record.save_record(
        jobs_dir, {"id": job_id, "op": "info", "status": "succeeded"}
    )

    saved = jobs_dir / f"{job_id}.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["id"] == job_id
    assert outside.read_text(encoding="utf-8") == "untouched"
    assert "fsync" in events and "replace" in events
    assert events.index("fsync") < events.index("replace")
    if sys.platform != "win32":
        assert saved.stat().st_mode & 0o777 == 0o600


def test_2646_write_private_json_fsyncs_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "state" / "server.json"
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def track_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def track_replace(src: Any, dst: Any) -> None:
        if sys.platform != "win32":
            assert Path(src).stat().st_mode & 0o777 == 0o600
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", track_fsync)
    monkeypatch.setattr(os, "replace", track_replace)

    job_record.write_private_json(target, {"token": "secret"})

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "secret"}
    assert events.index("fsync") < events.index("replace")
    if sys.platform != "win32":
        assert target.stat().st_mode & 0o777 == 0o600
        assert target.parent.stat().st_mode & 0o777 == 0o700


class Test2646WindowsPrivateAcls:
    @staticmethod
    def _install_fake_windows_acl(
        monkeypatch: pytest.MonkeyPatch,
        *,
        fail_step: str | None = None,
    ) -> tuple[list[tuple[str, int, int, int | None]], list[str]]:
        import ctypes
        from types import SimpleNamespace
        from unittest.mock import Mock

        sid_text = ctypes.create_unicode_buffer("S-1-5-21-1000")
        applied: list[tuple[str, int, int, int | None]] = []
        sddls: list[str] = []

        def open_token(proc: object, access: int, out_token: Any) -> int:
            if fail_step == "open_token":
                return 0
            out_token._obj.value = 42
            return 1

        def token_info(
            token: object, info_class: int, buf: Any, length: int, out_len: Any
        ) -> int:
            if fail_step == "token_size":
                out_len._obj.value = 0
                return 0
            out_len._obj.value = 32
            if buf is None:
                return 0
            if fail_step == "token_info":
                return 0
            return 1

        def sid_to_string(sid: object, out_ptr: Any) -> int:
            if fail_step == "sid_to_string":
                return 0
            # Keep sid_text alive for the duration of the mock so wstring_at reads valid memory.
            out_ptr._obj.value = ctypes.addressof(sid_text)
            return 1

        def string_to_sd(sddl: str, rev: int, out_sd: Any, out_size: object) -> int:
            sddls.append(sddl)
            if fail_step == "string_to_sd":
                return 0
            out_sd._obj.value = 99
            return 1

        def get_dacl(sd: object, present: Any, out_dacl: Any, defaulted: Any) -> int:
            if fail_step == "get_dacl":
                present._obj.value = 0
                return 1
            present._obj.value = 1
            out_dacl._obj.value = 123
            defaulted._obj.value = 0
            return 1

        def set_security(
            name: str,
            obj_type: int,
            sec_info: int,
            owner: object,
            group: object,
            dacl: Any,
            sacl: object,
        ) -> int:
            target = Path(name)
            size = target.stat().st_size if target.is_file() else None
            applied.append((name, obj_type, sec_info, size))
            return 5 if fail_step == "set_security" else 0

        kernel32 = SimpleNamespace(
            LocalFree=Mock(return_value=None),
            CloseHandle=Mock(return_value=1),
            GetCurrentProcess=Mock(return_value=1),
        )
        advapi32 = SimpleNamespace(
            OpenProcessToken=Mock(side_effect=open_token),
            GetTokenInformation=Mock(side_effect=token_info),
            ConvertSidToStringSidW=Mock(side_effect=sid_to_string),
            ConvertStringSecurityDescriptorToSecurityDescriptorW=Mock(
                side_effect=string_to_sd
            ),
            GetSecurityDescriptorDacl=Mock(side_effect=get_dacl),
            SetNamedSecurityInfoW=Mock(side_effect=set_security),
        )
        libraries = {"kernel32": kernel32, "advapi32": advapi32}
        monkeypatch.setattr(job_record.sys, "platform", "win32")
        monkeypatch.setattr(
            ctypes, "WinDLL", lambda name, **kw: libraries[name], raising=False
        )
        monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
        return applied, sddls

    def test_2646_job_manager_enforces_private_state_dir_permissions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs_dir = tmp_path / "jobs"
        if sys.platform != "win32":
            jobs_dir.mkdir(mode=0o755)
            jobs_dir.chmod(0o755)
            manager = JobManager(jobs_dir, config_path=None)
            try:
                assert jobs_dir.stat().st_mode & 0o777 == 0o700
            finally:
                manager.shutdown()

        # On Windows, ensure_private_directory builds a protected owner-only DACL
        # via advapi32 SetNamedSecurityInfoW.
        win_dir = tmp_path / "win-jobs"
        applied, sddls = self._install_fake_windows_acl(monkeypatch)
        jobs.ensure_private_directory(win_dir)
        assert win_dir.is_dir()
        assert sddls == ["D:P(A;OICI;FA;;;S-1-5-21-1000)"]
        assert [(name, obj, info) for name, obj, info, _ in applied] == [
            (str(win_dir), 1, 0x80000004)
        ]

    def test_2646_write_private_json_secures_existing_parent_and_file_before_writing_bearer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server_dir = tmp_path / "server"
        server_dir.mkdir()
        discovery = server_dir / "server.json"
        if sys.platform != "win32":
            server_dir.chmod(0o755)

        applied, sddls = self._install_fake_windows_acl(monkeypatch)
        job_record.write_private_json(
            discovery, {"url": "http://127.0.0.1:8000/v1", "token": "live-bearer"}
        )

        assert (
            json.loads(discovery.read_text(encoding="utf-8"))["token"] == "live-bearer"
        )
        # First secures the existing server/ parent dir (OICI), then secures the temp file
        # BEFORE any bearer bytes are written (size == 0 at ACL call time).
        assert sddls == [
            "D:P(A;OICI;FA;;;S-1-5-21-1000)",
            "D:P(A;;FA;;;S-1-5-21-1000)",
        ]
        assert len(applied) == 2
        assert applied[0][:3] == (str(server_dir), 1, 0x80000004)
        assert Path(applied[1][0]).parent == server_dir
        assert Path(applied[1][0]).name.startswith(".server.json.")
        assert applied[1][1:3] == (1, 0x80000004)
        assert applied[1][3] == 0

    @pytest.mark.parametrize(
        "fail_step",
        [
            "open_token",
            "token_size",
            "token_info",
            "sid_to_string",
            "string_to_sd",
            "get_dacl",
            "set_security",
        ],
    )
    def test_2646_windows_acl_failure_refuses_job_manager_and_discovery_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_step: str
    ) -> None:
        from wgsextract_cli.core.utils import WGSExtractError

        self._install_fake_windows_acl(monkeypatch, fail_step=fail_step)

        with pytest.raises(WGSExtractError, match="Cannot enforce owner-only Windows"):
            JobManager(tmp_path / "jobs", config_path=None)

        discovery = tmp_path / "server" / "server.json"
        with pytest.raises(WGSExtractError, match="Cannot enforce owner-only Windows"):
            job_record.write_private_json(discovery, {"token": "never-written"})
        assert not discovery.exists()
        if discovery.parent.exists():
            assert list(discovery.parent.iterdir()) == []

    def test_2646_serve_startup_secures_server_state_dir_and_refuses_on_acl_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import argparse

        from wgsextract_cli.commands import serve as serve_cmd
        from wgsextract_cli.core import last_run
        from wgsextract_cli.core.utils import WGSExtractError

        state_root = tmp_path / "state"
        monkeypatch.setattr(last_run, "state_directory", lambda: state_root)
        self._install_fake_windows_acl(monkeypatch, fail_step="set_security")

        args = argparse.Namespace(
            openapi=False,
            port=0,
            listen="127.0.0.1",
            public_url=None,
            allow=[],
            allow_destructive=False,
            max_jobs=1,
            max_downloads=1,
            job_history_min_jobs=None,
            job_history_max_bytes=None,
            mcp=False,
            mcp_transport=None,
            allow_jobs=False,
            ready_json=False,
            debug=False,
            card=None,
        )
        with pytest.raises(WGSExtractError, match="Cannot enforce owner-only Windows"):
            serve_cmd.run(args)
        assert not (state_root / "server" / "server.json").exists()

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS ACL")
    def test_2646_windows_real_discovery_file_and_jobs_dir_have_owner_only_protected_dacl(
        self, tmp_path: Path
    ) -> None:
        import ctypes
        import re
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        kernel32.GetCurrentProcess.argtypes = ()
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        advapi32.OpenProcessToken.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        )
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        advapi32.ConvertStringSidToSidW.argtypes = (
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
        advapi32.GetNamedSecurityInfoW.argtypes = (
            wintypes.LPWSTR,
            ctypes.c_int,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        )
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = (
            wintypes.BOOL
        )

        def current_user_sid() -> str:
            class _SidAttr(ctypes.Structure):
                _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]

            token = wintypes.HANDLE()
            assert advapi32.OpenProcessToken(
                kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)
            )
            sid_ptr = ctypes.c_void_p()
            try:
                size = wintypes.DWORD()
                advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
                buf = ctypes.create_string_buffer(size.value)
                assert advapi32.GetTokenInformation(
                    token, 1, buf, size, ctypes.byref(size)
                )
                user = _SidAttr.from_buffer(buf)
                assert advapi32.ConvertSidToStringSidW(user.sid, ctypes.byref(sid_ptr))
                assert sid_ptr.value is not None
                return ctypes.wstring_at(sid_ptr.value)
            finally:
                if sid_ptr.value is not None:
                    kernel32.LocalFree(sid_ptr)
                kernel32.CloseHandle(token)

        def canonical_sid(trustee: str) -> str:
            # SDDL abbreviates well-known SIDs such as Local Administrator (RID 500 -> "LA").
            sid_ptr = ctypes.c_void_p()
            str_ptr = ctypes.c_void_p()
            if not advapi32.ConvertStringSidToSidW(trustee, ctypes.byref(sid_ptr)):
                return trustee
            try:
                assert advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr))
                assert str_ptr.value is not None
                return ctypes.wstring_at(str_ptr.value)
            finally:
                if str_ptr.value is not None:
                    kernel32.LocalFree(str_ptr)
                if sid_ptr.value is not None:
                    kernel32.LocalFree(sid_ptr)

        def read_dacl_sddl(target: Path) -> str:
            sd = ctypes.c_void_p()
            sddl_ptr = ctypes.c_void_p()
            result = advapi32.GetNamedSecurityInfoW(
                str(target), 1, 0x00000004, None, None, None, None, ctypes.byref(sd)
            )
            assert result == 0, f"GetNamedSecurityInfoW failed: {result}"
            try:
                assert advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    sd, 1, 0x00000004, ctypes.byref(sddl_ptr), None
                )
                assert sddl_ptr.value is not None
                return ctypes.wstring_at(sddl_ptr.value)
            finally:
                if sddl_ptr.value is not None:
                    kernel32.LocalFree(sddl_ptr)
                if sd.value is not None:
                    kernel32.LocalFree(sd)

        user_sid = current_user_sid()
        server_dir = tmp_path / "server"
        discovery = server_dir / "server.json"
        jobs_dir = server_dir / "jobs"

        job_record.write_private_json(
            discovery,
            {
                "url": "http://127.0.0.1:8000/v1",
                "token": "real-win-bearer",
                "pid": os.getpid(),
            },
        )
        manager = JobManager(jobs_dir, config_path=None)
        try:
            for path_to_check in (server_dir, discovery, jobs_dir):
                sddl = read_dacl_sddl(path_to_check)
                match = re.match(r"^D:([A-Z]*)\((.*)\)$", sddl)
                assert match is not None, f"Unexpected SDDL on {path_to_check}: {sddl}"
                flags, aces_body = match.groups()
                assert "P" in flags, f"DACL is not protected on {path_to_check}: {sddl}"
                aces = re.findall(r"\(([^)]+)\)", f"({aces_body})")
                assert aces, f"Empty DACL on {path_to_check}: {sddl}"
                trustees = {canonical_sid(ace.split(";")[-1]) for ace in aces}
                assert trustees == {user_sid}, (
                    f"Non-owner ACE trustee on {path_to_check}: {sddl}"
                )
        finally:
            manager.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_1710_windows_worker_descendants_stop_before_the_job_finishes(tmp_path):
    child_pid = tmp_path / "child"
    worker = """
import json, pathlib, subprocess, sys
sys.stdin.readline()
child = subprocess.Popen(
    [sys.executable, "-c", "from threading import Event; Event().wait(45)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))
"""
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[sys.executable, "-c", worker, str(child_pid)],
    )
    try:
        job = manager.submit(find("qc/fake-data"), _outdir(tmp_path, "shared"))
        done = manager.wait(job.id, 10)
        assert done is not None and done.status == "succeeded"
        pid = int(child_pid.read_text(encoding="utf-8"))
        try:
            child = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        try:
            child.wait(timeout=5)
        except psutil.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
            pytest.fail(
                "The Windows worker's child kept running after the job finished"
            )
    finally:
        manager.shutdown()


def test_1322_admitted_worker_survives_a_refused_move(tmp_path):
    worker = """
import json, pathlib, runpy, sys
marker = pathlib.Path(sys.argv[1])
if marker.exists():
    runpy.run_module("wgsextract_cli.server.worker", run_name="__main__")
else:
    sys.stdin.readline()
    marker.touch()
    print('{"event":"progress","stage":"ready"}', flush=True)
    sys.stdin.readline()
    print(json.dumps({"event": "result", "result": {"status": "ok"}}))
"""
    started = tmp_path / "started"
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[sys.executable, "-c", worker, str(started)],
    )
    op = find("example-genome/download")
    params = {"target_root": str(tmp_path), "dry_run": True}
    move = desktop_data_dir() / "workspace-activity" / f"move-{os.getpid()}-a"
    move.parent.mkdir(parents=True)
    try:
        holder = manager.submit(op, params)
        events, _ = manager.events(holder.id, 2, 10)
        assert events and events[0]["stage"] == "ready"
        queued = manager.submit(op, params)
        assert queued.status == "queued"
        # A mover can briefly publish a marker, but the queued job already
        # owns admission so that move cannot proceed.
        move.touch()
        manager.cancel(holder.id)

        done = manager.wait(queued.id, 20)
        assert done is not None and done.status == "succeeded", manager.log_path(
            queued.id
        ).read_text(encoding="utf-8")
    finally:
        move.unlink(missing_ok=True)
        manager.shutdown()


def test_1710_blocked_spawn_does_not_block_status_or_cancel(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    spawn = jobs.spawn_worker

    def blocked_spawn(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return spawn(*args, **kwargs)

    monkeypatch.setattr(jobs, "spawn_worker", blocked_spawn)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    with ThreadPoolExecutor(max_workers=2) as threads:
        submitted = threads.submit(
            manager.submit, op, _outdir(tmp_path, "first"), job_id=job_id
        )
        try:
            assert entered.wait(10)
            snapshot = threads.submit(manager.get, job_id).result(timeout=3)
            assert snapshot is not None and snapshot.status == "running"
            cancelled = threads.submit(manager.cancel, job_id).result(timeout=3)
            assert cancelled is not None and "cancel_requested" in cancelled.view()
            assert "cancel_requested" not in snapshot.view()
            release.set()
            done = manager.wait(job_id, 10)
            assert done is not None and done.status == "cancelled"
        finally:
            release.set()
            manager.shutdown()
        assert submitted.result(timeout=3).id == job_id
    assert not (tmp_path / "first" / "ran").exists()


def test_1710_shutdown_does_not_wait_for_unpublished_worker(tmp_path, monkeypatch):
    entered, release, reaped = (threading.Event() for _ in range(3))
    spawn = jobs.spawn_worker

    def blocked_spawn(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        worker = spawn(*args, **kwargs)
        wait = worker.wait

        def watch_reap(*args, **kwargs):
            code = wait(*args, **kwargs)
            reaped.set()
            return code

        worker.wait = watch_reap
        return worker

    monkeypatch.setattr(jobs, "spawn_worker", blocked_spawn)
    monkeypatch.setattr(jobs, "CANCEL_GRACE_SECONDS", 1.0)
    monkeypatch.setattr(jobs, "SHUTDOWN_FLUSH_SECONDS", 1.0)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    with ThreadPoolExecutor(max_workers=2) as threads:
        submitted = threads.submit(manager.submit, op, _outdir(tmp_path, "first"))
        try:
            assert entered.wait(10)
            threads.submit(manager.shutdown).result(timeout=5)
            job = submitted.result(timeout=3)
            done = manager.get(job.id)
            assert done is not None and done.status == "interrupted"
        finally:
            release.set()
            assert reaped.wait(10)
            manager.shutdown()
    assert not (tmp_path / "first" / "ran").exists()


def test_1710_failed_launcher_thread_frees_the_job_slot(tmp_path, monkeypatch):
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    params = _outdir(tmp_path, "shared")

    def refuse_thread(self):
        raise RuntimeError("can't start new thread")

    try:
        with monkeypatch.context() as exhausted:
            exhausted.setattr(threading.Thread, "start", refuse_thread)
            failed = manager.submit(op, params)
        assert failed.status == "failed"
        later = manager.submit(op, params)
        done = manager.wait(later.id, 10)
        assert done is not None and done.status == "succeeded"
    finally:
        manager.shutdown()


def test_1735_blocked_workspace_release_does_not_block_job_records_or_worker_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_processes: list[subprocess.Popen[str]],
) -> None:
    activity = desktop_data_dir() / "workspace-activity"
    activity.mkdir(parents=True)
    entered, release, persisted = (threading.Event() for _ in range(3))
    later_id = "a4a89cb1-6ba0-4bbb-8cb7-c3501c1aed56"
    later_record = tmp_path / "jobs" / f"{later_id}.json"
    unlink = Path.unlink
    replace = os.replace

    def blocked_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if (
            path.parent == activity
            and path.name.startswith("use-")
            and not entered.is_set()
        ):
            entered.set()
            assert release.wait(10)
        unlink(path, *args, **kwargs)

    def watch_replace(source: Path, dest: Path, *args: Any, **kwargs: Any) -> None:
        replace(source, dest, *args, **kwargs)
        if (
            dest == later_record
            and json.loads(dest.read_text(encoding="utf-8"))["status"] == "succeeded"
        ):
            persisted.set()

    monkeypatch.setattr(Path, "unlink", blocked_unlink)
    monkeypatch.setattr(os, "replace", watch_replace)
    monkeypatch.setattr(jobs, "CANCEL_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(jobs, "SHUTDOWN_FLUSH_SECONDS", 0.1)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        max_jobs=2,
        worker_command=[
            sys.executable,
            "-c",
            _STARTUP_WORKER,
            str(tmp_path / "closed"),
        ],
    )
    op = find("qc/fake-data")
    with ThreadPoolExecutor(max_workers=1) as threads:
        try:
            holder = manager.submit(op, _outdir(tmp_path, "hold"))
            events, _ = manager.events(holder.id, 2, 10)
            assert events and events[0]["stage"] == "ready"
            finished = manager.submit(op, _outdir(tmp_path, "finish"))
            assert entered.wait(10)
            manager.submit(op, _outdir(tmp_path, "later"), job_id=later_id)
            assert persisted.wait(5)
            threads.submit(manager.shutdown).result(timeout=3)
            worker_processes[0].wait(timeout=3)
        finally:
            release.set()
            manager.shutdown()
    saved = manager.wait(finished.id, 10)
    assert saved is not None and saved.status == "succeeded"


def test_1710_log_enospc_reaps_worker_and_unblocks_same_folder(
    tmp_path, monkeypatch, worker_processes
):
    entered, fail = threading.Event(), threading.Event()
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    worker = """
import json, pathlib, sys
request = json.loads(sys.stdin.readline())
marker = pathlib.Path(request['params']['outdir']) / 'ran'
if not marker.exists():
    marker.touch()
    print('job log line', flush=True)
    sys.stdin.readline()
print(json.dumps({'event': 'result', 'result': {'status': 'ok'}}))
"""
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        max_jobs=2,
        worker_command=[sys.executable, "-c", worker],
    )
    log_path = manager.log_path(job_id)
    open_file = builtins.open

    class FullLog:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def write(self, text):
            if text.startswith("Job:"):
                return self.stream.write(text)
            entered.set()
            assert fail.wait(10)
            raise OSError(errno.ENOSPC, "disk full")

    wrapped = []

    def open_log(path, *args, **kwargs):
        stream = open_file(path, *args, **kwargs)
        if path == log_path and args == ("a",):
            wrapped.append(FullLog(stream))
            return wrapped[-1]
        return stream

    monkeypatch.setattr(builtins, "open", open_log)
    activity = desktop_data_dir() / "workspace-activity"
    activity.mkdir(parents=True)
    op = find("qc/fake-data")
    params = _outdir(tmp_path, "shared")
    try:
        manager.submit(op, params, job_id=job_id)
        assert entered.wait(10)
        queued = manager.submit(op, params)
        assert queued.status == "queued"
        fail.set()
        failed = manager.wait(job_id, 10)
        assert failed is not None and failed.status == "failed"
        assert failed.error and "disk full" in failed.error["message"]
        assert failed.view()["failure"]["reason"] == "disk_full"
        assert wrapped[0].closed and worker_processes[0].returncode is not None
        assert worker_processes[0].wait(timeout=5) != 0
        done = manager.wait(queued.id, 10)
        assert done is not None and done.status == "succeeded"
        assert not list(activity.iterdir())
    finally:
        fail.set()
        manager.shutdown()


def test_1710_http_cancel_conflicts_if_job_finishes_before_cancellation(
    client, work, monkeypatch
):
    result_ready, allow_result = threading.Event(), threading.Event()
    cancel_entered, allow_cancel = threading.Event(), threading.Event()
    spawn, cancel = subprocess.Popen, JobManager.cancel

    class HoldResult:
        def __init__(self, stream):
            self.stream = stream

        def __iter__(self):
            for line in self.stream:
                if json.loads(line).get("event") == "result":
                    result_ready.set()
                    assert allow_result.wait(10)
                yield line

        def close(self):
            self.stream.close()

    def hold_worker_result(command, *args, **kwargs):
        worker = spawn(command, *args, **kwargs)
        if any(
            "wgsextract_cli.server.worker" in part or "run_audited_worker" in part
            for part in command
        ):
            worker.stdout = HoldResult(worker.stdout)
        return worker

    def hold_cancel(manager, job_id, **kwargs):
        cancel_entered.set()
        assert allow_cancel.wait(10)
        return cancel(manager, job_id, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", hold_worker_result)
    monkeypatch.setattr(JobManager, "cancel", hold_cancel)
    with ThreadPoolExecutor(max_workers=1) as threads:
        try:
            code, job = client.request(
                "POST", "/ops/example-genome/list", {"target_root": str(work)}
            )
            assert code == 202 and result_ready.wait(10)
            path = f"/jobs/{job['id']}"
            response = threads.submit(client.request, "DELETE", path)
            assert cancel_entered.wait(10)
            allow_result.set()
            status, done = client.request("GET", f"{path}?wait=10")
            assert (status, done["status"]) == (200, "succeeded")
            allow_cancel.set()
            status, error = response.result(timeout=10)
            assert (status, error["error"]["code"]) == (409, "finished")
        finally:
            allow_result.set()
            allow_cancel.set()
