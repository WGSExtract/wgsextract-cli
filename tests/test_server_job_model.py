"""Stateful loopback server lifecycle, starting from an empty durable store.

Admission: a pending or refused POST is not published; acknowledgement implies
an on-disk record. Eligible writers dispatch in admission order, not global
FIFO, and only receive work after the running record is saved. #2232's desktop restart gate
(serialized with submissions, idle recheck under the gate, confirmed old
process exit) is covered by gui/app/tests, not modeled here.

Lifecycle: queued cancellation never delivers work; an output folder is not
handed off until the old worker is reaped. Restart interrupts active jobs
without replaying them. A process kill on
opposite sides of terminal record replacement distinguishes an in-memory
completion from a durable terminal job, even before SQLite is updated.

History (#2213): list and detail agree at request boundaries. Active entries
cannot be removed (even via a mixed bulk request); terminal entries disappear
from list, detail, and disk together, without touching user outputs. IDs cannot
be reused before record and sidecar cleanup. Under zero budget output receipts
and interrupted attempts survive, but unpinned terminal history can be dropped.

This models selected HTTP overlaps at controlled barriers, not unrestricted
concurrency. Keep the targeted startup/retention/history-delete tests for directory
ownership during blocked admission, terminal-save timeout, and coverage-index fallback after removing a newer receipt.
Crash cuts cover terminal record replacement and the single-record retirement
rename; this is not a proof of multi-file or power-loss atomicity.
"""

import gzip
import json
import multiprocessing
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar
from uuid import UUID

import psutil
import pytest
from hypothesis import Phase, event, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from tests import job_server_model_runner
from tests.home_isolation import isolated_home_env, state_directory_setting
from tests.server_helpers import Client
from wgsextract_cli.server.job_record import write_private_json

ACTIVE = {"queued", "running"}
SLOT = st.integers(0, 2)
FOLDER = st.integers(0, 1)
PROFILES = {
    "ci": settings(
        # Use the bounded boundary schedules below, not a random walk.
        # Windows starts a fresh interpreter on every restart.
        max_examples=2 if sys.platform == "win32" else 3,
        stateful_step_count=1,
        deadline=None,
        derandomize=True,
        database=None,
    ),
    "long": settings(
        max_examples=10_000, stateful_step_count=12, deadline=None, database=None
    ),
}


def job_id(slot: int) -> str:
    return str(UUID(int=slot, version=4))


def eventually(probe: Callable[[], bool], note: Callable[[], str]) -> None:
    deadline = time.monotonic() + 10
    while not probe():
        if time.monotonic() >= deadline:
            pytest.fail(note())
        time.sleep(0.005)


def worker_exited(worker: psutil.Process) -> bool:
    try:
        return not worker.is_running() or worker.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@dataclass
class Attempt:
    seed: int
    folder: int
    status: str
    output: Path | None = None
    terminal_view: dict[str, Any] | None = None
    rerun_of: str | None = None


