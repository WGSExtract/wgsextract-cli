from __future__ import annotations

import atexit
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core import stop
from wgsextract_cli.core._windows_job import WindowsJob
from wgsextract_cli.core.download_progress import CancelEvent
from wgsextract_cli.core.errors import ToolLaunchError
from wgsextract_cli.core.windows_arm64 import check_windows_arm64_launch

if TYPE_CHECKING:
    import psutil

    from wgsextract_cli.core._posix_process_run import PosixProcessRun

_Popen = subprocess.Popen
_getpgid: Callable[[int], int] | None = getattr(os, "getpgid", None)
_sigkill: int | None = getattr(signal, "SIGKILL", None)
_owned_groups: weakref.WeakKeyDictionary[subprocess.Popen[Any], int] = (
    weakref.WeakKeyDictionary()
)
_owned_jobs: weakref.WeakKeyDictionary[subprocess.Popen[Any], WindowsJob] = (
    weakref.WeakKeyDictionary()
)


_MAX_POSIX_PID = 0x7FFFFFFF
_ERROR_FILENAME_EXCED_RANGE = 206


def _valid_posix_pgid(value: Any) -> int | None:
    """Return ``value`` only when it is an exact ``int`` in ``2..0x7fffffff``.

    Rejects non-ints (including ``bool`` and mocks whose ``__int__`` coerces to 1),
    ``<= 0`` (``killpg(0, ...)`` signals our own process group), ``1``
    (``killpg(1, ...)`` calls ``kill(-1, ...)`` on Linux, signalling every process
    owned by the current user), and values above 32-bit signed ``pid_t`` max
    (which can narrow to ``-1`` or ``0`` across C/syscall boundaries).
    """
    if type(value) is int and 1 < value <= _MAX_POSIX_PID:
        return value
    return None


def _require_valid_posix_pgid(
    value: object, *, label: str = "POSIX process group id"
) -> int:
    valid = _valid_posix_pgid(value)
    if valid is None:
        raise ValueError(
            f"Refusing to signal invalid {label}: {value!r} ({type(value).__name__})"
        )
    return valid


def safe_killpg(pgid: object, sig: int) -> bool:
    """Signal POSIX process group ``pgid`` after enforcing ``type(pgid) is int and 1 < pgid <= 0x7fffffff``.

    Raises ``ValueError`` for invalid ``pgid`` (including ``bool``, ``MagicMock``,
    ``None``, ``0``, ``1``, negative ints, or values > ``0x7fffffff``) so broken
    mocks or missing PIDs fail loudly instead of calling ``kill(0, ...)`` or
    ``kill(-1, ...)`` (#2711).
    Returns ``True`` when ``os.killpg`` succeeded, or ``False`` when POSIX
    ``killpg`` is unavailable on this platform.
    """
    valid_pgid = _require_valid_posix_pgid(pgid)
    killpg: Callable[[int, int], None] | None = getattr(os, "killpg", None)
    if killpg is None:
        return False
    killpg(valid_pgid, sig)
    return True


def safe_kill_pid(pid: object, sig: int) -> bool:
    """Signal process ``pid`` after enforcing ``type(pid) is int and 1 < pid <= 0x7fffffff``."""
    valid_pid = _require_valid_posix_pgid(pid, label="POSIX process id")
    os.kill(valid_pid, sig)
    return True


def _process_finished(proc: subprocess.Popen[Any]) -> bool:
    """Return True only when ``proc`` reports a real integer exit code."""
    rc = _Popen.poll(proc) if isinstance(proc, _Popen) else proc.poll()
    return type(rc) is int


def remember_process_group(process: subprocess.Popen[Any]) -> None:
    """Record the POSIX group of a tool launched with process_group_kwargs."""
    if not uses_windows_processes():
        pid = getattr(process, "pid", None)
        _owned_groups[process] = _require_valid_posix_pgid(pid)


