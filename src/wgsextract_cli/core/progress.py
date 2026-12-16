"""Stderr-only progress; never intercept a tool's data stream."""

import contextlib
import logging
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple

from wgsextract_cli.core.execution_context import context_thread, current

_READS = re.compile(r"(?:Processed|mapped)\s+(\d+)\s+(?:reads|sequences)", re.I)
# Aligners report reads per batch; a batch of ultra-long ONT reads from a
# centromeric satellite can take hours, so a quiet aligner is not news before this.
STALL_AFTER = 15 * 60
# Below this many busy cores a quiet aligner is waiting, not aligning.
IDLE_CORES = 0.05


def process_cpu_seconds(*pids: int) -> float | None:
    """CPU time used so far by processes and their children (a wrapper's
    tool); None once none of them is running."""
    import psutil

    total, alive = 0.0, False
    for pid in pids:
        try:
            process = psutil.Process(pid)
            family = [process, *process.children(recursive=True)]
        except psutil.Error:
            continue
        alive = True
        for each in family:
            with contextlib.suppress(psutil.Error):
                times = each.cpu_times()
                total += float(times.user + times.system)
    return total if alive else None


class Worker(NamedTuple):
    """The process doing a pipeline's counted work (the aligner): its name,
    whether it is still running, and the CPU seconds of its pipeline."""

    name: str
    running: Callable[[], bool]
    cpu_seconds: Callable[[], float | None]


class Heartbeat:
    def __init__(
        self,
        label: str,
        total: int | None = None,
        unit: str = "reads",
        *,
        interval: float = 60,
        scan: Callable[[], None] | None = None,
        emit: bool = True,
        worker: Worker | None = None,
        step: str | None = None,
        stall_after: float = STALL_AFTER,
    ) -> None:
        """``worker`` names the process doing the counted work and reads the
        CPU seconds of the pipeline around it, so a long wait for the next
        count says whether the pipeline is still working or stalled. A stage
        before the aligner may hold back its output for a long time (samtools
        collate reads its whole input first) while the aligner waits. Once
        the worker has exited, the stages after it (sorting, merging) are
        neither a slow batch nor a stall."""
        self.label, self.total, self.unit = label, total, unit
        self.interval, self.scan = interval, scan
        self.emit = emit
        self.worker, self.stall_after = worker, stall_after
        self.step = step
        self.completed = 0
        self.started = self._progressed = time.monotonic()
        self._cpu: tuple[float, float] | None = None
        self._busy = self.started
        self._warned: str | None = None
        self._estimate: tuple[float, float] | None = None
        # (time, share written) at the first sample after the input was read.
        self._write_start: tuple[float, float] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = context_thread(target=self._run, daemon=True)

    def __enter__(self) -> "Heartbeat":
        self.report()
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        # A signal can stop the run while __enter__ is still reporting.
        if self._thread.ident is not None:
            self._thread.join()
        self._scan()
        self.report()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self._scan()
            self.report()

    def _scan(self) -> None:
        if self.scan:
            try:
                self.scan()
            except (OSError, ValueError) as error:
                logging.warning("Progress scan unavailable: %s", error)
                self.scan = None

    def advance(self, count: int = 1) -> None:
        with self._lock:
            self.completed += count
            if count:
                self._progressed = self._busy = time.monotonic()
                self._warned = None

    def read_line(self, line: str) -> None:
        if match := _READS.search(line):
            self.advance(int(match.group(1)))

    def estimate(self, read: float, written: float = 0.0) -> None:
        """Record the shares of the input read and of the output written, for
        a pass that reports its count only when it finishes. A reported count
        takes precedence."""
        with self._lock:
            if read >= 1 and self._write_start is None:
                self._write_start = (time.monotonic(), min(1.0, max(0.0, written)))
            self._estimate = (min(1.0, max(0.0, read)), min(1.0, max(0.0, written)))

    def _report_estimate(self, read: float, written: float) -> None:
        total = self.total
        if written:
            count = (
                f"~{round(written * total):,}/{total:,} {self.unit} written"
                if total
                else f"{written:.0%} written"
            )
        else:
            count = f"{read:.0%} of the input read"
        _report(count, (read + written) / 2, self.step)
        if not self.emit:
            return
        now = time.monotonic()
        detail = f" ({written:.1%})" if written and total else ""
        if read >= 1 and not written:
            detail = ", collating pairs to write"
        elif not written and 0 < read < 1:
            left = (now - self.started) * (1 - read) / read
            detail += f", about {left:.0f}s left to read; output is written after that"
        elif written < 1 and self._write_start:
            # The rate comes from the change since writing was first seen, so
            # output already written by then isn't credited to too little time.
            since, base = self._write_start
            if written > base and now > since:
                left = (now - since) * (1 - written) / (written - base)
                detail += f", about {left:.0f}s left to write"
        logging.info(
            "%s heartbeat: %s%s, elapsed %.0fs",
            self.label,
            count,
            detail,
            max(0.0, now - self.started),
        )

    def report(self) -> None:
        with self._lock:
            done = self.completed
            estimate = None if done else self._estimate
        if estimate:
            self._report_estimate(*estimate)
            return
        if done or self.total:
            _report(
                f"{done:,}/{self.total:,} {self.unit}"
                if self.total
                else f"{done:,} {self.unit}",
                min(1.0, done / self.total) if self.total else None,
                self.step,
            )
        if not self.emit:
            return
        elapsed = max(0.0, time.monotonic() - self.started)
        progress = (
            f"{done:,} {self.unit}"
            if done or self.total
            else "running; processed-read count not yet available"
        )
        if self.total:
            progress = f"{done:,}/{self.total:,} {self.unit} ({min(100, done / self.total * 100):.1f}%)"
        eta = ""
        if self.total and 0 < done < self.total:
            eta = f", estimated {elapsed * (self.total - done) / done:.0f}s remaining"
        if self.total and done >= self.total and self.unit == "reads":
            eta = ", aligner input processed; downstream stages may still be running"
        logging.info(
            "%s heartbeat: %s, elapsed %.0fs%s%s",
            self.label,
            progress,
            elapsed,
            eta,
            self._activity(),
        )

    def _activity(self) -> str:
        """Once no count has arrived for ``stall_after`` seconds: whether the
        pipeline is still using CPU (working, for example on a slow batch) or
        has been idle as long (stalled). Warns once per quiet spell and state;
        a busy pipeline only once the worker has reported a batch."""
        if self.worker is None or not self.worker.running():
            return ""
        if self.total and self.completed >= self.total:
            return ""
        name = self.worker.name
        now, used = time.monotonic(), self.worker.cpu_seconds()
        if used is None:
            return ""
        previous, self._cpu = self._cpu, (now, used)
        cores = (
            max(0.0, used - previous[1]) / max(now - previous[0], 1e-9)
            if previous
            else 0.0
        )
        with self._lock:
            if previous is None or cores >= IDLE_CORES:
                self._busy = now
            quiet, idle = now - self._progressed, now - self._busy
            if quiet < self.stall_after:
                return ""
            state = "stalled" if idle >= self.stall_after else "busy"
            notify = self._warned != state and (state == "stalled" or self.completed)
            if notify:
                self._warned = state
        if notify:
            if state == "busy":
                logging.warning(
                    "%s has reported no progress for %.0f min but its pipeline "
                    "is using %.1f CPU cores, so it is still working: a batch of "
                    "long reads from centromeres or satellite repeats can take "
                    "hours.",
                    name,
                    quiet / 60,
                    cores,
                )
            else:
                _warn_stalled(
                    f"{name} has reported no progress, and no stage of its "
                    f"pipeline has used CPU, for {idle / 60:.0f} min: it is "
                    "waiting on its input or output. Check the input's disk or "
                    "network and the stages after it.",
                    tool=name,
                    minutes=round(idle / 60),
                )
        return (
            f"; {name} {state}: no progress for {quiet / 60:.0f} min, "
            f"{cores:.1f} CPU cores in use"
        )


