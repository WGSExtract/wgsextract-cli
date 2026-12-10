"""Process entrypoints for the job-server state machine."""

import json
import os
import sys
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import mkstemp
from threading import Event, Thread
from unittest.mock import patch


def fake_runner(root: Path, generation: int) -> None:
    request = sys.stdin.readline()
    if not request:
        return
    params = json.loads(request)["params"]
    # One persistent marker per invocation, independent of job/log retention.
    fd, _ = mkstemp(prefix=f"launch-{params['seed']}-{generation}-", dir=root)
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
    print('{"event":"result","result":{"status":"cancelled"}}', flush=True)


def serve(root: Path, env: dict[str, str], control: Connection) -> None:
    from tests.server_helpers import _serve
    from wgsextract_cli.core.config import scoped_config
    from wgsextract_cli.server.job_history import JobHistoryPolicy

    os.environ.update(env)
    unlink = Path.unlink
    replace = os.replace

    jobs = root / "state" / "jobs"

    def pause_at_cut(cut: str, job_id: str) -> None:
        if (root / f"crash-{cut}-{job_id}").exists():
            (root / "crash-ready").touch()
            Event().wait()  # The parent now kills this process.

    def replace_at_crash_cut(source: Path, target: Path) -> None:
        target = Path(target)
        saving_record = target.parent == jobs and target.suffix == ".json"
        if saving_record:
            pause_at_cut("before-save", target.stem)
        replace(source, target)
        if saving_record:
            pause_at_cut("after-save", target.stem)
        elif target.parent == jobs and target.suffix == ".retired":
            pause_at_cut("retire", Path(source).stem)

    def unlink_with_locked_log(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".log" and (root / f"locked-{path.stem}").exists():
            raise PermissionError("simulated log held open without delete sharing")
        unlink(path, missing_ok=missing_ok)

    with (
        control,
        patch.object(Path, "unlink", unlink_with_locked_log),
        patch.object(os, "replace", replace_at_crash_cut),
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