class JobServerModel(RuleBasedStateMachine):
    parent: ClassVar[Path]
    context: ClassVar[multiprocessing.context.BaseContext]
    smoke: ClassVar[bool]

    def __init__(self) -> None:
        super().__init__()
        self.directory = TemporaryDirectory(dir=self.parent)
        self.root = Path(self.directory.name)
        self.jobs = self.root / "state" / "jobs"
        self.env = isolated_home_env(self.root / "home")
        (self.root / "config.toml").write_text(
            state_directory_setting(self.root), encoding="utf-8"
        )
        self.folders = [self.root / "work" / str(i) for i in range(2)]
        for folder in self.folders:
            folder.mkdir(parents=True)
        # Insertion order is publication order, not POST start/seed order.
        self.attempts: dict[int, Attempt] = {}
        self.terminal_launch_generation: dict[int, int | None] = {}
        self.retired: dict[int, set[str]] = {}
        self.outputs: set[Path] = set()
        self.seed = 0
        self.generation = 0
        self.process: BaseProcess | None = None
        self.control: Connection | None = None
        try:
            self.start()
        except BaseException:
            self.teardown()
            raise

    def start(self, *, prune: bool = False) -> None:
        self.generation += 1
        if self.process is None:
            if sys.platform != "win32":
                job_server_model_runner.ensure_untraced_forkserver()
            self.control, child = self.context.Pipe()
            with child:
                process = self.context.Process(
                    target=job_server_model_runner.serve,
                    args=(
                        self.root,
                        job_server_model_runner.child_coverage_env(self.env),
                        child,
                    ),
                )
                process.start()
                self.process = process
        assert self.control is not None
        self.control.send((self.generation, prune))
        assert self.control.poll(10), "job server did not become ready"
        self.client = Client(self.control.recv())

    def stop(self, *, crash: bool = False) -> None:
        if (process := self.process) is None:
            return
        assert self.control is not None
        try:
            if crash:
                workers = self.received_workers()
                process.kill()
            elif process.is_alive():
                self.control.send(None)
            process.join(10)
            assert process.exitcode is not None, "job server did not exit"
            if crash:
                for worker in workers:
                    eventually(
                        lambda worker=worker: worker_exited(worker),
                        lambda worker=worker: (
                            f"worker {worker.pid} survived the server kill"
                        ),
                    )
            else:
                assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()
            self.control.close()
            self.process = self.control = None

    def teardown(self) -> None:
        try:
            self.stop()
        finally:
            self.directory.cleanup()

    def request(
        self, method: str, path: str, body: object = None, **kwargs: Any
    ) -> tuple[int, Any]:
        return self.client.request(method, path, body, **kwargs)

    def received_workers(self) -> list[psutil.Process]:
        workers = []
        for attempt in self.attempts.values():
            identity = f"{attempt.seed}-{self.generation}"
            if (
                attempt.status != "running"
                or (self.root / f"reaped-{identity}").exists()
            ):
                continue
            for marker in self.root.glob(f"launch-{identity}-*"):
                try:
                    workers.append(psutil.Process(int(marker.name.split("-")[3])))
                except psutil.NoSuchProcess:
                    pass
        return workers

    @contextmanager
    def gate(self, name: str) -> Iterator[Path]:
        gate = self.root / name
        gate.touch()
        try:
            yield gate
        finally:
            gate.unlink(missing_ok=True)
            gate.with_suffix(".ready").unlink(missing_ok=True)

    def post(self, jid: str, seed: int, path: Path) -> tuple[int, Any]:
        return self.request(
            "POST",
            "/ops/qc/fake-data",
            {"outdir": str(path), "seed": seed},
            headers={"X-WGSE-Job-ID": jid},
        )

    @initialize(
        boundary=st.sampled_from(["dispatch", "admission", "sidecars"]), data=st.data()
    )
    def begin_with_admitted_job(self, boundary: str, data: st.DataObject) -> None:
        self.submit(slot=0, folder=0, allowed=True)
        self.wait_for_receipt(0)
        if self.smoke:
            if boundary == "dispatch":
                self.dispatch(mode="stopping")
            elif boundary == "admission":
                self.split_admission(committed=True, crash=True, folder=0)
            else:
                self.retire_rerun(crash=True, lock_log=True)
        elif boundary == "dispatch":
            # Exercise the two three-slot schedules before random operations
            # can consume their free IDs, then continue the same state machine.
            mode = data.draw(
                st.sampled_from([None, "bypass", "before_delivery"]),
                label="initial dispatch",
            )
            if mode is not None:
                self.dispatch(mode)

    @rule(slot=SLOT, folder=FOLDER, allowed=st.booleans())
    def submit(self, slot: int, folder: int, allowed: bool) -> None:
        jid = job_id(slot)
        self.seed += 1
        path = self.folders[folder] if allowed else self.root
        code, body = self.post(jid, self.seed, path)
        if slot in self.attempts or slot in self.retired:
            assert (code, body["error"]["code"]) == (409, "job_id_in_use")
            if slot in self.retired:
                event("blocked ID reuse with " + "+".join(sorted(self.retired[slot])))
        elif not allowed:
            assert (code, body["error"]["code"]) == (403, "path_not_allowed")
        else:
            self.accept_submission(slot, self.seed, folder, code, body)

    def accept_submission(
        self, slot: int, seed: int, folder: int, code: int, body: dict[str, Any]
    ) -> None:
        queued = any(
            a.folder == folder and a.status == "running" for a in self.attempts.values()
        )
        expected = "queued" if queued else "running"
        assert (code, body["status"], body["id"]) == (202, expected, job_id(slot))
        self.attempts[slot] = Attempt(seed, folder, expected)
        assert self.record_path(slot).is_file()
        event(f"admitted {expected} job")

    def record_path(self, slot: int) -> Path:
        return self.jobs / f"{job_id(slot)}.json"

    def record(self, slot: int) -> dict[str, Any]:
        return json.loads(self.record_path(slot).read_text(encoding="utf-8"))

    def free_slots(self) -> list[int]:
        return [i for i in range(3) if i not in self.attempts and i not in self.retired]

    def wait_at_gate(self, gate: Path) -> None:
        eventually(
            gate.with_suffix(".ready").is_file, lambda: f"never reached {gate.name}"
        )

    @precondition(lambda self: bool(self.free_slots()))
    @rule(committed=st.booleans(), crash=st.booleans(), folder=FOLDER)
    def split_admission(self, committed: bool, crash: bool, folder: int) -> None:
        self.wait_for_durable_history()
        slot, *peers = self.free_slots()
        jid = job_id(slot)
        self.seed += 1
        seed = self.seed
        cut = "after" if committed else "before"
        with ThreadPoolExecutor(max_workers=1) as requests:
            with self.gate(f"{cut}-record-{jid}") as gate:
                pending = requests.submit(self.post, jid, seed, self.folders[folder])
                self.wait_at_gate(gate)
                assert not pending.done()
                assert all(
                    job["id"] != jid for job in self.request("GET", "/jobs")[1]["jobs"]
                )
                assert not self.launches(seed)
                assert self.record_path(slot).is_file() == committed
                if committed:
                    record = self.record(slot)
                    assert (
                        record["id"],
                        record["params"]["seed"],
                        record["status"],
                    ) == (jid, seed, "queued")
                self.seed += 1
                code, body = self.post(jid, self.seed, self.folders[folder])
                assert (code, body["error"]["code"]) == (409, "job_id_in_use")
                code, body = self.request("GET", f"/jobs/{jid}")
                assert (code, body["error"]["code"]) == (409, "job_submitting")
                code, body = self.request("DELETE", f"/job-history/{jid}")
                assert (code, body["error"]["code"]) == (409, "job_active")
                if crash:
                    self.stop(crash=True)
                elif peers:
                    # A later request can be published first while this POST is held.
                    self.submit(peers[0], folder, allowed=True)
            if crash:
                with pytest.raises(ConnectionError):
                    pending.result(timeout=5)
            else:
                code, body = pending.result(timeout=5)
                self.accept_submission(slot, seed, folder, code, body)
        if crash:
            if committed:
                self.attempts[slot] = Attempt(seed, folder, "queued")
            self.recover()
            assert not self.launches(seed)
            self.agrees_with_server()
            self.submit(slot, folder, allowed=True)
        event(f"admission {cut} replace: {'lost reply' if crash else 'published'}")

    def launches(self, seed: int) -> list[Path]:
        return list(self.root.glob(f"launch-{seed}-*"))

    def wait_for_receipt(self, slot: int) -> dict[str, Any]:
        attempt = self.attempts[slot]
        eventually(
            lambda: bool(self.launches(attempt.seed)),
            lambda: f"job {slot} did not receive its request",
        )
        launches = self.launches(attempt.seed)
        assert len(launches) == 1 and launches[0].name.startswith(
            f"launch-{attempt.seed}-{self.generation}-"
        )
        delivery = json.loads(
            (self.root / f"delivery-{attempt.seed}-{self.generation}").read_text(
                encoding="utf-8"
            )
        )
        assert delivery["record"] == [job_id(slot), attempt.seed, "running"]
        return delivery

    def finish(self, slot: int, status: str) -> None:
        code, body = self.request("GET", f"/jobs/{job_id(slot)}?wait=5&full=1")
        assert (code, body["status"]) == (200, status)
        attempt = self.attempts[slot]
        if attempt.status == "queued":
            assert body.get("started") is None
            assert not self.launches(attempt.seed)
        else:
            for other in self.attempts.values():
                if other.folder == attempt.folder and other.status == "queued":
                    other.status = "running"
                    break
        self.terminal_launch_generation[attempt.seed] = (
            self.generation
            if any(self.root.glob(f"launch-{attempt.seed}-{self.generation}-*"))
            and body.get("started") is not None
            else None
        )
        attempt.status = status
        attempt.terminal_view = body

    @rule(slot=SLOT)
    def cancel(self, slot: int) -> None:
        code, body = self.request("DELETE", f"/jobs/{job_id(slot)}")
        if slot not in self.attempts:
            assert (code, body["error"]["code"]) == (404, "unknown_job")
        elif self.attempts[slot].status not in ACTIVE:
            assert (code, body["error"]["code"]) == (409, "finished")
        else:
            if self.attempts[slot].status == "queued":
                assert (code, body["status"], body["exit_code"]) == (
                    200,
                    "cancelled",
                    130,
                )
                event("cancelled queued waiter")
            else:
                assert code == 202 and body.get("cancel_requested"), body
            self.finish(slot, "cancelled")

    @precondition(
        lambda self: (
            len(self.free_slots()) == 2
            and any(a.status == "running" for a in self.attempts.values())
        )
    )
    @rule(
        mode=st.sampled_from(["fifo", "skip", "bypass", "stopping", "before_delivery"])
    )
    def dispatch(self, mode: str) -> None:
        (first,) = self.attempts
        head, tail = self.free_slots()
        active = self.attempts[first]
        folder = active.folder
        self.submit(head, folder, allowed=True)
        self.submit(tail, 1 - folder if mode == "bypass" else folder, allowed=True)
        self.agrees_with_server()
        if mode == "bypass":
            self.wait_for_receipt(tail)
        if mode == "skip":
            self.cancel(head)
            self.agrees_with_server()
        if mode == "stopping":
            with self.gate(f"stop-{active.seed}-{self.generation}") as stop:
                self.request_running_cancel(first)
                self.wait_at_gate(stop)
                assert not (
                    self.root / f"reaped-{active.seed}-{self.generation}"
                ).exists()
                self.agrees_with_server()
            self.finish(first, "cancelled")
        elif mode == "before_delivery":
            with self.gate(f"before-record-{job_id(head)}") as launch:
                self.release(first, "ok")
                self.wait_at_gate(launch)
                assert self.record(head)["status"] == "queued"
                assert (
                    self.request("GET", f"/jobs/{job_id(head)}")[1]["status"]
                    == "running"
                )
                assert not self.launches(self.attempts[head].seed)
                self.request_running_cancel(head)
                self.assert_queued(tail, position=1, blocker=head)
            self.finish(head, "cancelled")
            assert self.attempts[head].terminal_view is not None
            assert self.attempts[head].terminal_view.get("started") is None
            assert not self.launches(self.attempts[head].seed)
        else:
            self.release(first, "ok")
        successor = tail if mode in {"skip", "before_delivery"} else head
        delivery = self.wait_for_receipt(successor)
        assert f"reaped-{active.seed}-{self.generation}" in delivery["reaped"]
        if mode == "before_delivery":
            assert (
                f"reaped-{self.attempts[head].seed}-{self.generation}"
                in delivery["reaped"]
            )
        event(f"dispatch: {mode}")

    def request_running_cancel(self, slot: int) -> None:
        code, body = self.request("DELETE", f"/jobs/{job_id(slot)}")
        assert (code, body["status"]) == (202, "running") and body.get(
            "cancel_requested"
        )

    def assert_queued(self, slot: int, *, position: int, blocker: int) -> None:
        code, body = self.request("GET", f"/jobs/{job_id(slot)}")
        assert (code, body["status"], body["queue"]) == (
            200,
            "queued",
            {
                "position": position,
                "reason": "output_folder",
                "blocking_job": job_id(blocker),
            },
        )
        assert not self.launches(self.attempts[slot].seed)

    @precondition(
        lambda self: any(a.status == "running" for a in self.attempts.values())
    )
    @rule(data=st.data(), outcome=st.sampled_from(["ok", "output", "failed"]))
    def complete(self, data: st.DataObject, outcome: str) -> None:
        slot = data.draw(
            st.sampled_from(
                [i for i, a in self.attempts.items() if a.status == "running"]
            ),
            label="running slot",
        )
        self.release(slot, outcome)

    def release(self, slot: int, outcome: str) -> None:
        attempt = self.attempts[slot]
        event(f"released worker: {outcome}")
        (self.root / f"finish-{attempt.seed}").write_text(outcome, encoding="utf-8")
        self.finish(slot, "failed" if outcome == "failed" else "succeeded")
        if outcome == "output":
            attempt.output = self.folders[attempt.folder] / f"output-{attempt.seed}.txt"
            self.outputs.add(attempt.output)

    @rule(
        slots=st.lists(SLOT, min_size=1, max_size=3),
        mode=st.sampled_from(["single", "bulk", "all_finished"]),
    )
    def remove(self, slots: list[int], mode: str) -> None:
        if mode == "all_finished":
            finished = {
                slot for slot, a in self.attempts.items() if a.status not in ACTIVE
            }
            code, body = self.request(
                "POST", "/job-history/remove", {"all_finished": True}
            )
            assert (code, set(body["removed"])) == (
                200,
                {job_id(slot) for slot in finished},
            )
            for slot in finished:
                del self.attempts[slot]
            return
        bulk = mode == "bulk"
        slots = list(dict.fromkeys(slots if bulk else slots[:1]))
        ids = [job_id(slot) for slot in slots]
        code, body = (
            self.request("POST", "/job-history/remove", {"ids": ids})
            if bulk
            else self.request("DELETE", f"/job-history/{ids[0]}")
        )
        selected = [slot for slot in slots if slot in self.attempts]
        if any(self.attempts[slot].status in ACTIVE for slot in selected):
            assert (code, body["error"]["code"]) == (409, "job_active")
        elif not selected and not bulk:
            assert (code, body["error"]["code"]) == (404, "unknown_job")
        else:
            assert (code, body) == (
                200,
                {"removed": [job_id(slot) for slot in selected]},
            )
            for slot in selected:
                del self.attempts[slot]

    @precondition(
        lambda self: any(a.status not in ACTIVE for a in self.attempts.values())
    )
    @rule(data=st.data())
    def remove_with_locked_log(self, data: st.DataObject) -> None:
        slot = data.draw(
            st.sampled_from(
                [i for i, a in self.attempts.items() if a.status not in ACTIVE]
            ),
            label="finished slot",
        )
        locks = {"log"} if self.sidecar(slot, "log").is_file() else set()
        self.retire(slot, locks, crash=False)

    @precondition(lambda self: bool(self.retired))
    @rule(data=st.data())
    def reuse_after_unlock(self, data: st.DataObject) -> None:
        slot = data.draw(st.sampled_from(sorted(self.retired)), label="retired slot")
        self.unlock_sidecar(slot, min(self.retired[slot]))

    def sidecar(self, slot: int, suffix: str) -> Path:
        return self.record_path(slot).with_suffix(f".{suffix}")

    def sidecar_lock(self, slot: int, suffix: str) -> Path:
        return self.root / f"locked-{self.sidecar(slot, suffix).name}"

    def unlock_sidecar(self, slot: int, suffix: str) -> None:
        self.sidecar_lock(slot, suffix).unlink()
        remaining = self.retired[slot]
        remaining.remove(suffix)
        if not remaining:
            del self.retired[slot]
        # The POST itself retries pending retirement cleanup.
        self.submit(slot, folder=0, allowed=True)
        assert self.sidecar(slot, "json.retired").is_file() == bool(remaining)
        if remaining:
            assert not self.sidecar(slot, suffix).exists()
            event(f"{'+'.join(sorted(remaining))} remains after {suffix} unlock")
        else:
            assert not self.sidecar(slot, "rerun").exists()
            event("reused ID after final sidecar cleanup")

    @precondition(
        lambda self: (
            len(self.free_slots()) == 2
            and any(a.status == "running" for a in self.attempts.values())
        )
    )
    @rule(crash=st.booleans(), lock_log=st.booleans())
    def retire_rerun(self, crash: bool, lock_log: bool) -> None:
        (origin,) = self.attempts
        slot = self.free_slots()[0]
        self.release(origin, "ok")
        self.submit(slot, folder=0, allowed=True)
        self.release(slot, "output")
        self.wait_for_durable_history()
        # A real rerun uses a server-generated ID; seed the on-disk format so
        # this attempt also has a UUID that clients can try to reuse.
        write_private_json(self.sidecar(slot, "rerun"), {"id": job_id(origin)})
        self.attempts[slot].rerun_of = job_id(origin)
        self.recover()
        self.agrees_with_server()
        assert self.sidecar(slot, "log").is_file()
        assert self.sidecar(slot, "rerun").is_file()
        self.retire(slot, {"log", "rerun"} if lock_log else {"rerun"}, crash=crash)
        # An unlocked log must not make the recovered UUID reusable.
        if lock_log:
            self.unlock_sidecar(slot, "log")
        self.agrees_with_server()
        self.unlock_sidecar(slot, "rerun")
        event("retired rerun with locked sidecar")

    @precondition(lambda self: bool(self.attempts or self.retired))
    @rule(crash=st.booleans())
    def restart(self, crash: bool) -> None:
        event("abrupt restart" if crash else "graceful restart")
        if crash:
            self.wait_for_durable_history()
            self.stop(crash=True)
        self.recover()

    def wait_for_durable_history(self) -> None:
        terminal = sum(a.status not in ACTIVE for a in self.attempts.values())
        eventually(
            lambda: self.request("GET", "/job-history")[1]["jobs"] == terminal,
            lambda: f"history index did not settle at {terminal} terminal records",
        )

    def recover(self) -> None:
        for attempt in self.attempts.values():
            if attempt.status in ACTIVE:
                # After a crash the old worker may still read its request and
                # write its marker; no new server generation may run it.
                self.terminal_launch_generation[attempt.seed] = (
                    self.generation if attempt.status == "running" else None
                )
                attempt.status = "interrupted"
        self.start()

    @precondition(
        lambda self: any(a.status == "running" for a in self.attempts.values())
    )
    @rule(data=st.data(), committed=st.booleans())
    def crash_during_terminal_save(self, data: st.DataObject, committed: bool) -> None:
        slot = data.draw(
            st.sampled_from(
                [i for i, a in self.attempts.items() if a.status == "running"]
            ),
            label="running slot",
        )
        self.wait_for_durable_history()
        attempt = self.attempts[slot]
        self.wait_for_receipt(slot)
        cut = "after" if committed else "before"
        with self.gate(f"{cut}-record-{job_id(slot)}") as gate:
            (self.root / f"finish-{attempt.seed}").write_text(
                "output", encoding="utf-8"
            )
            self.finish(slot, "succeeded")
            for successor, other in self.attempts.items():
                if other.status == "running":
                    self.wait_for_receipt(successor)
            self.wait_at_gate(gate)
            self.stop(crash=True)
        output = self.folders[attempt.folder] / f"output-{attempt.seed}.txt"
        self.outputs.add(output)
        if committed:
            attempt.output = output
        else:
            # Visible completion is not durable yet. Startup reads the running record.
            attempt.status = "running"
            attempt.terminal_view = None
        self.recover()
        event(
            "crashed after terminal replace"
            if committed
            else "crashed before terminal replace"
        )

    @precondition(
        lambda self: any(a.status not in ACTIVE for a in self.attempts.values())
    )
    @rule(data=st.data(), lock_log=st.booleans())
    def crash_during_retirement(self, data: st.DataObject, lock_log: bool) -> None:
        slot = data.draw(
            st.sampled_from(
                [i for i, a in self.attempts.items() if a.status not in ACTIVE]
            ),
            label="finished slot",
        )
        locks = {"log"} if lock_log and self.sidecar(slot, "log").is_file() else set()
        self.retire(slot, locks, crash=True)

    def retire(self, slot: int, locks: set[str], *, crash: bool) -> None:
        self.wait_for_durable_history()
        for suffix in locks:
            self.sidecar_lock(slot, suffix).touch()
        if crash:
            jid = job_id(slot)
            with ThreadPoolExecutor(max_workers=1) as requests:
                with self.gate(f"retire-record-{jid}") as gate:
                    pending = requests.submit(
                        self.request, "DELETE", f"/job-history/{jid}"
                    )
                    self.wait_at_gate(gate)
                    self.stop(crash=True)
                with pytest.raises(ConnectionError):
                    pending.result(timeout=5)
            del self.attempts[slot]
            event(
                "crashed after retirement rename: "
                + ("+".join(sorted(locks)) or "unlocked")
            )
        else:
            self.remove([slot], mode="single")
        if locks:
            self.retired[slot] = locks
        if crash:
            self.recover()
        self.agrees_with_server()
        if locks or crash:
            self.submit(slot, folder=0, allowed=True)

    @precondition(
        lambda self: (
            bool(self.attempts)
            and all(a.status not in ACTIVE for a in self.attempts.values())
        )
    )
    @rule()
    def prune_at_startup(self) -> None:
        event("startup retention sweep")
        self.start(prune=True)
        self.attempts = {
            slot: a
            for slot, a in self.attempts.items()
            if a.status == "interrupted" or a.output is not None
        }
        self.agrees_with_server()
        self.start()

    @invariant()
    def agrees_with_server(self) -> None:
        self.wait_for_durable_history()
        code, body = self.request("GET", "/jobs")
        assert code == 200
        observed = {job["id"]: job["status"] for job in body["jobs"]}
        expected = {job_id(slot): a.status for slot, a in self.attempts.items()}
        assert len(body["jobs"]) == len(observed) and observed == expected
        running_folders = {
            a.folder: slot for slot, a in self.attempts.items() if a.status == "running"
        }
        assert len(running_folders) == sum(
            a.status == "running" for a in self.attempts.values()
        )
        queued = [slot for slot, a in self.attempts.items() if a.status == "queued"]
        for slot in range(3):
            jid = job_id(slot)
            if (attempt := self.attempts.get(slot)) is None:
                # Interrupted staging (.json.tmp) is not a committed artifact.
                artifacts = {
                    p.name for p in self.jobs.glob(f"{jid}.*") if p.suffix != ".tmp"
                }
                locked = self.retired.get(slot, set())
                assert artifacts == (
                    {f"{jid}.{suffix}" for suffix in locked | {"json.retired"}}
                    if locked
                    else set()
                )
                assert self.request("GET", f"/jobs/{jid}")[0] == 404, jid
            else:
                if attempt.status == "running":
                    self.wait_for_receipt(slot)
                elif attempt.status == "queued":
                    self.assert_queued(
                        slot,
                        position=queued.index(slot) + 1,
                        blocker=running_folders[attempt.folder],
                    )
                record = self.record(slot)
                assert (record["id"], record["params"]["seed"], record["status"]) == (
                    jid,
                    attempt.seed,
                    attempt.status,
                )
                code, body = self.request("GET", f"/jobs/{jid}?full=1")
                assert (code, body["status"], body["params"]["seed"]) == (
                    200,
                    attempt.status,
                    attempt.seed,
                )
                assert body.get("rerun_of") == attempt.rerun_of
                if attempt.status not in ACTIVE:
                    assert body.get("finished")
                    # These fields describe the attempt, not an in-memory queue
                    # or a freshly reconstructed event stream.
                    if attempt.terminal_view is None:
                        attempt.terminal_view = body
                    for key in ("started", "finished", "exit_code", "error", "result"):
                        assert body.get(key) == attempt.terminal_view.get(key), key
                if attempt.output is not None:
                    assert any(
                        Path(output["path"]) == attempt.output
                        for output in body["result"]["outputs"]
                    )
        for seed, generation in self.terminal_launch_generation.items():
            launches = list(self.root.glob(f"launch-{seed}-*"))
            assert not launches or (
                len(launches) == 1
                and launches[0].name.startswith(f"launch-{seed}-{generation}-")
            ), f"terminal attempt {seed} launched again: {launches}"
        for output in self.outputs:
            assert output.read_text(encoding="utf-8") == "fake published output"