class ContigProgress:
    """Reports each finished contig of a run split into per-contig workers as
    a ``contig`` progress event. The fraction is the share of the contigs'
    bases done, or of the contigs when their lengths are unknown."""

    def __init__(
        self, contigs: Iterable[str], lengths: Mapping[str, int] | None = None
    ) -> None:
        names = list(contigs)
        self._sizes = {name: (lengths[name] if lengths else 1) for name in names}
        self._total = sum(self._sizes.values())
        self._finished = self._done = 0
        self._lock = threading.Lock()

    def done(self, contig: str) -> None:
        from wgsextract_cli.core.operation_signals import report

        # Under the lock, so events arrive in order and fractions only grow.
        with self._lock:
            self._finished += 1
            self._done += self._sizes[contig]
            report(
                "contig",
                f"{contig} ({self._finished}/{len(self._sizes)} contigs)",
                self._done / self._total if self._total else None,
                step="contigs",
            )


def _warn_stalled(message: str, *, tool: str, minutes: int) -> None:
    """Record and log an ``aligner_stalled`` warning without statically pulling core.result_context."""
    rc_mod = sys.modules.get(f"{__package__}.result_context")
    warn_fn = getattr(rc_mod, "warn", None) if rc_mod is not None else None
    if callable(warn_fn):
        warn_fn("aligner_stalled", message, tool=tool, minutes=minutes)
        return
    active = current().result
    if active is None or active.warn(
        "aligner_stalled", message, tool=tool, minutes=minutes
    ):
        logging.warning(message)


def _report(count: str, fraction: float | None, step: str | None) -> None:
    # The CLI renders heartbeat events on its progress line (cli/dispatch).
    from wgsextract_cli.core.operation_signals import report

    report("heartbeat", count, fraction, step=step)
