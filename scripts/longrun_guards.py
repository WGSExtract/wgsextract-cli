"""Sleep, lease-size and memory-pressure guards for scripts/longrun.py."""

from __future__ import annotations

import json
import math
import os
import re
import selectors
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

GIB = 1 << 30
HEADROOM = 1.25  # above the slice's scaled peak, when suggesting a lease
MIN_EXCESS_MIB = 1024  # smaller savings don't justify resizing a lease

BUCKET_SECONDS = 60.0
SUSTAINED_SECONDS = 600.0
REPEAT_SECONDS = 3600.0
STALLED_SHARE = 0.2  # of wall time with every task waiting for memory
SWAP_BYTES_PER_SECOND = 10 * (1 << 20)  # #872's Metal run averaged about 20 MiB/s

PROC = Path("/proc")
CGROUPS = Path("/sys/fs/cgroup")

# The holder ends when this process closes its stdin, or dies.
_HOLD = ["sh", "-c", "echo held; exec cat >/dev/null"]
_WINDOWS_HOLD = (
    "$k = Add-Type -PassThru -Name Power -Namespace LongRun -MemberDefinition "
    # Windows interop mangles double quotes in arguments, so add them inside.
    "('[DllImport(~kernel32.dll~)] public static extern uint "
    "SetThreadExecutionState(uint flags);'.Replace('~', [string][char]34)); "
    # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    "if ($k::SetThreadExecutionState([uint32]2147483649) -eq 0) { exit 1 }; "
    "[Console]::Out.WriteLine('held'); [void][Console]::In.ReadToEnd()"
)


def _is_wsl() -> bool:
    try:
        return "microsoft" in (PROC / "version").read_text(encoding="utf-8").lower()
    except OSError:
        return False


def _sleep_holders(name: str) -> list[tuple[str, list[str]]]:
    """What each command blocks, best first."""
    if sys.platform == "darwin":
        return [("automatic sleep", ["caffeinate", "-i", *_HOLD])]
    if _is_wsl():
        # A lock inside the VM would not keep Windows awake.
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
        return [("automatic Windows sleep", [*command, _WINDOWS_HOLD])]
    who = ["--who=longrun", f"--why={name}", "--mode=block"]
    sleep = ["systemd-inhibit", "--what=sleep:idle", *who, *_HOLD]
    # Over SSH, polkit refuses a sleep lock but lets the user's own units take one.
    unit = ["systemd-run", "--user", "--pipe", "--wait", "--quiet", "--collect"]
    return [
        ("sleep", sleep),
        ("sleep", [*unit, *sleep]),
        (
            "idle sleep only (requested and lid-close sleep are not blocked)",
            ["systemd-inhibit", "--what=idle", *who, *_HOLD],
        ),
    ]


class KeepAwake:
    """Hold off automatic sleep until release(), or until this process dies."""

    def __init__(self) -> None:
        self._holder: subprocess.Popen[bytes] | None = None

    def acquire(self, name: str, timeout: float = 10) -> str | None:
        """Return what is blocked, or None if no helper could take a lock."""
        for blocked, command in _sleep_holders(name):
            if not shutil.which(command[0]):
                continue
            try:
                self._holder = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                continue
            assert self._holder.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(self._holder.stdout, selectors.EVENT_READ)
                ready = selector.select(timeout)
            if ready and self._holder.stdout.readline().strip() == b"held":
                return blocked
            self.release()
        return None

    def release(self) -> None:
        holder, self._holder = self._holder, None
        if holder is None:
            return
        assert holder.stdin is not None and holder.stdout is not None
        holder.stdin.close()
        try:
            holder.wait(5)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait()
        finally:
            holder.stdout.close()


