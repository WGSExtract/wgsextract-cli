"""Process entrypoints for the job-server state machine."""

import json
import os
import sys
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


def serve(root: Path, generation: int) -> None:
    from tests.server_helpers import _serve
    from wgsextract_cli.core.config import scoped_config
    from wgsextract_cli.server.job_history import JobHistoryPolicy

    unlink = Path.unlink

    def unlink_with_locked_log(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".log" and (root / f"locked-{path.stem}").exists():
            raise PermissionError("simulated log held open without delete sharing")
        unlink(path, missing_ok=missing_ok)

    with (
        patch.object(Path, "unlink", unlink_with_locked_log),
        scoped_config(root / "config.toml"),
    ):
        prune = False
        while True:
            with _serve(
                root,
                [root / "work"],
                max_jobs=2,
                worker_command=[
                    sys.executable,
                    __file__,
                    "runner",
                    str(root),
                    str(generation),
                ],
                history_policy=JobHistoryPolicy(0, 0) if prune else None,
            ) as client:
                ready = root / f"ready-{generation}"
                temporary = ready.with_suffix(".tmp")
                temporary.write_text(client.url.removesuffix("/v1"), encoding="utf-8")
                temporary.replace(ready)
                command = sys.stdin.readline()
            if not command:
                return
            generation += 1
            prune = command.strip() == "prune"


if __name__ == "__main__":
    root = Path(sys.argv[2])
    generation = int(sys.argv[3])
    if sys.argv[1] == "runner":
        fake_runner(root, generation)
    else:
        serve(root, generation)