TestJobServerModel = JobServerModel.TestCase


@pytest.fixture(scope="module", autouse=True)
def job_server_model_profile(
    tmp_path_factory: pytest.TempPathFactory, pytestconfig: pytest.Config
) -> None:
    JobServerModel.parent = tmp_path_factory.mktemp("job-server-model")
    # Preload once in a clean process, not by forking pytest with its threads.
    if sys.platform == "win32":
        JobServerModel.context = multiprocessing.get_context("spawn")
    else:
        multiprocessing.set_forkserver_preload(["tests.server_helpers"])
        JobServerModel.context = multiprocessing.get_context("forkserver")
        job_server_model_runner.ensure_untraced_forkserver()
    profile = pytestconfig.getoption("--job-server-model-profile")
    JobServerModel.smoke = profile == "ci"
    TestJobServerModel.settings = PROFILES[profile]


# Run both schedules explicitly while both IDs are free, not by sampling
# the dispatch rule after another CI boundary has consumed those IDs.
@settings(phases=[Phase.explicit], deadline=None)
@given(mode=st.sampled_from(["before_delivery", "bypass"]))
@example(mode="before_delivery")
@example(mode="bypass")
def test_job_server_dispatch(mode: str) -> None:
    if not JobServerModel.smoke:
        pytest.skip("dispatch schedules are generated by the long profile")
    model = JobServerModel()
    try:
        model.submit(slot=0, folder=0, allowed=True)
        model.wait_for_receipt(0)
        model.dispatch(mode)
        model.agrees_with_server()
    finally:
        model.teardown()


