"""Stateful loopback server lifecycle, starting from an empty durable store.

Admission: refusals publish nothing, acknowledgement implies a record, and an
output folder has at most one running writer. #2232's desktop restart gate
(serialized with submissions, idle recheck under the gate, confirmed old
process exit) is covered by gui/app/tests, not modeled here.

Lifecycle: released workers end once; cancellation never queues a finished job.
Restart interrupts active jobs without replaying them. A process kill on
opposite sides of terminal record replacement distinguishes an in-memory
completion from a durable terminal job, even before SQLite is updated.

History (#2213): list and detail agree at request boundaries. Active entries
cannot be removed (even via a mixed bulk request); terminal entries disappear
from list, detail, and disk together, without touching user outputs. IDs cannot
be reused before record and sidecar cleanup. Under zero budget output receipts
and interrupted attempts survive, but unpinned terminal history can be dropped.

This models sequential HTTP actions with a controllable worker, not overlapping
requests. Keep the targeted startup/retention/history-delete tests for directory
ownership during blocked admission, terminal-save timeout, and coverage-index fallback after removing a newer receipt.
Crash cuts cover terminal record replacement and the single-record retirement
rename; this is not a proof of multi-file or power-loss atomicity.
"""

import multiprocessing
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar
from uuid import UUID

import pytest
from hypothesis import event, settings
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

