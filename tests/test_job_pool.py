"""core.job_pool: chunks of work side by side within a CPU and memory
budget, as `call impute` runs GLIMPSE2's chunks (#1118)."""

import concurrent.futures
import os
import queue
import shutil
import subprocess
import sys
import threading
import time

import pytest

from wgsextract_cli.core import execution_context, job_pool, windows_arm64
from wgsextract_cli.core.job_pool import Job, run_jobs


@pytest.fixture
def _x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in tools here aren't ARM64 programs, so skip that check."""
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)


def _blocking_stdin_command() -> list[str]:
    if os.name != "nt":
        cat = shutil.which("cat")
        if cat:
            return [cat]
    return [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]


def _ready_sleep_command() -> list[str]:
    if os.name != "nt":
        sh = shutil.which("sh")
        if sh and shutil.which("sleep"):
            return [sh, "-c", "printf r; exec sleep 60"]
    return [
        sys.executable,
        "-c",
        "import sys, time; sys.stdout.write('r'); sys.stdout.flush(); time.sleep(60)",
    ]


def _echo_ok_command() -> list[str]:
    if os.name != "nt":
        echo = shutil.which("echo")
        if echo:
            return [echo, "ok"]
    return [sys.executable, "-c", "print('ok')"]


class _Tracker:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running: list[str] = []
        self.memory = 0
        self.peak_jobs = 0
        self.peak_memory = 0
        self.events: list[str] = []

    def job(self, name: str, memory: int = 0, group: str | None = None) -> Job:
        def run() -> None:
            with self.lock:
                self.running.append(name)
                self.memory += memory
                self.peak_jobs = max(self.peak_jobs, len(self.running))
                self.peak_memory = max(self.peak_memory, self.memory)
                self.events.append(f"start {name}")
            time.sleep(0.0005)
            with self.lock:
                self.running.remove(name)
                self.memory -= memory
                self.events.append(f"end {name}")

        return Job(name, run, memory, group)


def test_1118_jobs_run_side_by_side_within_workers_and_memory():
    tracker = _Tracker()
    sizes = [5, 4, 3, 2, 1, 1, 1]
    jobs = [tracker.job(f"j{i}", size) for i, size in enumerate(sizes)]

    run_jobs(jobs, workers=3, memory=6)

    assert sorted(e for e in tracker.events if e.startswith("end")) == sorted(
        f"end j{i}" for i in range(len(sizes))
    )
    assert tracker.peak_jobs <= 3
    assert tracker.peak_memory <= 6


def test_1118_jobs_that_fit_run_at_the_same_time():
    # Each job waits for the other: run one at a time, the barrier breaks.
    both = threading.Barrier(2, timeout=10)
    jobs = [Job(name, lambda: both.wait(), 3) for name in ("a", "b")]

    run_jobs(jobs, workers=2, memory=6)


def test_1118_a_job_larger_than_the_budget_still_runs_alone():
    tracker = _Tracker()

    run_jobs([tracker.job("big", 10), tracker.job("small", 1)], workers=4, memory=5)

    assert tracker.events[:2] == ["start big", "end big"]
    assert tracker.peak_jobs == 1


def test_1118_a_group_follow_up_runs_once_its_jobs_have_finished():
    tracker = _Tracker()
    jobs = [tracker.job("a1", group="a"), tracker.job("a2", group="a")]
    jobs += [tracker.job(f"b{i}", group="b") for i in range(3)]

    run_jobs(
        jobs, workers=2, then={"a": tracker.job("join a"), "b": tracker.job("join b")}
    )

    events = tracker.events
    for group, members in (("a", ["a1", "a2"]), ("b", ["b0", "b1", "b2"])):
        joined = events.index(f"start join {group}")
        assert all(events.index(f"end {m}") < joined for m in members)