def uses_windows_processes() -> bool:
    # This is the OS executing Popen, not the platform selected for tool
    # discovery (which can be substituted in cross-platform tests).
    return os.name == "nt"


def _is_reconcilable_handle(process: subprocess.Popen[Any]) -> bool:
    """Return True when ``process`` has a validated PID or owned job/group."""
    if process in _owned_jobs or process in _owned_groups:
        return True
    return _valid_posix_pgid(getattr(process, "pid", None)) is not None


def _long_windows_program(command: Sequence[Any], error: OSError) -> str | None:
    """The .exe whose own path made CreateProcess refuse ``command``, if any."""
    if getattr(error, "winerror", None) != _ERROR_FILENAME_EXCED_RANGE or not command:
        return None
    from wgsextract_cli.core.windows_native_paths import _long_path

    name: str = os.fspath(command[0])
    if not PureWindowsPath(name).suffix:
        name += ".exe"  # CreateProcess adds it too
    program = os.path.abspath(name) if os.path.dirname(name) else shutil.which(name)
    # Windows starts batch files through cmd.exe, which parses the command line
    # itself; their launch must not change.
    if (
        program
        and PureWindowsPath(program).suffix.casefold() == ".exe"
        and _long_path(program)
    ):
        return program
    return None


# The app's scripts import this to tell this launcher from the ones before it,
# which start a tool on Windows ARM64 without checking it.
LAUNCH_CHECKS_WINDOWS_ARM64 = True


def launch_program[T](
    launch: Callable[..., T],
    command: Sequence[Any],
    *,
    executable: str | None = None,
    **kwargs: Any,
) -> T:
    """Start an external tool: every launch in the CLI ends here.

    On Windows ARM64 the program is checked first, also when a caller that ran
    the check itself passes the result as ``executable``. A native program keeps
    its argv, as tools write argv[0] into their output's headers.

    Also starts a program whose own path is 260 characters or more.
    CreateProcess can't take such a path from the command line (WinError 206),
    but accepts it as a separate application name. Only that failure is retried,
    so every launch that works by itself is unchanged.
    """
    words = [str(part) for part in command]
    if executable is not None:
        words[:1] = [executable]  # Windows starts this, whatever argv[0] says
    try:
        checked = check_windows_arm64_launch(words)
    except ValueError as error:
        raise ToolLaunchError(str(error)) from error
    if executable is not None:
        # The absolute path that was checked: Windows would search again for a
        # relative one, and could find another program.
        executable = checked or words[0]
    else:
        executable = checked
        if words and words[0] != str(command[0]):
            command = words  # a script, which Windows finds by argv[0]
    if executable is not None:
        # Never retry a checked program by searching for argv[0] again.
        return launch(command, executable=executable, **kwargs)
    try:
        return launch(command, **kwargs)
    except OSError as error:
        program = _long_windows_program(command, error)
        if program is None:
            raise
    return launch(command, executable=program, **kwargs)


