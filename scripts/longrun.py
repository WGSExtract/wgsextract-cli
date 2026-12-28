"""Local, resumable benchmark drivers for Linux and macOS.

For timed comparisons, size an outer agent-coord run --exclusive-lock bench
--headroom N lease from the slice. See docs/developer_setup.md#timing-leases.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import resource
import selectors
import signal
import socket
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType, TracebackType
from typing import NoReturn

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.longrun_guards import (  # noqa: E402
    KeepAwake,
    MemoryMonitor,
    lease_problem,
    parse_mib,
    slice_peak_mib,
    suggested_mib,
)
from scripts.safe_kill import safe_killpg  # noqa: E402


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_run_dir(path: Path) -> None:
    existing = path
    while not existing.exists():
        existing = existing.parent
    path.mkdir(parents=True, exist_ok=True)
    while path != existing:
        _sync_dir(path.parent)
        path = path.parent


def _publish(path: Path, text: str, *, durable: bool = False) -> None:
    pending = path.with_name(path.name + ".pending")
    with pending.open("w", encoding="utf-8") as stream:
        stream.write(text)
        if durable:
            stream.flush()
            os.fsync(stream.fileno())
    pending.replace(path)
    if durable:
        _sync_dir(path.parent)


class _Refused(SystemExit):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(code)
        self.message = message


def _abort(message: str, code: int = 65) -> NoReturn:
    print(message, file=sys.stderr)
    raise _Refused(code, message)


def _input(path: Path) -> Path:
    if not path.is_file() or not path.stat().st_size:
        _abort(f"Missing or empty local input: {path}", 66)
    return path.resolve()


def _m5(text: str) -> dict[str, str]:
    digests: dict[str, str] = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if fields[0] != "@SQ":
            continue
        tags = dict(field.split(":", 1) for field in fields[1:] if ":" in field)
        name, digest = tags.get("SN", ""), tags.get("M5", "")
        if not name or name in digests or not re.fullmatch(r"[0-9a-fA-F]{32}", digest):
            _abort(f"Missing, invalid or duplicate @SQ identity: {name!r}")
        digests[name] = digest.lower()
    if not digests:
        _abort("No @SQ identities found")
    return digests


class LongRun:
    """Own one output directory; let failures propagate out of the context."""

    def __init__(self, root: Path, *, name: str, target: str) -> None:
        self.root = root.resolve()
        self.name = name
        self.target = target
        self.host = socket.gethostname()
        self.step = "preflight"
        self.log = self.root / "driver.log"
        self._defer_signal = False
        self._pending_signal = 0
        self._awake = KeepAwake()
        self._signals: dict[
            signal.Signals, int | Callable[[int, FrameType | None], object] | None
        ] = {}

    def __enter__(self) -> LongRun:
        try:
            _make_run_dir(self.root)
            self._lock = (self.root / ".lock").open("a", encoding="utf-8")
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                self._lock.close()
                raise
        except BlockingIOError:
            _abort(f"Another driver holds the lock for {self.root}", 73)
        except OSError:
            self._alert("FAIL", 1)
            raise
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                self._signals[sig] = signal.signal(sig, self._interrupt)
            _publish(self.root / "driver.pid", f"{os.getpid()}\n")
            self._record("running")
            if blocked := self._awake.acquire(self.name):
                self._note(f"keep-awake: blocking {blocked}")
            else:
                self._note("keep-awake unavailable: this host may sleep during the run")
        except BaseException as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise
        return self

    def _interrupt(self, signum: int, _frame: FrameType | None) -> None:
        if self._defer_signal:
            self._pending_signal = signum
        else:
            raise SystemExit(128 + signum)

    def _close(self) -> None:
        try:
            (self.root / "driver.pid").unlink(missing_ok=True)
        except OSError as exc:
            print(f"Cannot remove benchmark pidfile: {exc}", file=sys.stderr)
        finally:
            self._lock.close()
            for sig, handler in self._signals.items():
                signal.signal(sig, handler)

    def _note(self, message: str) -> None:
        print(message, file=sys.stderr)
        with (self.root / "driver.log").open("a", encoding="utf-8") as log:
            print(f"{_utc()} {message}", file=log)

    def _record(self, state: str) -> None:
        with (self.root / "driver.log").open("a", encoding="utf-8") as log:
            print(f"{_utc()} {state} step={self.step} log={self.log}", file=log)
        _publish(
            self.root / "handoff.md",
            f"# {self.name}\n\n- Updated: {_utc()}\n- Host: `{self.host}`\n"
            f"- State: {state}\n- Step: `{self.step}`\n- Log: `{self.log}`\n"
            "- Resume: inspect the log and rerun the same driver in this directory. "
            "Stages with `PASS` are skipped.\n",
        )

    def _coord(self, *args: str) -> None:
        subprocess.run(
            ["agent-coord", "--as", self.name, *args], check=True, timeout=30
        )

    def _attention(self, message: str) -> None:
        """Alert without stopping the run."""
        self._send(
            f"{self.name} ATTENTION host={self.host} step={self.step} log={self.log}: "
            f"{message}"
        )
        self._note(f"ATTENTION step={self.step} {message}")

    def _alert(self, state: str, status: int) -> None:
        self._send(
            f"{self.name} {state} host={self.host} step={self.step} exit={status} log={self.log}"
        )

    def _send(self, message: str) -> None:
        try:
            self._coord("send", "--to", self.target, message)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Cannot send benchmark alert: {exc}", file=sys.stderr)

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        error: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        status = error.code if isinstance(error, SystemExit) else int(error is not None)
        status = 0 if status is None else status if isinstance(status, int) else 1
        state = "PASS" if status == 0 else "FAIL"
        self._defer_signal = True
        try:
            try:
                self._record(f"{state} exit={status}")
                if error is not None:
                    with self.log.open("a", encoding="utf-8") as log:
                        if isinstance(error, _Refused):
                            print(error.message, file=log)
                        elif not isinstance(error, SystemExit):
                            traceback.print_exception(error, file=log)
            except OSError as exc:
                print(f"Cannot write handoff: {exc}", file=sys.stderr)
            if self._pending_signal:
                status = 128 + self._pending_signal
                state = "FAIL"
                try:
                    self._record(f"{state} exit={status}")
                except OSError as exc:
                    print(f"Cannot write handoff: {exc}", file=sys.stderr)
            self._alert(state, status)
        finally:
            try:
                # Releasing the helper can wait: keep the run lock and deferred
                # signal handler until its cancellation status has been reported.
                self._awake.release()
                if self._pending_signal and status != 128 + self._pending_signal:
                    status = 128 + self._pending_signal
                    try:
                        self._record(f"FAIL exit={status}")
                    except OSError as exc:
                        print(f"Cannot write handoff: {exc}", file=sys.stderr)
                    self._alert("FAIL", status)
            finally:
                self._close()
        if self._pending_signal:
            raise SystemExit(128 + self._pending_signal)

    def hold(self, *lease_args: str) -> None:
        """Register this already-running PID; does not replace a capped `agent-coord run`."""
        self._coord(
            "hold", "--label", self.name, "--pid", str(os.getpid()), *lease_args
        )

    def check_sha256(self, path: Path, expected: str) -> None:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            _abort(f"Invalid SHA-256 pin for {path}")
        digest = hashlib.sha256()
        with _input(path).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected.lower():
            _abort(f"SHA-256 mismatch: {path} (got {digest.hexdigest()})")

    def check_reference(
        self,
        cram: Path,
        reference: Path,
        *,
        dictionary: bool = False,
        samtools: str = "samtools",
    ) -> None:
        """Compare local CRAM header identities with a FASTA or a pinned SAM dictionary."""
        cram, reference = _input(cram), _input(reference)
        header = subprocess.check_output(
            [samtools, "view", "-H", str(cram)], text=True, encoding="utf-8", timeout=60
        )
        ref = (
            reference.read_text(encoding="utf-8")
            if dictionary
            else subprocess.check_output(
                [samtools, "dict", str(reference)],
                text=True,
                encoding="utf-8",
                timeout=600,
            )
        )
        expected = _m5(ref)
        for name, digest in _m5(header).items():
            if expected.get(name) != digest:
                _abort(f"Reference M5 mismatch for {name}: {cram} vs {reference}")

    def require_slice(
        self,
        root: Path,
        *,
        lease_mib: int | None = None,
        memory_scale: float = 1,
        max_factor: float = 1.5,
    ) -> None:
        """Gate the full driver on a separately measured `slice` stage.

        Refuse a `lease_mib` that the slice's peak does not support. A lease
        already granted by `agent-coord run` only alerts: refusing it would
        waste the wait. Check those with `longrun.py size` before queueing.
        """
        _require_pass(root)
        granted = os.environ.get("COMPUTE_LEASE_MEM")
        lease = lease_mib or (int(granted) if granted else None)
        if lease is None:
            return
        peak = slice_peak_mib(root)
        if peak is None:
            self._note(f"No process-tree peak in {root}; cannot check the lease size")
        elif problem := lease_problem(
            peak, lease, scale=memory_scale, max_factor=max_factor
        ):
            if lease_mib:
                _abort(problem)
            self._attention(problem)

    def stage(self, name: str, command: Sequence[str]) -> None:
        """Run a foreground command; it must validate outputs before returning zero."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or name in {
            "driver.log",
            "driver.pid",
            "handoff.md",
        }:
            _abort(f"Invalid stage name: {name!r}", 64)
        self.step = name
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        marker = directory / "PASS"
        self.log = directory / "stage.log"
        if marker.is_file():
            self._record("skipped (PASS)")
            return
        self._record("running")
        with self.log.open("a", encoding="utf-8") as log:
            print(f"\n{_utc()} attempt", file=log, flush=True)
            start = time.monotonic()
            status, rss, tree_rss = self._measure(command, log.fileno())
            wall = time.monotonic() - start
            os.fsync(log.fileno())
        _sync_dir(self.root)
        _publish(
            directory / "metrics.json",
            json.dumps(
                {
                    "exit_code": status,
                    "wall_seconds": wall,
                    "peak_rss_kib": rss,
                    "peak_tree_rss_kib": tree_rss,
                }
            )
            + "\n",
            durable=True,
        )
        if status:
            raise SystemExit(status)
        _publish(marker, f"{_utc()}\n", durable=True)
        self._record("stage passed")

    def _drain_wakeup(self, fd: int) -> None:
        while True:
            try:
                chunk = os.read(fd, 1024)
            except BlockingIOError:
                return
            if not chunk:
                return
            for signum in chunk:
                if signum in (signal.SIGINT, signal.SIGTERM):
                    self._pending_signal = signum

    def _wait_child(
        self, child: subprocess.Popen[bytes], wake_read: int
    ) -> tuple[int, resource.struct_rusage]:
        with selectors.DefaultSelector() as selector:
            selector.register(wake_read, selectors.EVENT_READ)
            while True:
                self._drain_wakeup(wake_read)
                if self._pending_signal:
                    raise SystemExit(128 + self._pending_signal)
                pid, raw, usage = os.wait4(child.pid, os.WNOHANG)
                if pid == child.pid:
                    status = child.returncode = os.waitstatus_to_exitcode(raw)
                    return status, usage
                selector.select()

    def _measure(
        self, command: Sequence[str], output: int
    ) -> tuple[int, int, int | None]:
        child: subprocess.Popen[bytes] | None = None
        monitor: MemoryMonitor | None = None
        status: int | None = None
        wake_read = -1
        wake_write = -1
        previous_wakeup = -1
        wakeup_installed = False
        previous_chld: int | Callable[[int, FrameType | None], object] | None = None
        chld_installed = False
        try:
            # Defer signals across spawn and wait, using a wakeup pipe so a signal
            # delivered before wait4() cannot sleep until the child exits.
            self._defer_signal = True
            wake_read, wake_write = os.pipe()
            os.set_blocking(wake_read, False)
            os.set_blocking(wake_write, False)
            previous_chld = signal.signal(signal.SIGCHLD, lambda _sig, _frame: None)
            chld_installed = True
            previous_wakeup = signal.set_wakeup_fd(
                wake_write, warn_on_full_buffer=False
            )
            wakeup_installed = True
            self._drain_wakeup(wake_read)
            if self._pending_signal:
                raise SystemExit(128 + self._pending_signal)
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
                pass_fds=(self._lock.fileno(),),
            )
            monitor = MemoryMonitor(child.pid, self._attention)
            monitor.start()
            exit_status, usage = self._wait_child(child, wake_read)
            status = exit_status
        finally:
            self._defer_signal = True
            try:
                try:
                    if wakeup_installed:
                        signal.set_wakeup_fd(previous_wakeup)
                        self._drain_wakeup(wake_read)
                    if chld_installed and previous_chld is not None:
                        signal.signal(signal.SIGCHLD, previous_chld)
                finally:
                    if wake_read >= 0:
                        os.close(wake_read)
                    if wake_write >= 0:
                        os.close(wake_write)
            finally:
                try:
                    if child is not None and (status != 0 or self._pending_signal):
                        # A failed or interrupted leader may already be reaped while its workers are still alive.
                        try:
                            safe_killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        child.wait()
                finally:
                    if monitor is not None:
                        monitor.stop()
                    self._defer_signal = False
        if self._pending_signal:
            raise SystemExit(128 + self._pending_signal)
        rss = usage.ru_maxrss
        if sys.platform == "darwin":
            rss = (rss + 1023) // 1024
        tree_rss = monitor.peak_rss_kib
        # The OS peak catches spikes between samples, but only counts for the
        # stage when clearly above what it inherited; kernel counters are inexact.
        if tree_rss and rss > 1.1 * _inherited_peak_kib():
            tree_rss = max(tree_rss, rss)
        code = 128 - exit_status if exit_status < 0 else exit_status
        return code, rss, tree_rss