ACTIVE = {"queued", "running"}
SLOT = st.integers(0, 2)
FOLDER = st.integers(0, 1)
PROFILES = {
    "ci": settings(
        # Windows starts a fresh interpreter on every spawn; retain a smoke
        # budget there and exercise the crash cuts on the POSIX test lanes.
        max_examples=2 if sys.platform == "win32" else 4,
        stateful_step_count=8 if sys.platform == "win32" else 9,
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


@dataclass
class Attempt:
    seed: int
    folder: int
    status: str
    output: Path | None = None
    terminal_view: dict[str, Any] | None = None


class JobServerModel(RuleBasedStateMachine):
    parent: ClassVar[Path]
    context: ClassVar[multiprocessing.context.BaseContext]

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
        self.attempts: dict[int, Attempt] = {}
        self.terminal_launch_generation: dict[int, int | None] = {}
        self.retired: set[int] = set()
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
            self.control, child = self.context.Pipe()
            with child:
                process = self.context.Process(
                    target=job_server_model_runner.serve,
                    args=(self.root, self.env, child),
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
                process.kill()
            elif process.is_alive():
                self.control.send(None)
            process.join(10)
            assert process.exitcode is not None, "job server did not exit"
            if not crash:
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

    @initialize()
    def begin_with_admitted_job(self) -> None:
        self.submit(slot=0, folder=0, allowed=True)

    @rule(slot=SLOT, folder=FOLDER, allowed=st.booleans())
    def submit(self, slot: int, folder: int, allowed: bool) -> None:
        jid = job_id(slot)
        self.seed += 1
        path = self.folders[folder] if allowed else self.root
        code, body = self.request(
            "POST",
            "/ops/qc/fake-data",
            {"outdir": str(path), "seed": self.seed},
            headers={"X-WGSE-Job-ID": jid},
        )
        if slot in self.attempts or slot in self.retired:
            assert (code, body["error"]["code"]) == (409, "job_id_in_use")
            if slot in self.retired:
                event("blocked ID reuse while log is locked")
        elif not allowed:
            assert (code, body["error"]["code"]) == (403, "path_not_allowed")
        else:
            queued = any(
                a.folder == folder and a.status == "running"
                for a in self.attempts.values()
            )
            expected = "queued" if queued else "running"
            assert (code, body["status"], body["id"]) == (202, expected, jid)
            self.attempts[slot] = Attempt(self.seed, folder, expected)
            event(f"admitted {expected} job")

    def finish(self, slot: int, status: str) -> None:
        code, body = self.request("GET", f"/jobs/{job_id(slot)}?wait=5&full=1")
        assert (code, body["status"]) == (200, status)
        attempt = self.attempts[slot]
        if attempt.status == "queued":
            assert body.get("started") is None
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
            assert code in {200, 202}, body
            self.finish(slot, "cancelled")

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
        attempt = self.attempts[slot]
        event(f"released worker: {outcome}")
        (self.root / f"finish-{attempt.seed}").write_text(outcome, encoding="utf-8")
        self.finish(slot, "failed" if outcome == "failed" else "succeeded")
        if outcome == "output":
            attempt.output = self.folders[attempt.folder] / f"output-{attempt.seed}.txt"
            self.outputs.add(attempt.output)

    @rule(slots=st.lists(SLOT, min_size=1, max_size=3), bulk=st.booleans())
    def remove(self, slots: list[int], bulk: bool) -> None:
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
        jid = job_id(slot)
        has_log = (self.jobs / f"{jid}.log").is_file()
        if has_log:
            (self.root / f"locked-{jid}").touch()
        self.remove([slot], bulk=False)
        if has_log:
            self.retired.add(slot)
            self.submit(slot, folder=0, allowed=True)

    @precondition(lambda self: bool(self.retired))
    @rule(data=st.data())
    def reuse_after_unlock(self, data: st.DataObject) -> None:
        slot = data.draw(st.sampled_from(sorted(self.retired)), label="retired slot")
        (self.root / f"locked-{job_id(slot)}").unlink()
        self.retired.remove(slot)
        self.submit(slot, folder=0, allowed=True)
        assert not (self.jobs / f"{job_id(slot)}.json.retired").exists()
        event("reused ID after log cleanup")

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
            lambda: "terminal records did not become durable before the crash",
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

    def kill_at_cut(self, trigger: Path) -> None:
        ready = self.root / "crash-ready"
        try:
            eventually(ready.is_file, lambda: f"did not reach {trigger.name}")
        finally:
            self.stop(crash=True)
            ready.unlink(missing_ok=True)
            trigger.unlink()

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
        # The running record is already durable when the worker reads its request.
        eventually(
            lambda: any(self.root.glob(f"launch-{attempt.seed}-{self.generation}-*")),
            lambda: "worker did not receive its request",
        )
        trigger = (
            self.root
            / f"crash-{'after' if committed else 'before'}-save-{job_id(slot)}"
        )
        trigger.touch()
        try:
            (self.root / f"finish-{attempt.seed}").write_text(
                "output", encoding="utf-8"
            )
            self.finish(slot, "succeeded")
        finally:
            self.kill_at_cut(trigger)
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
        jid = job_id(slot)
        self.wait_for_durable_history()
        lock_log = lock_log and (self.jobs / f"{jid}.log").is_file()
        if lock_log:
            (self.root / f"locked-{jid}").touch()
        trigger = self.root / f"crash-retire-{jid}"
        trigger.touch()
        with ThreadPoolExecutor(max_workers=1) as requests:
            pending = requests.submit(self.request, "DELETE", f"/job-history/{jid}")
            self.kill_at_cut(trigger)
            with pytest.raises(ConnectionError):
                pending.result(timeout=5)
        del self.attempts[slot]
        if lock_log:
            self.retired.add(slot)
        self.recover()
        self.agrees_with_server()
        self.submit(slot, folder=0, allowed=True)
        event(
            "crashed after retirement rename with locked log"
            if lock_log
            else "crashed after retirement rename"
        )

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
        code, body = self.request("GET", "/jobs")
        assert code == 200
        observed = {job["id"]: job["status"] for job in body["jobs"]}
        expected = {job_id(slot): a.status for slot, a in self.attempts.items()}
        assert len(body["jobs"]) == len(observed) and observed == expected
        for slot in range(3):
            jid = job_id(slot)
            record = self.jobs / f"{jid}.json"
            if (attempt := self.attempts.get(slot)) is None:
                if slot in self.retired:
                    assert not record.exists()
                    assert record.with_suffix(".json.retired").is_file()
                    assert record.with_suffix(".log").is_file()
                else:
                    assert not list(self.jobs.glob(f"{jid}.*"))
                assert self.request("GET", f"/jobs/{jid}")[0] == 404, jid
            else:
                assert record.is_file()
                code, body = self.request("GET", f"/jobs/{jid}?full=1")
                assert (code, body["status"], body["params"]["seed"]) == (
                    200,
                    attempt.status,
                    attempt.seed,
                )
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


@pytest.fixture(scope="class", autouse=True)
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
    TestJobServerModel.settings = PROFILES[
        pytestconfig.getoption("--job-server-model-profile")
    ]