class ProcessRegistry:
    """Tracks running subprocesses so they can be terminated on exit.

    Each process belongs to the ``process_scope`` of the execution context
    that started it, so cancelling one library call stops only its tools."""

    def __init__(self) -> None:
        self.processes: dict[str, set[subprocess.Popen[Any]]] = {}
        self._scopes: weakref.WeakKeyDictionary[subprocess.Popen[Any], object] = (
            weakref.WeakKeyDictionary()
        )
        self._lock = threading.Lock()
        self._refusing_all = False
        self._refusing: set[object] = set()
        self._posix_run: PosixProcessRun | None = None
        self._spawn_owner: ContextVar[PosixProcessRun | None] = ContextVar(
            "process_spawn_owner", default=None
        )

    @contextmanager
    def track_detached_tools(self) -> Iterator[None]:
        """Track tools across launcher exit for the duration of a CLI run."""
        if uses_windows_processes():
            yield
            return
        from wgsextract_cli.core._posix_process_run import PosixProcessRun

        previous = self._posix_run
        run = self._posix_run = PosixProcessRun()
        token = self._spawn_owner.set(run)
        try:
            yield
        finally:
            try:
                run.close_admission()
                run.cleanup()
            finally:
                self._spawn_owner.reset(token)
                self._posix_run = previous

    def register_process(self, key: str, process: subprocess.Popen[Any]) -> bool:
        """Register ``process`` under ``key``; return False when refused by cancel."""
        from wgsextract_cli.core.execution_context import current

        scope = current().process_scope
        with self._lock:
            self.processes.setdefault(key, set()).add(process)
            self._scopes[process] = scope
            if uses_windows_processes():
                # Popen closes the primary thread handle before returning. Assign
                # immediately, but the launcher may have already spawned a child.
                handle = getattr(process, "_handle", None)
                if isinstance(handle, int) and process not in _owned_jobs:
                    try:
                        _owned_jobs[process] = WindowsJob(handle)
                    except OSError:
                        if process.returncode is None and process.poll() is None:
                            logging.warning(
                                "Could not assign process %s to a Windows job; "
                                "falling back to taskkill.",
                                process.pid,
                                exc_info=True,
                            )
            refusing = self._refusing_all or (
                scope is not None and scope in self._refusing
            )
        if refusing:
            # Started after cancel(): it raced the cleanup, so stop it now.
            try:
                terminate_trees([process])
            finally:
                if (run := self._spawn_owner.get()) is not None:
                    run.cleanup(scope, rescan=True)
                # Reconcile validated handles under _lock: drop confirmed-stopped
                # processes so refused launches do not leak, while retaining any
                # valid survivor even if terminate_trees() raised on a bad handle.
                # Non-reconcilable handles (invalid PID / completed pid=0 stand-in)
                # are always removed from both maps so they never stay tracked.
                if _is_reconcilable_handle(process):
                    if self._reconcile_terminated([(key, process, scope)]):
                        if uses_windows_processes() and (
                            job := _owned_jobs.get(process)
                        ):
                            job.close()
                        _owned_groups.pop(process, None)
                else:
                    with self._lock:
                        processes = self.processes.get(key)
                        if processes:
                            processes.discard(process)
                            if not processes:
                                del self.processes[key]
                        self._scopes.pop(process, None)
            return False
        return True

    def spawn(
        self,
        key: str,
        command: Sequence[str],
        *,
        new_group: bool = True,
        factory: Callable[..., subprocess.Popen[Any]] | None = None,
        private_arguments: bool = False,
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        """Start and register a tool before a Windows launcher can spawn children."""
        from wgsextract_cli.core.windows_native_paths import validate_native_paths

        executable = kwargs.get("executable")
        validate_native_paths(
            [executable, *command[1:]] if executable else command,
            env=kwargs.get("env"),
            private_arguments=private_arguments,
            cwd=kwargs.get("cwd"),
        )
        if (
            not uses_windows_processes()
            or threading.current_thread() is not threading.main_thread()
        ):
            return self._spawn(key, command, new_group, factory, **kwargs)

        from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor

        started: list[subprocess.Popen[Any]] = []

        def launch() -> subprocess.Popen[Any]:
            process = self._spawn(key, command, new_group, factory, **kwargs)
            started.append(process)
            return process

        # A main-thread signal can run between CreateProcess and registration.
        # Let the worker complete ownership before unwinding an interrupted launch.
        try:
            pool = ContextThreadPoolExecutor(max_workers=1)
            try:
                # Have a tracked worker before submitting a launch that owns a handle.
                pool.submit(lambda: None).result()
                return pool.submit(launch).result()
            finally:
                # The launch may not have registered yet. Finish the handoff
                # before its exception path can terminate and reap the child.
                pool.finish_launch()
        except (KeyboardInterrupt, SystemExit):
            if started:
                terminate_trees(started)
                close_pipes(started[0])
                self._unregister_process(key, started[0])
            raise

    def _spawn(
        self,
        key: str,
        command: Sequence[str],
        new_group: bool,
        factory: Callable[..., subprocess.Popen[Any]] | None,
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        flags = process_group_kwargs() if new_group else {}
        ownership: AbstractContextManager[dict[str | bytes, str | bytes] | None] = (
            nullcontext()
        )
        if uses_windows_processes():
            flags["creationflags"] = (
                flags.get("creationflags", 0) | 0x4
            )  # CREATE_SUSPENDED
        elif (run := self._spawn_owner.get()) is not None:
            from wgsextract_cli.core.execution_context import current

            ownership = run.launch_environment(
                current().process_scope, kwargs.get("env")
            )
        launch = factory or subprocess.Popen
        process: subprocess.Popen[Any] | None = None
        try:
            with ownership as env:
                if env is not None:
                    kwargs["env"] = env
                process = launch_program(launch, command, **flags, **kwargs)
                if new_group:
                    remember_process_group(process)
                admitted = self.register_process(key, process)
            if admitted and uses_windows_processes() and process.poll() is None:
                # Popen closes the primary thread handle; psutil can resume by PID.
                import psutil

                try:
                    psutil.Process(process.pid).resume()
                except psutil.NoSuchProcess:
                    pass  # Cancellation can terminate the suspended launcher.
        except BaseException:
            if process is not None:
                terminate_trees([process])
                close_pipes(process)
                self.unregister_process(key, process)
            raise
        return process

    def wait_for_descendants(
        self,
        process: subprocess.Popen[Any],
        checkpoint: Callable[[], None],
        *,
        timeout: float | None = None,
    ) -> bool:
        """Wait for a Windows job to finish before consuming or removing its logs."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.has_live_windows_job(process):
            stop.checkpoint()
            checkpoint()
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def has_live_windows_job(self, process: subprocess.Popen[Any]) -> bool:
        if uses_windows_processes() and (job := _owned_jobs.get(process)):
            return job.has_processes()
        return False

    def unregister_process(
        self, key: str, process: subprocess.Popen[Any], *, wait_for_tree: bool = True
    ) -> None:
        def tree_alive() -> bool:
            if uses_windows_processes():
                return self.has_live_windows_job(process)
            group = _owned_groups.get(process)
            return group is not None and _group_has_live_members(group)

        if wait_for_tree and tree_alive():
            from wgsextract_cli.core.execution_context import context_thread

            # Returning from the launcher is not a request to stop its tools.
            def unregister_after_tree() -> None:
                while tree_alive():
                    time.sleep(0.1)
                self._unregister_process(key, process)

            context_thread(unregister_after_tree, daemon=True).start()
            return
        self._unregister_process(key, process)

    def _unregister_process(self, key: str, process: subprocess.Popen[Any]) -> None:
        with self._lock:
            processes = self.processes.get(key)
            if processes:
                processes.discard(process)
                self._scopes.pop(process, None)
                if not processes:
                    del self.processes[key]
        if uses_windows_processes() and (job := _owned_jobs.get(process)):
            job.close()
        _owned_groups.pop(process, None)

    def cancel(self, scope: object | None = None) -> None:
        """Terminate the registered processes of ``scope`` (every process when
        None), and any it registers until ``accept_new(scope)``."""
        with self._lock:
            if scope is None:
                self._refusing_all = True
            else:
                self._refusing.add(scope)
        self.cleanup(scope)

    def accept_new(self, scope: object | None = None) -> None:
        """Let processes of ``scope`` (None: all) run again after ``cancel()``."""
        with self._lock:
            if scope is None:
                self._refusing_all = False
            else:
                self._refusing.discard(scope)

    def _reconcile_terminated(
        self, items: Sequence[tuple[str, subprocess.Popen[Any], object]]
    ) -> list[subprocess.Popen[Any]]:
        """Reconcile ownership after termination: keep survivors, drop exited."""
        exited: list[subprocess.Popen[Any]] = []
        with self._lock:
            for key, process, proc_scope in items:
                if process.poll() is None:
                    self.processes.setdefault(key, set()).add(process)
                    self._scopes[process] = proc_scope
                else:
                    processes = self.processes.get(key)
                    if processes:
                        processes.discard(process)
                        if not processes:
                            del self.processes[key]
                    self._scopes.pop(process, None)
                    exited.append(process)
        return exited

    def cleanup(self, scope: object | None = None) -> None:
        """Terminate registered process trees (only ``scope``'s when given),
        escalating Unix groups to SIGKILL."""
        with self._lock:
            stopped: list[tuple[str, subprocess.Popen[Any], object]] = []
            for key in list(self.processes):
                processes = self.processes[key]
                chosen = {
                    p
                    for p in processes
                    if scope is None or self._scopes.get(p) is scope
                }
                for process in chosen:
                    stopped.append((key, process, self._scopes.pop(process, None)))
                processes -= chosen
                if not processes:
                    del self.processes[key]
        try:
            terminate_trees([process for _, process, _ in stopped])
        finally:
            if (run := self._posix_run) is not None:
                run.cleanup(scope)
            # Keep unconfirmed validated survivors and drop confirmed-exited
            # processes even when terminate_trees() raises on an invalid handle,
            # while never re-registering invalid handles.
            reconcilable = [
                item for item in stopped if _is_reconcilable_handle(item[1])
            ]
            if reconcilable:
                self._reconcile_terminated(reconcilable)

    def shutdown(self) -> None:
        """Stop admitting POSIX launches before cleaning up the whole CLI."""
        if (run := self._posix_run) is not None:
            run.close_admission()
        self.cleanup()


def wait_with_cancel(
    process: subprocess.Popen[Any], cancel_event: CancelEvent | None = None
) -> bool:
    """Wait for a process, terminating its tree and reaping it on cancellation."""
    while True:
        stop.checkpoint()
        if cancel_event and cancel_event.is_set():
            logging.info("Terminating process %s due to cancellation.", process.pid)
            terminate_trees([process])
            return False
        if process.poll() is not None:
            return process.returncode == 0
        time.sleep(0.1)


def is_sigpipe(returncode: int) -> bool:
    sigpipe = getattr(signal, "SIGPIPE", None)
    return sigpipe is not None and returncode in (-sigpipe, 128 + sigpipe)


def _terminate_windows_trees(processes: list[subprocess.Popen[Any]]) -> None:
    unowned = []
    owned = []
    for proc in processes:
        if job := _owned_jobs.get(proc):
            job.terminate()
            owned.append((proc, job))
        else:
            unowned.append(proc)

    valid_unowned, invalid_error = _terminate_unowned_windows_trees(unowned)
    deadline = time.monotonic() + 2
    _reap(valid_unowned, deadline)
    for proc, job in owned:
        try:
            # Wait for the launcher itself, not any pipe relays in _RelayedPopen.
            _Popen.wait(proc, timeout=max(0.0, deadline - time.monotonic()))
            while job.has_processes():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logging.warning("Timed out waiting for job %s to empty.", proc.pid)
                    break
                time.sleep(min(remaining, 0.01))
        except subprocess.TimeoutExpired:
            logging.warning("Timed out waiting for cancelled process %s.", proc.pid)
        finally:
            if not job.has_processes():
                job.close()
    if invalid_error is not None:
        raise invalid_error


def _terminate_unowned_windows_trees(
    processes: list[subprocess.Popen[Any]],
) -> tuple[list[subprocess.Popen[Any]], ValueError | None]:
    command = ["taskkill", "/F", "/T"]
    valid_procs: list[subprocess.Popen[Any]] = []
    pids: list[str] = []
    invalid_error: ValueError | None = None
    for proc in processes:
        if _process_finished(proc):
            valid_procs.append(proc)
            continue
        try:
            pid = _require_valid_posix_pgid(
                getattr(proc, "pid", None), label="process id"
            )
        except ValueError as error:
            if invalid_error is None:
                invalid_error = error
            continue
        valid_procs.append(proc)
        pids.append(str(pid))
    if not pids:
        return valid_procs, invalid_error
    for pid_text in pids:
        command.extend(("/PID", pid_text))
    label = ", ".join(pids)
    try:
        # Only for unowned processes. Batch PIDs for a single bounded launch.
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode:
            logging.warning(
                "Process tree %s could not be terminated (taskkill exit %s).",
                label,
                result.returncode,
            )
    except (OSError, subprocess.TimeoutExpired):
        logging.warning("Process %s could not be terminated.", label, exc_info=True)
    for proc in valid_procs:
        if not _process_finished(proc):
            try:
                proc.kill()
            except OSError:
                logging.debug(
                    "Process %s could not be killed.", proc.pid, exc_info=True
                )
    return valid_procs, invalid_error


def _reap(processes: Sequence[subprocess.Popen[Any]], deadline: float) -> None:
    for proc in processes:
        try:
            # A relay may be blocked on its destination, not on this child.
            if isinstance(proc, _Popen):
                _Popen.wait(proc, timeout=max(0.0, deadline - time.monotonic()))
            else:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            logging.warning("Timed out reaping process %s.", proc.pid)


def _group_has_live_members(pgid: object) -> bool:
    valid_pgid = _require_valid_posix_pgid(pgid)
    if hasattr(os, "killpg") and _getpgid is not None:
        try:
            safe_killpg(valid_pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # A dead launcher may leave a running descendant, or only zombies
        # waiting for their new parent to reap them. killpg(0) sees both.
        import psutil

        for pid in psutil.pids():
            try:
                if (
                    _getpgid(pid) == valid_pgid
                    and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
                ):
                    return True
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
            except (PermissionError, psutil.AccessDenied):
                return True
    return False


def _outside_group(pid: object, pgid: object | None) -> set[psutil.Process]:
    """Snapshot descendants (such as a nested CLI's tools) before signalling."""
    valid_pid = _require_valid_posix_pgid(pid, label="POSIX process id")
    valid_pgid = None if pgid is None else _require_valid_posix_pgid(pgid)
    import psutil

    outside: set[psutil.Process] = set()
    if _getpgid is not None:
        with suppress(psutil.Error):
            for child in psutil.Process(valid_pid).children(recursive=True):
                with suppress(ProcessLookupError, PermissionError):
                    if valid_pgid is None or _getpgid(child.pid) != valid_pgid:
                        outside.add(child)
    return outside


def _live(process: psutil.Process) -> bool:
    import psutil

    try:
        return bool(process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def terminate_trees(processes: Sequence[subprocess.Popen[Any]]) -> None:
    """Terminate these processes' trees and reap their direct children."""
    if not processes:
        return
    if uses_windows_processes():
        _terminate_windows_trees(list(processes))
        return
    assert _getpgid is not None and hasattr(os, "killpg") and _sigkill is not None
    import psutil

    valid_procs: list[subprocess.Popen[Any]] = []
    groups: set[int] = set()
    direct: list[subprocess.Popen[Any]] = []
    outside: set[psutil.Process] = set()
    invalid_error: ValueError | None = None
    for proc in processes:
        raw_pgid = _owned_groups.get(proc)
        launcher_alive = not _process_finished(proc)
        if raw_pgid is None and not launcher_alive:
            continue
        try:
            pgid = None if raw_pgid is None else _require_valid_posix_pgid(raw_pgid)
            pid = _require_valid_posix_pgid(
                getattr(proc, "pid", None), label="POSIX process id"
            )
        except ValueError as error:
            if invalid_error is None:
                invalid_error = error
            continue
        valid_procs.append(proc)
        try:
            if pgid is None:
                pgid = _valid_posix_pgid(_getpgid(pid))
            if launcher_alive:
                outside.update(_outside_group(pid, pgid if pgid == pid else None))
            if pgid is not None and pgid == pid:
                if safe_killpg(pgid, signal.SIGTERM):
                    groups.add(pgid)
            else:
                proc.terminate()
                direct.append(proc)
        except (OSError, TypeError):
            logging.debug("Process %s could not be terminated.", pid, exc_info=True)

    for child in outside:
        with suppress(psutil.Error):
            child.terminate()
    deadline = time.monotonic() + 0.5
    while groups or direct or outside:
        # Reap the leaders before testing group existence: a zombie leader
        # alone would otherwise keep killpg(0) succeeding.
        for proc in valid_procs:
            _process_finished(proc)
        live_leaders = {
            proc_pid
            for proc in valid_procs
            if proc.returncode is None
            and (proc_pid := _valid_posix_pgid(getattr(proc, "pid", None))) is not None
        }
        groups = {
            pgid
            for pgid in groups
            if pgid in live_leaders or _group_has_live_members(pgid)
        }
        direct = [proc for proc in direct if proc.returncode is None]
        outside = {child for child in outside if _live(child)}
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not (groups or direct or outside):
            break
        time.sleep(min(remaining, 0.01))

    for pgid in groups:
        with suppress(ProcessLookupError):
            try:
                safe_killpg(pgid, _sigkill)
            except PermissionError:
                logging.debug(
                    "Process group %s could not be killed.", pgid, exc_info=True
                )
    for proc in valid_procs:
        proc_pid = _valid_posix_pgid(getattr(proc, "pid", None))
        if proc_pid is not None and proc_pid not in groups and proc.returncode is None:
            with suppress(OSError, TypeError):
                proc.kill()
    for child in outside:
        with suppress(psutil.Error):
            child.kill()
    _reap(valid_procs, time.monotonic() + 2)
    if invalid_error is not None:
        raise invalid_error


def close_pipes(process: subprocess.Popen[Any]) -> None:
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            with suppress(OSError):
                stream.close()


@contextmanager
def managed_process(
    command: Sequence[str],
    *,
    new_group: bool = True,
    registry: ProcessRegistry | None = None,
    **kwargs: Any,
) -> Iterator[subprocess.Popen[Any]]:
    """Own a direct tool and its streams even if its caller stops early."""
    from wgsextract_cli.core.ref_library.lookup import restricted_hts_env

    env = restricted_hts_env(command, kwargs.pop("env", None))
    if env is not None:
        kwargs["env"] = env
    registry = registry or proc_registry
    key = str(command[0])
    process = registry.spawn(key, command, new_group=new_group, **kwargs)
    try:
        yield process
    finally:
        try:
            terminate_trees([process])
        finally:
            close_pipes(process)
            registry.unregister_process(key, process, wait_for_tree=False)


def wait_for_process(
    process: subprocess.Popen[Any],
    timeout: float | None = None,
    *,
    checkpoint: Callable[[], None] | None = stop.checkpoint,
) -> int:
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if checkpoint is not None:
            checkpoint()
        remaining = 0.1 if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            code = process.wait(timeout=min(remaining, 0.1))
        except subprocess.TimeoutExpired:
            if (
                timeout is not None
                and deadline is not None
                and time.monotonic() >= deadline
            ):
                raise subprocess.TimeoutExpired(process.args, timeout) from None
        else:
            if checkpoint is not None:
                checkpoint()
            return code


def run_captured(
    command: Sequence[str],
    *,
    timeout: float,
    stdin: Any = subprocess.DEVNULL,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = False,
    checkpoint: Callable[[], None] = stop.checkpoint,
    during_cleanup: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a bounded tool query without inheritable pipes blocking teardown."""
    if not during_cleanup:
        checkpoint()
    with (
        tempfile.TemporaryFile(
            encoding="utf-8", mode="w+t", errors="replace"
        ) as stdout,
        tempfile.TemporaryFile(
            encoding="utf-8", mode="w+t", errors="replace"
        ) as stderr,
    ):
        try:
            with managed_process(
                command,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                cwd=cwd,
                env=env,
                # The cancelled operation refuses new tools, but a bounded
                # cleanup tool still has to run to release external resources.
                registry=ProcessRegistry() if during_cleanup else None,
            ) as process:
                code = wait_for_process(
                    process, timeout, checkpoint=None if during_cleanup else checkpoint
                )
        except subprocess.TimeoutExpired as error:
            stdout.seek(0)
            stderr.seek(0)
            error.output = stdout.read().encode()
            error.stderr = stderr.read().encode()
            raise
        stdout.seek(0)
        stderr.seek(0)
        result = subprocess.CompletedProcess(
            command, code, stdout.read(), stderr.read()
        )
    if check:
        result.check_returncode()
    return result


def run_captured_pipes(
    command: Sequence[str],
    *,
    timeout: float,
    checkpoint: Callable[[], None],
    cwd: str | None = None,
    executable: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Capture a bounded probe whose wrapper may exit before closing its pipes."""
    checkpoint()
    try:
        with managed_process(
            command,
            executable=executable,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
        ) as process:
            deadline = time.monotonic() + timeout
            if sys.platform == "win32":
                stdout, stderr = _read_windows_probe_pipes(
                    process, deadline, checkpoint
                )
                code = wait_for_process(
                    process,
                    max(0.0, deadline - time.monotonic()),
                    checkpoint=checkpoint,
                )
            else:
                while True:
                    checkpoint()
                    remaining = max(0.0, deadline - time.monotonic())
                    try:
                        stdout, stderr = process.communicate(
                            timeout=min(remaining, 0.1)
                        )
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise
                code = process.returncode
    except subprocess.TimeoutExpired as error:
        checkpoint()
        error.timeout = timeout
        raise
    except (OSError, subprocess.SubprocessError):
        checkpoint()
        raise
    checkpoint()
    assert code is not None
    return subprocess.CompletedProcess(command, code, stdout, stderr)


if sys.platform == "win32":

    def _read_windows_probe_pipes(
        process: subprocess.Popen[str], deadline: float, checkpoint: Callable[[], None]
    ) -> tuple[str, str]:
        import _winapi
        import io
        import msvcrt

        # communicate() would leave blocked reader threads on Windows if an
        # untracked child still owns a writer. Read only bytes already available.
        assert isinstance(process.stdout, io.TextIOWrapper)
        assert isinstance(process.stderr, io.TextIOWrapper)
        streams = (process.stdout, process.stderr)
        buffers = [bytearray(), bytearray()]
        pending = {stream.fileno(): i for i, stream in enumerate(streams)}
        while pending:
            checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, 0)
            read = False
            for fd, index in tuple(pending.items()):
                try:
                    available = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(fd))[0]
                except OSError as error:
                    if error.winerror != _winapi.ERROR_BROKEN_PIPE:
                        raise
                    del pending[fd]
                    continue
                assert isinstance(available, int)
                if available:
                    buffers[index].extend(os.read(fd, min(available, 65536)))
                    read = True
            if pending and not read:
                time.sleep(min(remaining, 0.05))
        out, err = (
            buf.decode(stream.encoding, errors="replace")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            for buf, stream in zip(buffers, streams, strict=True)
        )
        return out, err


proc_registry = ProcessRegistry()


def cleanup_processes() -> None:
    """Entry point for atexit and normal CLI shutdown."""
    proc_registry.shutdown()


atexit.register(cleanup_processes)


def process_group_kwargs() -> dict[str, Any]:
    if uses_windows_processes():
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}