def test_2649_forkserver_child_coverage_reaches_impact_observations(
    tmp_path: Path,
) -> None:
    """Real forkserver model children flush and attribute coverage to this test file."""
    repo_root = Path(__file__).resolve().parents[1]
    cov_file = tmp_path / ".coverage"
    observations_file = tmp_path / "observations.json.gz"
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "COVERAGE_PROCESS_START",
            "COVERAGE_PROCESS_CONFIG",
            "COVERAGE_FILE",
            "PYTEST_CURRENT_TEST",
        }
    }
    clean_env["COVERAGE_FILE"] = str(cov_file)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "addopts=",
            "--cov=wgsextract_cli",
            "--cov-report=",
            "--cov-context=test",
            "--cov-config=.github/coverage-impact.ini",
            "-p",
            "scripts.ci_impact_observations",
            f"--basetemp={tmp_path / 'pytest'}",
            "tests/test_server_job_model.py::test_job_server_dispatch",
        ],
        cwd=repo_root,
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    # Invoke the observations exporter as a subprocess so this dev-only
    # Hypothesis test file stays out of the minimal ci-policy selector.
    exported = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.ci_impact_observations",
            "--coverage-file",
            str(cov_file),
            "--output",
            str(observations_file),
            "--run-id",
            "1",
            "--attempt",
            "1",
        ],
        cwd=repo_root,
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert exported.returncode == 0, exported.stdout + exported.stderr

    with gzip.open(observations_file, "rt", encoding="utf-8") as stream:
        observed = json.load(stream)
    assert "tests/test_server_job_model.py" in observed["functions"].get(
        "src/wgsextract_cli/server/jobs.py", {}
    ).get("JobManager.submit", ())