def test_1118_a_failed_job_stops_the_running_tools_and_queued_jobs():
    from wgsextract_cli.core.utils import run_command

    ran: list[str] = []
    r_fd, w_fd = os.pipe()
    ready_read = os.fdopen(r_fd, "rb")
    ready_write = os.fdopen(w_fd, "wb")

    def long_tool() -> None:
        try:
            with ready_write:
                run_command(_ready_sleep_command(), stdout=ready_write)
        finally:
            ran.append("tool ended")

    def fail() -> None:
        with ready_read:
            assert ready_read.read(1) == b"r"
        raise ValueError("chunk failed")

    jobs = [
        Job("tool", long_tool),
        Job("fails", fail),
        Job("queued", lambda: ran.append("queued")),
    ]
    start = time.monotonic()
    try:
        with pytest.raises(ValueError, match="chunk failed"):
            run_jobs(jobs, workers=2)
    finally:
        ready_read.close()
        ready_write.close()

    # The sibling's tool was stopped, not left running; the queued job never ran.
    assert ran == ["tool ended"]
    assert time.monotonic() - start < 30
    # Tools still start afterwards.
    assert run_command(_echo_ok_command(), capture_output=True).stdout.strip() == "ok"


def test_1118_cancelling_starts_no_more_jobs():
    from wgsextract_cli import api

    token = api.CancelToken()
    ran: list[str] = []
    jobs = [Job("cancels", token.cancel), Job("queued", lambda: ran.append("queued"))]

    with execution_context.bound(cancel=token), pytest.raises(api.Cancelled):
        run_jobs(jobs, workers=1)

    assert ran == []


def test_1415_cancelling_during_submission_leaves_the_next_worker_idle():
    from wgsextract_cli import api

    token = api.CancelToken()
    considering_next = threading.Event()
    cancelled = threading.Event()
    second_started = threading.Event()

    def cancel() -> None:
        assert considering_next.wait(timeout=5)
        token.cancel()
        cancelled.set()

    class NextJobMemory(int):
        def __radd__(self, used: int) -> int:
            if not considering_next.is_set():
                # Cancel while the scheduler decides whether the next job fits.
                considering_next.set()
                assert cancelled.wait(timeout=5)
            else:
                # If submitted anyway, let it start before shutdown can hide it.
                assert second_started.wait(timeout=5)
            return used + int(self)

    jobs = [
        Job("cancels", cancel, 1),
        Job("next", second_started.set, NextJobMemory(1)),
    ]

    with execution_context.bound(cancel=token), pytest.raises(api.Cancelled):
        run_jobs(jobs, workers=2, memory=2)

    assert not second_started.is_set()


