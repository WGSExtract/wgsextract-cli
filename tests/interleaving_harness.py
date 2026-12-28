"""Zero-sleep deterministic thread-interleaving schedule explorer (#2294).

A scenario builds fresh state for one run and returns 2–3 named operations to
race on real production code. Each operation runs on its own OS thread, starts
parked at ``<name>:start``, and yields control at real production seams by
calling ``scheduler.hold(label)`` or ``scheduler.yield_blocked(label)``.

Because at most one tracked thread runs between checkpoints, quiescence is
exact (``Condition.wait_for(active == 0)``) with zero ``time.sleep`` calls.
``explore_schedules`` replays the scenario depth-first once per distinct
release sequence and reports the exact failing trace on any assertion error.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal


class _ScheduleAborted(BaseException):
    """Unwinds parked threads when a schedule fails or times out."""


@dataclass(frozen=True)
class Outcome:
    status: Literal["returned", "raised"]
    value: Any = None
    error: BaseException | None = None


@dataclass(frozen=True)
class ScenarioSpec:
    operations: Mapping[str, Callable[[], Any]]
    check: Callable[[dict[str, Outcome], list[str]], None] | None = None
    cleanup: Callable[[], None] | None = None


@dataclass
class _ParkedStep:
    key: str
    blocked: bool
    released: bool = False


class Scheduler:
    """Single-stepper coordinating concurrent threads at production seams."""

    def __init__(self, *, step_timeout: float = 5.0) -> None:
        self._cv = threading.Condition()
        self._step_timeout = step_timeout
        self._active = 0
        self._step = 0
        self._aborted = False
        self._parked: dict[str, _ParkedStep] = {}
        self._arrivals: dict[str, int] = {}
        self._thread_names: dict[int, str] = {}
        self._outcomes: dict[str, Outcome] = {}

    def is_tracked(self) -> bool:
        """Whether the calling thread belongs to the current scenario run."""
        return threading.get_ident() in self._thread_names

    def current_op(self) -> str | None:
        """Name of the tracked operation on the calling thread, or ``None``."""
        return self._thread_names.get(threading.get_ident())

    def hold(self, label: str, *, blocked: bool = False) -> None:
        """Park the calling tracked thread at ``label`` until released.

        With ``blocked=True`` (used for lock-retry / wait-loop seams), this
        step is deferred while other non-blocked steps are runnable, avoiding
        pointless spin-loop schedules until another thread releases a resource
        (calling ``unblock()``) or no non-blocked steps remain.
        """
        tid = threading.get_ident()
        with self._cv:
            if tid not in self._thread_names:
                return
            if self._aborted:
                raise _ScheduleAborted
            count = self._arrivals.get(label, 0) + 1
            self._arrivals[label] = count
            key = label if count == 1 else f"{label}#{count}"
            step = _ParkedStep(key=key, blocked=blocked)
            self._parked[key] = step
            self._active -= 1
            self._cv.notify_all()
            while not step.released and not self._aborted:
                self._cv.wait()
            if self._aborted:
                raise _ScheduleAborted

    def yield_blocked(self, label: str) -> None:
        """Park a polling/waiting thread with zero sleep until progress occurs."""
        self.hold(label, blocked=True)

    def unblock(self) -> None:
        """Mark currently blocked steps runnable (e.g. after a lock release)."""
        with self._cv:
            for step in self._parked.values():
                step.blocked = False

    def spawn_expected(self) -> None:
        """Account synchronously for a worker thread about to enter ``worker()``."""
        with self._cv:
            if self._aborted:
                raise _ScheduleAborted
            self._active += 1

    def complete_expected(self) -> None:
        """Release a ``spawn_expected()`` slot once its work/Future has settled."""
        with self._cv:
            self._active -= 1
            self._cv.notify_all()

    def cancel_expected(self) -> None:
        """Release a ``spawn_expected()`` slot if the task was cancelled early."""
        self.complete_expected()

    @contextmanager
    def worker(
        self,
        name: str,
        *,
        pre_accounted: bool = True,
        defer_finish: bool = False,
    ) -> Iterator[None]:
        """Track a production-spawned worker thread (e.g. thread-pool task).

        With ``defer_finish=True``, exiting the context detaches the thread
        without decrementing ``_active``; the caller must invoke
        ``complete_expected()`` once the task's ``Future`` has settled.
        """
        tid = threading.get_ident()
        with self._cv:
            if not pre_accounted:
                self._active += 1
            self._thread_names[tid] = name
        try:
            yield
        except _ScheduleAborted:
            raise
        finally:
            with self._cv:
                self._thread_names.pop(tid, None)
                if not defer_finish:
                    self._active -= 1
                    self._cv.notify_all()

    def abort(self) -> None:
        with self._cv:
            self._aborted = True
            self._cv.notify_all()

    def _run_operation(self, name: str, operation: Callable[[], Any]) -> None:
        tid = threading.get_ident()
        with self._cv:
            self._thread_names[tid] = name
        try:
            self.hold(f"{name}:start")
            result = operation()
        except _ScheduleAborted:
            return
        except BaseException as exc:  # noqa: BLE001 - recorded for scenario check
            with self._cv:
                self._outcomes[name] = Outcome(status="raised", error=exc)
        else:
            with self._cv:
                self._outcomes[name] = Outcome(status="returned", value=result)
        finally:
            with self._cv:
                self._thread_names.pop(tid, None)
                self._active -= 1
                self._cv.notify_all()

    def _wait_quiescent(self, trace: list[str]) -> None:
        with self._cv:
            settled = self._cv.wait_for(
                lambda: self._active == 0 or self._aborted,
                timeout=self._step_timeout,
            )
            if not settled:
                parked = sorted(self._parked)
                raise TimeoutError(
                    f"Schedule {trace} stalled with active={self._active} "
                    f"and parked={parked}"
                )

    def _choices(self) -> tuple[list[str], bool]:
        with self._cv:
            runnable = sorted(
                key for key, step in self._parked.items() if not step.blocked
            )
            if runnable:
                return runnable, False
            return sorted(self._parked), True

    def _release(self, choice: str) -> None:
        with self._cv:
            step = self._parked.pop(choice)
            self._step += 1
            self._active += 1
            step.released = True
            self._cv.notify_all()


def _run_once(
    scenario: Callable[[Scheduler], ScenarioSpec],
    forced: list[str],
    *,
    step_timeout: float,
    max_blocked_steps: int,
) -> tuple[list[str], list[tuple[int, list[str]]]]:
    scheduler = Scheduler(step_timeout=step_timeout)
    spec = scenario(scheduler)
    threads: list[threading.Thread] = []
    trace: list[str] = []
    branches: list[tuple[int, list[str]]] = []
    try:
        with scheduler._cv:
            scheduler._active = len(spec.operations)
        for name, op in spec.operations.items():
            thread = threading.Thread(
                target=scheduler._run_operation,
                args=(name, op),
                name=f"interleave-{name}",
                daemon=True,
            )
            threads.append(thread)
            thread.start()

        blocked_streak = 0
        while True:
            scheduler._wait_quiescent(trace)
            choices, all_blocked = scheduler._choices()
            if not choices:
                if len(trace) < len(forced):
                    raise AssertionError(
                        f"Scenario is not deterministic: replaying {forced} "
                        f"ended after {trace} before consuming the forced prefix"
                    )
                break
            if all_blocked:
                blocked_streak += 1
                if blocked_streak > max_blocked_steps:
                    raise TimeoutError(
                        f"Schedule {trace} made no progress across "
                        f"{max_blocked_steps} blocked steps (parked={choices})"
                    )
            else:
                blocked_streak = 0

            if len(trace) < len(forced):
                choice = forced[len(trace)]
                if choice not in choices:
                    raise AssertionError(
                        f"Scenario is not deterministic: replaying {forced} "
                        f"found no {choice!r} at step {len(trace)} "
                        f"(choices={choices})"
                    )
            else:
                choice = choices[0]
                if len(choices) > 1:
                    branches.append((len(trace), choices[1:]))
            trace.append(choice)
            scheduler._release(choice)

        for thread in threads:
            thread.join(timeout=step_timeout)
            if thread.is_alive():
                raise TimeoutError(
                    f"Schedule {trace}: thread {thread.name} did not exit"
                )

        outcomes = dict(scheduler._outcomes)
        missing = [name for name in spec.operations if name not in outcomes]
        if missing:
            raise AssertionError(
                f"Schedule {trace} failed: operations never settled: {missing}"
            )

        if spec.check is not None:
            try:
                spec.check(outcomes, trace)
            except BaseException as exc:
                raise AssertionError(f"Schedule {trace} failed: {exc}") from exc
        else:
            raised = [
                (name, out.error)
                for name, out in outcomes.items()
                if out.status == "raised"
            ]
            if raised:
                summary = "; ".join(
                    f"{name} raised {type(err).__name__}: {err}" for name, err in raised
                )
                raise AssertionError(f"Schedule {trace} failed: {summary}") from raised[
                    0
                ][1]
        return trace, branches
    finally:
        scheduler.abort()
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=step_timeout)
        if spec.cleanup is not None:
            spec.cleanup()


def explore_schedules(
    scenario: Callable[[Scheduler], ScenarioSpec],
    *,
    max_schedules: int = 500,
    step_timeout: float = 5.0,
    max_blocked_steps: int = 8,
) -> int:
    """Exhaustively replay ``scenario`` across all distinct seam orderings.

    Returns the number of distinct schedules explored; raises on the first
    failing schedule with its exact release sequence, or when ``max_schedules``
    would be exceeded.
    """
    pending: list[list[str]] = [[]]
    explored = 0
    while pending:
        forced = pending.pop()
        explored += 1
        if explored > max_schedules:
            raise AssertionError(
                f"Exceeded max_schedules={max_schedules}; "
                "hold fewer seams or race fewer operations."
            )
        trace, branches = _run_once(
            scenario,
            forced,
            step_timeout=step_timeout,
            max_blocked_steps=max_blocked_steps,
        )
        for step_index, alternatives in branches:
            prefix = trace[:step_index]
            for alt in alternatives:
                pending.append([*prefix, alt])
    return explored
