"""Stateful loopback server lifecycle, starting from an empty durable store.

Admission: refusals publish nothing, acknowledgement implies a record, and an
output folder has at most one running writer. #2232's desktop restart gate
(serialized with submissions, idle recheck under the gate, confirmed old
process exit) is covered by gui/app/tests, not modeled here.

Lifecycle: released workers end once; cancellation never queues a finished job.
Restart interrupts active jobs without replaying them; a process kill recovers
admitted work as interrupted and does not change already durable terminal jobs.

History (#2213): list and detail agree at request boundaries. Active entries
cannot be removed (even via a mixed bulk request); terminal entries disappear
from list, detail, and disk together, without touching user outputs. IDs cannot
be reused before record and sidecar cleanup. Under zero budget output receipts
and interrupted attempts survive, but unpinned terminal history can be dropped.

This models sequential HTTP actions with a controllable worker, not overlapping
requests. Keep the targeted startup/retention/history-delete tests for directory
ownership during blocked admission, terminal-save timeout, crashes during
retirement, and coverage-index fallback after removing a newer receipt.
"""

import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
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
        max_examples=8,
        stateful_step_count=9,
        deadline=None,
        derandomize=True,
        database=None,
    ),
    "long": settings(
        max_examples=160, stateful_step_count=12, deadline=None, database=None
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


class JobServerModel(RuleBasedStateMachine):
    parent: ClassVar[Path]

    def __init__(self) -> None:
        super().__init__()
        self.directory = TemporaryDirectory(dir=self.parent)
        self.root = Path(self.directory.name)
        self.jobs = self.root / "state" / "jobs"
        self.env = {**os.environ, **isolated_home_env(self.root / "home")}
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
        self.process: subprocess.Popen[bytes] | None = None
        try:
            self.start()
        except BaseException:
            self.teardown()
            raise

    def start(self, *, prune: bool = False) -> None:
        self.generation += 1
        ready = self.root / f"ready-{self.generation}"
        stderr = self.root / "server-stderr"
        if (process := self.process) is None:
            assert not prune
            with stderr.open("ab") as log:
                process = self.process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        job_server_model_runner.__name__,
                        "server",
                        str(self.root),
                        str(self.generation),
                    ],
                    env=self.env,
                    stdin=subprocess.PIPE,
                    stderr=log,
                )
        else:
            # Graceful restart closes the listener and manager, then reopens the
            # store in the same child interpreter to avoid repeated imports.
            assert process.stdin is not None
            process.stdin.write(b"prune\n" if prune else b"keep\n")
            process.stdin.flush()
        eventually(
            lambda: ready.is_file() or process.poll() is not None,
            lambda: (
                "job server did not become ready: " + stderr.read_text(encoding="utf-8")
            ),
        )
        assert ready.is_file(), stderr.read_text(encoding="utf-8")
        self.client = Client(ready.read_text(encoding="utf-8"))

    def stop(self, *, crash: bool = False) -> None:
        if (process := self.process) is None:
            return
        assert process.stdin is not None
        try:
            if crash:
                process.kill()
            process.stdin.close()
            code = process.wait(10)
            if not crash:
                assert code == 0, (self.root / "server-stderr").read_text(
                    encoding="utf-8"
                )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(10)
            self.process = None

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
        code, body = self.request("GET", f"/jobs/{job_id(slot)}?wait=5")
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
            terminal = sum(
                attempt.status not in ACTIVE for attempt in self.attempts.values()
            )
            eventually(
                lambda: self.request("GET", "/job-history")[1]["jobs"] == terminal,
                lambda: "terminal records did not become durable before the crash",
            )
            self.stop(crash=True)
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
                code, body = self.request("GET", f"/jobs/{jid}")
                assert (code, body["status"]) == (200, attempt.status)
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
    TestJobServerModel.settings = PROFILES[
        pytestconfig.getoption("--job-server-model-profile")
    ]