def parse_mib(text: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([MGT])", text.strip().upper())
    if not match:
        raise ValueError(f"not a memory size: {text!r} (for example 512M or 6G)")
    return int(float(match[1]) * {"M": 1, "G": 1024, "T": 1024**2}[match[2]])


def slice_peak_mib(root: Path) -> float | None:
    """The passing slice's process-tree peak; None if it was not recorded."""
    try:
        metrics = json.loads(
            (root / "slice" / "metrics.json").read_text(encoding="utf-8")
        )
        peak = metrics["peak_tree_rss_kib"]
    except (OSError, ValueError, KeyError):
        return None
    return peak / 1024 if peak else None


def suggested_mib(peak_mib: float, scale: float) -> int:
    if not (scale > 0 and math.isfinite(peak_mib * scale * HEADROOM)):
        raise ValueError("memory scale must be positive and finite")
    return math.ceil(peak_mib * scale * HEADROOM / 256) * 256


def lease_problem(
    peak_mib: float, lease_mib: int, *, scale: float = 1, max_factor: float = 1.5
) -> str | None:
    """Explain a lease far above, or below, the memory the slice predicts."""
    if not max_factor >= HEADROOM:
        raise ValueError(f"the lease factor must be at least {HEADROOM}")
    suggested = suggested_mib(peak_mib, scale)
    expected = peak_mib * scale
    if lease_mib < expected:
        verdict = "is below"
    elif lease_mib > max_factor * expected and lease_mib - suggested >= MIN_EXCESS_MIB:
        verdict = f"is more than {max_factor:g}x"
    else:
        return None
    return (
        f"The {lease_mib} MiB lease {verdict} the {expected:.0f} MiB expected from "
        f"the slice ({peak_mib:.0f} MiB peak x {scale:g}). Use --mem {suggested}M, "
        "or set the memory scale if the full run needs more per process than the slice"
    )


@dataclass
class Sustained:
    """Report a counter that grows faster than `threshold` for ten minutes."""

    threshold: float
    mark: tuple[float, float] | None = None
    since: tuple[float, float] | None = None
    quiet_until: float = -math.inf

    def add(self, now: float, value: float) -> tuple[float, float] | None:
        """Return (minutes, rate) when due, then at most hourly."""
        if self.mark is None:
            self.mark = now, value
            return None
        began, previous = self.mark
        if now - began < BUCKET_SECONDS:
            return None
        self.mark = now, value
        if (value - previous) / (now - began) < self.threshold:
            self.since = None
            return None
        if self.since is None:
            self.since = began, previous
        start, first = self.since
        if now - start < SUSTAINED_SECONDS or now < self.quiet_until:
            return None
        self.quiet_until = now + REPEAT_SECONDS
        return (now - start) / 60, (value - first) / (now - start)


def _output(*command: str) -> str:
    return subprocess.run(
        command, check=True, capture_output=True, text=True, encoding="utf-8", timeout=5
    ).stdout


def process_tree(root: int) -> dict[int, int]:
    """RSS in KiB of a stage's process group and all its descendants."""
    rss: dict[int, int] = {}
    children: dict[int, list[int]] = {}
    found: list[int] = []
    columns = ("-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "rss=")
    for line in _output("ps", "-A", *columns).splitlines():
        pid, parent, group, size = map(int, line.split())
        rss[pid] = size
        children.setdefault(parent, []).append(pid)
        if group == root:
            found.append(pid)
    tree: dict[int, int] = {}
    while found:
        pid = found.pop()
        if pid not in tree:
            tree[pid] = rss[pid]
            found.extend(children.get(pid, []))
    return tree


def _number(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # ValueError: "max"
        return None


def _full_stall_seconds(path: Path) -> float | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^full .*\btotal=(\d+)", text, re.MULTILINE)
    return int(match[1]) / 1e6 if match else None


def _groups(pids: dict[int, int]) -> set[Path]:
    """The cgroup-v2 directories of a stage, which can start its own leases."""
    groups = set()
    for pid in pids:
        try:
            text = (PROC / str(pid) / "cgroup").read_text(encoding="utf-8")
        except OSError:  # exited since ps ran
            continue
        match = re.search(r"^0::/(.*)$", text, re.MULTILINE)
        if match:
            group = CGROUPS / match[1]
            groups.add(group if group.is_dir() else CGROUPS)
    return groups


def _cap_usage(group: Path) -> str:
    """Describe the memory cap that this cgroup or an ancestor is closest to."""
    tightest: tuple[float, str] = (0, "no memory cap, so the host is short of memory")
    while True:
        limits = [_number(group / name) for name in ("memory.high", "memory.max")]
        limit = min((value for value in limits if value), default=None)
        current = _number(group / "memory.current")
        if limit and current is not None and current / limit > tightest[0]:
            text = f"{current / GIB:.1f} of {limit / GIB:.1f} GiB cap in use"
            try:
                events = (group / "memory.events").read_text(encoding="utf-8")
            except OSError:
                events = ""
            hits = sum(map(int, re.findall(r"^(?:high|max) (\d+)$", events, re.M)))
            tightest = current / limit, f"{text}, limit hit {hits} times"
        if group in (CGROUPS, group.parent):
            return tightest[1]
        group = group.parent


def _swapped_bytes(text: str) -> int:
    page = re.search(r"page size of (\d+) bytes", text)
    moved = re.findall(r"^Swap(?:ins|outs):\s+(\d+)", text, re.MULTILINE)
    if not page or len(moved) != 2:
        raise ValueError("unrecognized vm_stat output")
    return int(page[1]) * sum(map(int, moved))


@dataclass
class MemoryMonitor:
    """Sample one stage's memory from a thread; report sustained thrashing."""

    pid: int
    report: Callable[[str], None]
    peak_rss_kib: int | None = None
    _watches: dict[Path, Sustained] = field(default_factory=dict)
    _done: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join(5)

    def _run(self) -> None:
        start = time.monotonic()
        # Sample short sizing slices often, and long runs every ten seconds.
        while not self._done.wait(
            min(10.0, max(0.25, (time.monotonic() - start) / 50))
        ):
            try:
                self.sample(time.monotonic())
            except (OSError, ValueError, subprocess.SubprocessError):
                continue

    def sample(self, now: float) -> None:
        tree = process_tree(self.pid)
        if not tree:
            return
        rss = sum(tree.values())
        self.peak_rss_kib = max(self.peak_rss_kib or 0, rss)
        if sys.platform == "darwin":
            self._sample_swap(now, rss)
        else:
            self._sample_pressure(now, tree)

    def _sample_pressure(self, now: float, tree: dict[int, int]) -> None:
        for group in _groups(tree) or {CGROUPS}:
            stalled = _full_stall_seconds(group / "memory.pressure")
            if stalled is None:
                stalled = _full_stall_seconds(PROC / "pressure" / "memory")
            if stalled is None:
                continue
            watch = self._watches.setdefault(group, Sustained(STALLED_SHARE))
            if due := watch.add(now, stalled):
                minutes, share = due
                self.report(
                    f"stalled on memory {share:.0%} of the last {minutes:.0f} min "
                    f"({_cap_usage(group)})"
                )

    def _sample_swap(self, now: float, rss_kib: int) -> None:
        watch = self._watches.setdefault(PROC, Sustained(SWAP_BYTES_PER_SECOND))
        if due := watch.add(now, _swapped_bytes(_output("vm_stat"))):
            minutes, rate = due
            lease = os.environ.get("COMPUTE_LEASE_MEM", "")
            limit = f"; its lease is {int(lease) / 1024:.1f} GiB" if lease else ""
            self.report(
                f"this Mac swapped {rate / (1 << 20):.0f} MiB/s for the last "
                f"{minutes:.0f} min (stage uses {rss_kib / (1 << 20):.1f} GiB{limit})"
            )