def _inherited_peak_kib() -> int:
    """The part of a child's ru_maxrss that can be this driver's memory.

    Linux carries the peak of the program that calls exec into the new one.
    RUSAGE_SELF would also include whatever this driver inherited.
    """
    if sys.platform == "darwin":
        return 0
    status = Path("/proc/self/status").read_text(encoding="utf-8")
    peak = re.search(r"^VmHWM:\s+(\d+) kB$", status, re.MULTILINE)
    return int(peak[1]) if peak else sys.maxsize


def _require_pass(root: Path) -> None:
    if not (root / "slice" / "PASS").is_file():
        _abort(f"No successful sizing slice in {root}; run and review it first")


def _size(args: argparse.Namespace) -> int:
    """Check a lease before it queues; print the size to request."""
    _require_pass(args.root)
    peak = slice_peak_mib(args.root)
    if peak is None:
        _abort(f"No process-tree peak in {args.root}; rerun the slice to size a lease")
    try:
        if args.mem is None:
            print(f"{suggested_mib(peak, args.memory_scale)}M")
            return 0
        lease = parse_mib(args.mem)
        problem = lease_problem(
            peak, lease, scale=args.memory_scale, max_factor=args.max_factor
        )
    except ValueError as exc:
        _abort(str(exc), 64)
    if problem:
        _abort(problem)
    print(f"{lease}M")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    size = commands.add_parser("size", help="Size a full run's lease from its slice")
    size.add_argument("root", type=Path, help="Directory that holds slice/PASS")
    size.add_argument("--mem", help="Lease you plan to request, for example 6G")
    size.add_argument(
        "--memory-scale",
        type=float,
        default=1,
        help="Full-run memory divided by slice memory (default: 1)",
    )
    size.add_argument(
        "--max-factor",
        type=float,
        default=1.5,
        help="Refuse a lease above this multiple of the scaled peak (default: 1.5)",
    )
    return _size(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