def test_1415_cancelling_while_waiting_stops_only_its_running_tool(monkeypatch):
    from wgsextract_cli import api
    from wgsextract_cli.core.utils import popen

    token = api.CancelToken()
    started: queue.Queue[subprocess.Popen[bytes]] = queue.Queue()
    waiting = threading.Event()
    real_wait = concurrent.futures.wait

    def _observed_wait(
        fs, timeout=None, return_when=concurrent.futures.FIRST_COMPLETED
    ):
        waiting.set()
        return real_wait(fs, timeout=timeout, return_when=return_when)

    monkeypatch.setattr(job_pool, "wait", _observed_wait)
    command = _blocking_stdin_command()

    def run_tool() -> None:
        with popen(command, stdin=subprocess.PIPE) as process:
            started.put(process)
            try:
                process.wait(timeout=15)
            finally:
                if process.poll() is None:
                    process.kill()

    with (
        popen(command, stdin=subprocess.PIPE) as unrelated,
        execution_context.bound(cancel=token),
        execution_context.ContextThreadPoolExecutor(max_workers=1) as caller,
    ):
        result = caller.submit(run_jobs, [Job("tool", run_tool)], workers=2)
        process = started.get(timeout=5)
        try:
            assert waiting.wait(timeout=5)
            assert process.poll() is None
            token.cancel()
            with pytest.raises(api.Cancelled):
                result.result(timeout=5)
            assert process.poll() not in (None, 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        assert unrelated.poll() is None
        unrelated.communicate(timeout=5)
        assert unrelated.returncode == 0


def test_1415_cancelling_as_last_job_finishes_still_stops_its_tool():
    from wgsextract_cli import api
    from wgsextract_cli.core.utils import popen

    token = api.CancelToken()
    tools: list[subprocess.Popen[bytes]] = []

    class FinishingMemory(int):
        def __rsub__(self, used: int) -> int:
            # Cancel after the last job is done but before the pool returns.
            token.cancel()
            return used - int(self)

    def start_tool() -> None:
        tools.append(popen(_blocking_stdin_command(), stdin=subprocess.PIPE))

    try:
        with execution_context.bound(cancel=token), pytest.raises(api.Cancelled):
            run_jobs([Job("tool", start_tool, memory=FinishingMemory(1))], workers=1)

        (tool,) = tools
        assert tool.wait(timeout=5) != 0
    finally:
        for tool in tools:
            if tool.stdin is not None:
                tool.stdin.close()
            tool.wait(timeout=5)


class _FakeProcess:
    """In-memory Popen stand-in with safe high PID; never invokes real os.kill."""

    def __init__(self, pid: int, command: object) -> None:
        assert pid > 1, "mock PIDs must never be <= 1"
        self.pid = pid
        self.args = command
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9


def _install_fake_pool_seams(
    patch: pytest.MonkeyPatch,
    scheduler: object,
) -> list[_FakeProcess]:
    """Hook public job_pool / process_registry seams with zero sleeps and zero os.kill."""
    from concurrent.futures import Future
    from typing import Any

    from tests.interleaving_harness import Scheduler
    from wgsextract_cli.core import job_pool, process_registry

    assert isinstance(scheduler, Scheduler)
    terminated: list[_FakeProcess] = []
    real_submit = execution_context.ContextThreadPoolExecutor.submit
    real_shutdown = execution_context.ContextThreadPoolExecutor.shutdown
    submit_index = 0
    in_flight_workers = 0
    worker_lock = threading.Lock()

    def fake_terminate_trees(processes: list[Any]) -> None:
        for proc in processes:
            if isinstance(proc, _FakeProcess):
                proc.terminate()
                terminated.append(proc)

    def fake_wait(
        fs: Any,
        timeout: float | None = None,
        return_when: str = "FIRST_COMPLETED",
    ) -> tuple[set[Future[Any]], set[Future[Any]]]:
        futures = set(fs)
        done = {f for f in futures if f.done()}
        if done:
            return done, futures - done
        if scheduler.is_tracked():
            scheduler.yield_blocked("runner:wait")
        done = {f for f in futures if f.done()}
        return done, futures - done

    def tracked_submit(
        self: Any,
        fn: Any,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Future[Any]:
        nonlocal submit_index, in_flight_workers
        submit_index += 1
        worker_name = f"worker_{submit_index}"
        settled = False

        def wrapped() -> Any:
            with scheduler.worker(worker_name, pre_accounted=True, defer_finish=True):
                return fn(*args, **kwargs)

        with worker_lock:
            in_flight_workers += 1
        scheduler.spawn_expected()
        future = real_submit(self, wrapped)

        def on_done(_fut: Future[Any]) -> None:
            nonlocal in_flight_workers, settled
            with worker_lock:
                if settled:
                    return
                settled = True
                in_flight_workers -= 1
            scheduler.unblock()
            scheduler.complete_expected()

        future.add_done_callback(on_done)
        return future

    def tracked_shutdown(
        self: Any, wait: bool = True, *, cancel_futures: bool = False
    ) -> None:
        if cancel_futures:
            real_shutdown(self, wait=False, cancel_futures=True)
        if wait and scheduler.is_tracked():
            while True:
                with worker_lock:
                    remaining = in_flight_workers
                if remaining == 0:
                    break
                scheduler.yield_blocked("runner:shutdown")
        real_shutdown(self, wait=wait, cancel_futures=False)

    patch.setattr(process_registry, "terminate_trees", fake_terminate_trees)
    patch.setattr(process_registry, "remember_process_group", lambda _proc: None)
    patch.setattr(process_registry, "uses_windows_processes", lambda: False)
    patch.setattr(job_pool, "wait", fake_wait)
    patch.setattr(execution_context.ContextThreadPoolExecutor, "submit", tracked_submit)
    patch.setattr(
        execution_context.ContextThreadPoolExecutor, "shutdown", tracked_shutdown
    )
    return terminated


@pytest.mark.usefixtures("_x64_host")
def test_2294_process_registry_cancel_racing_spawn_and_unregister() -> None:
    """Exhaustively interleave ProcessRegistry.spawn(), cancel(scope_a), and
    an unrelated scope_b spawn: cancelled scope's tool is always terminated
    and never leaked in registry.processes, while unrelated scope_b survives."""
    from typing import Any

    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )
    from wgsextract_cli.core import process_registry

    saw_refused_spawn = False
    saw_cleanup_kill = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        registry = process_registry.ProcessRegistry()
        scope_a = object()
        scope_b = object()
        terminated: list[_FakeProcess] = []
        leaked_after_refusal = False
        next_pid = 900_000

        def fake_terminate_trees(processes: list[Any]) -> None:
            for proc in processes:
                if isinstance(proc, _FakeProcess):
                    proc.terminate()
                    terminated.append(proc)

        patch = pytest.MonkeyPatch()
        patch.setattr(process_registry, "terminate_trees", fake_terminate_trees)
        patch.setattr(process_registry, "remember_process_group", lambda _proc: None)
        patch.setattr(process_registry, "uses_windows_processes", lambda: False)

        spawned: dict[str, _FakeProcess] = {}
        cancelled_before_register = False

        def make_factory(label: str) -> Any:
            def factory(command: Any, **_kwargs: Any) -> Any:
                nonlocal next_pid
                next_pid += 1
                proc = _FakeProcess(next_pid, command)
                spawned[label] = proc
                scheduler.hold(f"{label}:before_register")
                return proc

            return factory

        cancel_ran = False

        def run_spawner_a() -> None:
            nonlocal leaked_after_refusal, cancelled_before_register
            with execution_context.bound(process_scope=scope_a):
                proc = registry.spawn(
                    "tool-a",
                    ["tool-a"],
                    new_group=False,
                    factory=make_factory("spawner_a"),
                )
                cancelled_before_register = cancel_ran
                if cancel_ran and proc in registry.processes.get("tool-a", set()):
                    leaked_after_refusal = True
                scheduler.hold("spawner_a:before_unregister")
                registry.unregister_process("tool-a", proc, wait_for_tree=False)

        def run_canceller() -> None:
            nonlocal cancel_ran
            registry.cancel(scope_a)
            cancel_ran = True

        def run_spawner_b() -> None:
            with execution_context.bound(process_scope=scope_b):
                proc = registry.spawn(
                    "tool-b",
                    ["tool-b"],
                    new_group=False,
                    factory=make_factory("spawner_b"),
                )
                registry.unregister_process("tool-b", proc, wait_for_tree=False)

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            nonlocal saw_refused_spawn, saw_cleanup_kill
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            proc_a = spawned["spawner_a"]
            proc_b = spawned["spawner_b"]
            assert proc_b not in terminated
            assert proc_b.returncode is None
            if cancelled_before_register:
                assert proc_a in terminated
                assert proc_a.returncode == -15
                assert not leaked_after_refusal, (
                    "refused process leaked into registry.processes"
                )
                saw_refused_spawn = True
            elif proc_a in terminated:
                assert proc_a.returncode == -15
                saw_cleanup_kill = True
            assert registry.processes == {}

        return ScenarioSpec(
            operations={
                "spawner_a": run_spawner_a,
                "canceller": run_canceller,
                "spawner_b": run_spawner_b,
            },
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=150)
    assert explored >= 12
    assert saw_refused_spawn
    assert saw_cleanup_kill


@pytest.mark.usefixtures("_x64_host")
def test_2294_process_registry_refused_survivor_kept_for_cleanup_and_never_resumed_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a refused launch survives its first termination attempt
    (poll() is None), ProcessRegistry keeps cleanup ownership until a later
    cleanup stops it, and Windows _spawn never resumes a refused launcher."""
    from typing import Any

    import psutil

    from wgsextract_cli.core import process_registry

    registry = process_registry.ProcessRegistry()
    scope = object()
    terminate_calls = 0

    def flaky_terminate(processes: list[Any]) -> None:
        nonlocal terminate_calls
        if not processes:
            return
        terminate_calls += 1
        for proc in processes:
            if isinstance(proc, _FakeProcess) and terminate_calls >= 2:
                proc.terminate()

    def forbid_psutil_process(pid: int | None = None) -> Any:
        raise AssertionError(f"must never resume refused mock PID {pid}")

    monkeypatch.setattr(process_registry, "terminate_trees", flaky_terminate)
    monkeypatch.setattr(process_registry, "remember_process_group", lambda _proc: None)
    monkeypatch.setattr(process_registry, "uses_windows_processes", lambda: True)
    monkeypatch.setattr(psutil, "Process", forbid_psutil_process)

    registry.cancel(scope)
    spawned: list[_FakeProcess] = []
    errors: list[BaseException] = []

    def spawn_on_worker() -> None:
        try:
            with execution_context.bound(process_scope=scope):
                proc = registry.spawn(
                    "win-tool",
                    ["win-tool"],
                    new_group=False,
                    factory=lambda command, **_kw: _FakeProcess(930_001, command),
                )
                spawned.append(proc)  # type: ignore[arg-type]
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    worker = threading.Thread(target=spawn_on_worker)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not errors
    (proc,) = spawned

    # First termination left the process alive: never resumed and still tracked.
    assert terminate_calls == 1
    assert proc.poll() is None
    assert proc in registry.processes.get("win-tool", set())

    # Subsequent cleanup terminates the survivor and clears the registry.
    registry.cleanup(scope)
    assert terminate_calls == 2
    assert proc.poll() == -15
    assert registry.processes == {}


@pytest.mark.usefixtures("_x64_host")
@pytest.mark.parametrize(
    "cleaner_kills",
    [False, True],
    ids=["both-survive", "cleaner-kills-after-refusal-reinsert"],
)
def test_2294_process_registry_overlapping_refusal_and_cleanup_keeps_survivor_until_shutdown(
    cleaner_kills: bool,
) -> None:
    """Exhaustively interleave a refused spawn and a concurrent cleanup(scope):
    when both leave the process alive, ownership is retained until shutdown();
    when refusal fails to kill and reinserts while overlapping cleanup kills,
    cleanup removes the reinserted entry so the registry is empty before
    shutdown()."""
    from typing import Any

    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )
    from wgsextract_cli.core import process_registry

    saw_cleaner_killed_after_reinsert = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        registry = process_registry.ProcessRegistry()
        scope = object()
        allow_kill = False
        terminate_hits = 0
        held_ops: set[str] = set()
        spawned: list[_FakeProcess] = []

        def stub_terminate(processes: list[Any]) -> None:
            nonlocal terminate_hits
            if not processes:
                return
            terminate_hits += 1
            op = scheduler.current_op()
            if op is not None and op not in held_ops:
                held_ops.add(op)
                scheduler.hold(f"{op}:in_terminate")
            if allow_kill or (cleaner_kills and op == "cleaner"):
                for proc in processes:
                    if isinstance(proc, _FakeProcess):
                        proc.terminate()

        patch = pytest.MonkeyPatch()
        patch.setattr(process_registry, "terminate_trees", stub_terminate)
        patch.setattr(process_registry, "remember_process_group", lambda _proc: None)
        patch.setattr(process_registry, "uses_windows_processes", lambda: False)

        registry.cancel(scope)

        def run_spawner() -> None:
            with execution_context.bound(process_scope=scope):
                proc = registry.spawn(
                    "surviving-tool",
                    ["surviving-tool"],
                    new_group=False,
                    factory=lambda command, **_kw: _FakeProcess(930_002, command),
                )
                spawned.append(proc)  # type: ignore[arg-type]

        def run_cleaner() -> None:
            registry.cleanup(scope)

        def check(outcomes: dict[str, Outcome], trace: list[str]) -> None:
            nonlocal allow_kill, saw_cleaner_killed_after_reinsert
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            (proc,) = spawned
            assert terminate_hits >= 1
            if proc.poll() is not None:
                # Confirmed dead before shutdown: registry must already be empty.
                assert proc.poll() == -15
                assert registry.processes == {}
                if (
                    "spawner:in_terminate" in trace
                    and "cleaner:in_terminate" in trace
                    and trace.index("spawner:in_terminate")
                    < trace.index("cleaner:in_terminate")
                ):
                    saw_cleaner_killed_after_reinsert = True
                return

            assert proc in registry.processes.get("surviving-tool", set())
            # Shutdown must still own the survivor, stop it, and clear it.
            allow_kill = True
            registry.shutdown()
            assert proc.poll() == -15
            assert registry.processes == {}

        return ScenarioSpec(
            operations={"spawner": run_spawner, "cleaner": run_cleaner},
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=50)
    assert explored >= 4
    if cleaner_kills:
        assert saw_cleaner_killed_after_reinsert


@pytest.mark.usefixtures("_x64_host")
def test_2294_run_jobs_cancel_racing_submission_worker_execution_and_group_followup() -> (
    None
):
    """Exhaustively interleave CancelToken.cancel() with job_pool.run_jobs()
    submission, worker tool spawning, and group follow-up scheduling: zero
    sleeps, zero leaked tools, and follow-up never runs before its group."""
    from typing import Any

    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )
    from wgsextract_cli import api
    from wgsextract_cli.core import process_registry

    saw_prevented_j2 = False
    saw_cancelled_mid_run = False
    saw_completed_group = False
    saw_tool_terminated = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        token = api.CancelToken()
        patch = pytest.MonkeyPatch()
        terminated = _install_fake_pool_seams(patch, scheduler)

        events: list[str] = []
        spawned: list[_FakeProcess] = []
        next_pid = 910_000
        j2_admit_held = False
        j1_holding_proc = False
        cancel_covered_j1 = False
        real_registry_cancel = process_registry.proc_registry.cancel

        def spy_registry_cancel(scope: object | None = None) -> None:
            nonlocal cancel_covered_j1
            if j1_holding_proc:
                cancel_covered_j1 = True
            real_registry_cancel(scope)

        patch.setattr(process_registry.proc_registry, "cancel", spy_registry_cancel)

        class _AdmitMemory(int):
            def __radd__(self, used: int) -> int:
                nonlocal j2_admit_held
                if not j2_admit_held and scheduler.current_op() == "runner":
                    j2_admit_held = True
                    scheduler.hold("runner:admitting_j2")
                return used + int(self)

        def fake_factory(command: Any, **_kwargs: Any) -> Any:
            nonlocal next_pid
            next_pid += 1
            proc = _FakeProcess(next_pid, command)
            spawned.append(proc)
            return proc

        def run_j1() -> None:
            nonlocal j1_holding_proc
            events.append("start:j1")
            proc = process_registry.proc_registry.spawn(
                "j1-tool", ["j1-tool"], new_group=False, factory=fake_factory
            )
            j1_holding_proc = True
            try:
                scheduler.hold("j1:running")
            finally:
                j1_holding_proc = False
                process_registry.proc_registry.unregister_process(
                    "j1-tool", proc, wait_for_tree=False
                )
            events.append("end:j1")

        def run_j2() -> None:
            events.append("start:j2")
            scheduler.hold("j2:running")
            events.append("end:j2")

        def run_join() -> None:
            events.append("start:join")

        def run_pool() -> None:
            with execution_context.bound(cancel=token):
                run_jobs(
                    [
                        Job("j1", run_j1, 1, group="g"),
                        Job("j2", run_j2, _AdmitMemory(1), group="g"),
                    ],
                    workers=2,
                    memory=2,
                    then={"g": Job("join", run_join)},
                )

        def run_cancel() -> None:
            token.cancel()
            scheduler.unblock()

        def check(outcomes: dict[str, Outcome], trace: list[str]) -> None:
            nonlocal saw_prevented_j2, saw_cancelled_mid_run
            nonlocal saw_completed_group, saw_tool_terminated
            assert outcomes["canceller"].status == "returned"
            runner_out = outcomes["runner"]
            if runner_out.status == "raised":
                assert isinstance(runner_out.error, api.Cancelled)
                if "start:j2" not in events:
                    saw_prevented_j2 = True
                if "start:j1" in events and "start:join" not in events:
                    saw_cancelled_mid_run = True
            else:
                assert "start:join" in events
                saw_completed_group = True

            if "start:join" in events:
                assert events.index("end:j1") < events.index("start:join")
                assert events.index("end:j2") < events.index("start:join")

            # If cancel ran before j2 admission completed, j2 must never start.
            if "runner:admitting_j2" in trace and trace.index(
                "canceller:start"
            ) < trace.index("runner:admitting_j2"):
                assert "start:j2" not in events

            assert "j1-tool" not in process_registry.proc_registry.processes
            if cancel_covered_j1:
                assert spawned and spawned[0] in terminated
                assert spawned[0].returncode == -15
                saw_tool_terminated = True
            for proc in terminated:
                assert proc.returncode == -15

        return ScenarioSpec(
            operations={"runner": run_pool, "canceller": run_cancel},
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=200)
    assert explored >= 12
    assert saw_prevented_j2
    assert saw_cancelled_mid_run
    assert saw_completed_group
    assert saw_tool_terminated


@pytest.mark.usefixtures("_x64_host")
def test_2294_run_jobs_failure_racing_sibling_spawn_and_cancel_preserves_failure() -> (
    None
):
    """Exhaustively interleave a failing job, a sibling spawning a tool, and
    concurrent cancellation: queued jobs never start, sibling tools are stopped
    or cleaned up with zero registry leaks, and completed failures are preserved
    over late cancellation."""
    from typing import Any

    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )
    from wgsextract_cli import api
    from wgsextract_cli.core import process_registry

    saw_failure_preserved = False
    saw_cancel_first = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        token = api.CancelToken()
        patch = pytest.MonkeyPatch()
        _install_fake_pool_seams(patch, scheduler)

        queued_ran = False
        queued_started_after_stop = False
        fail_completed = False
        cancel_ran = False
        fail_before_cancel = False
        next_pid = 920_000

        def fake_factory(command: Any, **_kwargs: Any) -> Any:
            nonlocal next_pid
            next_pid += 1
            proc = _FakeProcess(next_pid, command)
            scheduler.hold("sibling:before_register")
            return proc

        def run_fail() -> None:
            nonlocal fail_completed, fail_before_cancel
            scheduler.hold("fail:before_raise")
            fail_completed = True
            if not cancel_ran:
                fail_before_cancel = True
            raise ValueError("chunk boom")

        def run_sibling() -> None:
            proc = process_registry.proc_registry.spawn(
                "sib-tool", ["sib-tool"], new_group=False, factory=fake_factory
            )
            process_registry.proc_registry.unregister_process(
                "sib-tool", proc, wait_for_tree=False
            )

        def run_queued() -> None:
            nonlocal queued_ran, queued_started_after_stop
            queued_ran = True
            if fail_completed or cancel_ran:
                queued_started_after_stop = True

        def run_pool() -> None:
            with execution_context.bound(cancel=token):
                run_jobs(
                    [
                        Job("fails", run_fail, 1),
                        Job("sibling", run_sibling, 1),
                        Job("queued", run_queued, 1),
                    ],
                    workers=2,
                    memory=2,
                )

        def run_cancel() -> None:
            nonlocal cancel_ran
            token.cancel()
            cancel_ran = True
            scheduler.unblock()

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            nonlocal saw_failure_preserved, saw_cancel_first
            assert outcomes["canceller"].status == "returned"
            assert not queued_started_after_stop
            runner_out = outcomes["runner"]
            assert runner_out.status == "raised"
            if fail_before_cancel:
                assert isinstance(runner_out.error, ValueError)
                assert "chunk boom" in str(runner_out.error)
                saw_failure_preserved = True
            else:
                assert isinstance(runner_out.error, (ValueError, api.Cancelled))
                if isinstance(runner_out.error, api.Cancelled):
                    saw_cancel_first = True
            assert "sib-tool" not in process_registry.proc_registry.processes

        return ScenarioSpec(
            operations={"runner": run_pool, "canceller": run_cancel},
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=200)
    assert explored >= 12
    assert saw_failure_preserved
    assert saw_cancel_first
