"""Process entrypoints for the job-server state machine."""

import json
import os
import sys
from multiprocessing.connection import Connection
from pathlib import Path
from subprocess import Popen
from tempfile import mkstemp
from threading import Event, Thread
from typing import Any
from unittest.mock import patch


def hold_gate(gate: Path) -> None:
    if gate.is_file():
        gate.with_suffix(".ready").touch()
        released = Event()
        while gate.is_file():
            released.wait(0.003)


def fake_runner(root: Path, generation: int) -> None:
    request = sys.stdin.readline()
    if not request:
        return
    params = json.loads(request)["params"]
    # One persistent marker per invocation, independent of job/log retention.
    seed = params["seed"]
    fd, _ = mkstemp(prefix=f"launch-{seed}-{generation}-{os.getpid()}-", dir=root)
    os.close(fd)
    result_file = root / f"finish-{params['seed']}"
    stopped = Event()

    def watch_stop() -> None:
        os.read(sys.stdin.fileno(), 1)
        stopped.set()

    Thread(target=watch_stop, daemon=True).start()
    print(f"attempt {params['seed']}", file=sys.stderr, flush=True)
    while not stopped.is_set():
        if result_file.exists():
            outcome = result_file.read_text(encoding="utf-8")
            if outcome:
                result = {"status": "failed" if outcome == "failed" else "ok"}
                if outcome == "output":
                    path = Path(params["outdir"]) / f"output-{params['seed']}.txt"
                    path.write_text("fake published output", encoding="utf-8")
                    result["outputs"] = [{"path": str(path), "exists": True}]
                print(json.dumps({"event": "result", "result": result}), flush=True)
                return
        stopped.wait(0.003)
    hold_gate(root / f"stop-{seed}-{generation}")
    print('{"event":"result","result":{"status":"cancelled"}}', flush=True)


def serve(root: Path, env: dict[str, str], control: Connection) -> None:
    from tests.server_helpers import _serve
    from wgsextract_cli.core.config import scoped_config
    from wgsextract_cli.server import jobs as manager
    from wgsextract_cli.server.job_history import JobHistoryPolicy

    os.environ.update(env)
    unlink = Path.unlink
    replace = os.replace
    spawn_worker = manager.spawn_worker
    release_worker = manager.release_worker

    jobs = root / "state" / "jobs"

    def replace_at_record_gate(source: Path, target: Path) -> None:
        target = Path(target)
        saving_record = target.parent == jobs and target.suffix == ".json"
        if saving_record:
            hold_gate(root / f"before-record-{target.stem}")
        replace(source, target)
        if saving_record:
            hold_gate(root / f"after-record-{target.stem}")
        elif target.parent == jobs and target.suffix == ".retired":
            hold_gate(root / f"retire-record-{Path(source).stem}")

    def unlink_with_locked_sidecar(path: Path, missing_ok: bool = False) -> None:
        if (
            path.parent == jobs
            and path.suffix in {".log", ".rerun"}
            and (root / f"locked-{path.name}").exists()
        ):
            raise PermissionError("simulated sidecar held open without delete sharing")
        unlink(path, missing_ok=missing_ok)

    worker_seeds: dict[Popen[str], int] = {}

    def observe_spawn(command: list[str], **kwargs: Any) -> Popen[str]:
        record = Path(kwargs["stderr"].name).with_suffix(".json")
        seed = json.loads(record.read_text(encoding="utf-8"))["params"]["seed"]
        worker = spawn_worker(command, **kwargs)
        worker_seeds[worker] = seed
        assert worker.stdin is not None
        write = worker.stdin.write

        def observe_delivery(request: str) -> int:
            # Check at the real pipe write, not at the later worker read: a
            # fast late save must not make delivery look correctly ordered.
            saved = json.loads(record.read_text(encoding="utf-8"))
            delivery = {
                "record": [saved["id"], saved["params"]["seed"], saved["status"]],
                "reaped": sorted(p.name for p in root.glob(f"reaped-*-{generation}")),
            }
            (root / f"delivery-{seed}-{generation}").write_text(
                json.dumps(delivery), encoding="utf-8"
            )
            return write(request)

        worker.stdin.write = observe_delivery  # type: ignore[method-assign]
        return worker

    def observe_release(worker: Popen[str]) -> None:
        seed = worker_seeds.pop(worker)
        release_worker(worker)
        if worker.returncode is not None:
            (root / f"reaped-{seed}-{generation}").touch()

    with (
        control,
        patch.object(Path, "unlink", unlink_with_locked_sidecar),
        patch.object(os, "replace", replace_at_record_gate),
        patch.object(manager, "spawn_worker", observe_spawn),
        patch.object(manager, "release_worker", observe_release),
        scoped_config(root / "config.toml"),
    ):
        generation, prune = control.recv()
        while True:
            with _serve(
                root,
                [root / "work"],
                max_jobs=2,
                worker_command=[
                    sys.executable,
                    __file__,
                    str(root),
                    str(generation),
                ],
                history_policy=JobHistoryPolicy(0, 0) if prune else None,
            ) as client:
                control.send(client.url.removesuffix("/v1"))
                command = control.recv()
            if command is None:
                return
            generation, prune = command


if __name__ == "__main__":
    fake_runner(Path(sys.argv[1]), int(sys.argv[2]))
