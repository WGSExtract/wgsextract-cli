"""Cross-process locking and concurrency tests for command-name migration."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import multiprocessing
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NoReturn

import pytest

from tests.server_preflight_helpers import ensure_wgsextractd_binary
from wgsextract_cli.core.command_migration import (
    DIGEST_JOURNAL_FILENAME,
    IN_PROGRESS_FILENAME,
    MARKER_FILENAME,
    RENAMED_COMMANDS,
    ensure_migrated,
    migrate_workspace,
)
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.core.utils import WGSExtractError


def _retired_for(current: str) -> str:
    return next(old for old, new in RENAMED_COMMANDS.items() if new == current)


def _manifest(command: str) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "command": command,
        "status": "ok",
        "exit_code": 0,
        "inputs": [{"path": "/tmp/sample.cram", "kind": "cram", "role": "input"}],
        "outputs": [],
        "metrics": {},
        "warnings": [],
        "resources": [],
        "provenance": {"version": "0.14.0", "finished": "2026-12-01T00:00:00+00:00"},
    }


@contextlib.contextmanager
def _scoped_task_env(env: dict[str, str], cwd: str) -> Iterator[None]:
    """Apply the submitting test's environment and working directory for one task."""
    saved_env = dict(os.environ)
    saved_cwd = os.getcwd()
    try:
        os.environ.clear()
        os.environ.update(env)
        os.chdir(cwd)
        yield
    finally:
        os.chdir(saved_cwd)
        os.environ.clear()
        os.environ.update(saved_env)


def _spawn_pool_loop(conn: Any) -> None:
    """Long-lived spawned OS worker executing isolated migration/lock tasks."""
    from wgsextract_cli.core import command_migration as cm
    from wgsextract_cli.core import users_workspace as uw
    from wgsextract_cli.core.config import scoped_config

    while True:
        try:
            message = conn.recv()
        except EOFError:
            return
        if message is None:
            return
        op, payload, task_env, task_cwd = message
        if op == "shutdown":
            return
        if op == "migrate":
            (
                mode,
                config_path_str,
                workspace_str,
                state_dir_str,
                extra_roots,
                library_str,
                delay_on_rewrite,
                worker_id,
            ) = payload
            config_path = Path(config_path_str)
            workspace_dir = Path(workspace_str)
            state_dir = Path(state_dir_str)
            roots = [Path(p) for p in extra_roots]
            library = Path(library_str) if library_str is not None else None
            real_replace = os.replace

            def _slow_replace(
                src: Any,
                dst: Any,
                *args: Any,
                _real: Any = real_replace,
                _delay: float = delay_on_rewrite,
                **kwargs: Any,
            ) -> None:
                _real(src, dst, *args, **kwargs)
                if str(dst).endswith(".manifest.json"):
                    time.sleep(_delay)

            try:
                with _scoped_task_env(task_env, task_cwd):
                    conn.send("ready")
                    if conn.recv() != "go":
                        return
                    with pytest.MonkeyPatch.context() as mp:
                        mp.setattr(uw, "users_workspace", lambda _ws=workspace_dir: _ws)
                        if delay_on_rewrite > 0:
                            mp.setattr(os, "replace", _slow_replace)
                        with scoped_config(config_path):
                            if mode == "auto":
                                summary = cm.ensure_migrated(
                                    extra_roots=roots,
                                    state_dir=state_dir,
                                    lock_timeout=15.0,
                                )
                            else:
                                summary = cm.migrate_workspace(
                                    roots,
                                    library=library,
                                    state_dir=state_dir,
                                    lock_timeout=15.0,
                                )
                conn.send(
                    (
                        worker_id,
                        "ok",
                        None if summary is None else summary.rewritten,
                    )
                )
            except BaseException as exc:  # pragma: no cover - surfaced in parent
                conn.send((worker_id, "error", f"{type(exc).__name__}: {exc}"))
        elif op == "hold_lock":
            state_dir = Path(payload)
            try:
                with _scoped_task_env(task_env, task_cwd):
                    state_dir.mkdir(parents=True, exist_ok=True)
                    lock_target = state_dir.resolve() / MARKER_FILENAME
                    with exclusive_lock(lock_target, timeout=5.0):
                        conn.send("acquired")
                        conn.recv()
                conn.send(("ok", None))
            except BaseException as exc:  # pragma: no cover - surfaced in parent
                conn.send(("error", f"{type(exc).__name__}: {exc}"))
        elif op == "slow_library":
            config_path_str, workspace_str, state_dir_str, lib_str = payload
            workspace_dir = Path(workspace_str)
            resolved_lib = Path(lib_str).resolve()
            real_walk = os.walk

            def _pausing_walk(
                top: Any,
                *args: Any,
                _real: Any = real_walk,
                _target: Path = resolved_lib,
                **kwargs: Any,
            ) -> Any:
                if Path(top).resolve() == _target:
                    conn.send("in_library")
                    conn.recv()
                return _real(top, *args, **kwargs)

            try:
                with _scoped_task_env(task_env, task_cwd):
                    with pytest.MonkeyPatch.context() as mp:
                        mp.setattr(uw, "users_workspace", lambda _ws=workspace_dir: _ws)
                        mp.setattr(os, "walk", _pausing_walk)
                        with scoped_config(Path(config_path_str)):
                            summary = cm.ensure_migrated(
                                state_dir=Path(state_dir_str), lock_timeout=15.0
                            )
                conn.send(("ok", None if summary is None else summary.rewritten))
            except BaseException as exc:  # pragma: no cover - surfaced in parent
                conn.send(("error", f"{type(exc).__name__}: {exc}"))
        elif op == "paused_rewrite":
            config_path_str, workspace_str, state_dir_str, lib_str = payload
            workspace_dir = Path(workspace_str)
            real_replace = os.replace

            def _pausing_replace(
                src: Any,
                dst: Any,
                *args: Any,
                _real: Any = real_replace,
                **kwargs: Any,
            ) -> None:
                if Path(dst).name == "wgsextract.sample.toml":
                    conn.send("paused")
                    conn.recv()
                _real(src, dst, *args, **kwargs)

            try:
                with _scoped_task_env(task_env, task_cwd):
                    with pytest.MonkeyPatch.context() as mp:
                        mp.setattr(uw, "users_workspace", lambda _ws=workspace_dir: _ws)
                        mp.setattr(os, "replace", _pausing_replace)
                        with scoped_config(Path(config_path_str)):
                            summary = cm.migrate_workspace(
                                [Path(lib_str)],
                                library=Path(lib_str),
                                state_dir=Path(state_dir_str),
                                lock_timeout=15.0,
                            )
                conn.send(("ok", summary.rewritten))
            except BaseException as exc:  # pragma: no cover - surfaced in parent
                conn.send(("error", f"{type(exc).__name__}: {exc}"))


class _SpawnWorker:
    """Persistent real ``spawn`` OS process reused across concurrency tests."""

    def __init__(self) -> None:
        self._ctx = multiprocessing.get_context("spawn")
        self._conn: Any = None
        self._proc: Any = None

    def start(self) -> None:
        parent_conn, child_conn = self._ctx.Pipe()
        proc = self._ctx.Process(target=_spawn_pool_loop, args=(child_conn,))
        proc.start()
        child_conn.close()
        self._conn = parent_conn
        self._proc = proc

    def ensure_alive(self) -> None:
        if self._proc is None:
            self.start()
            return
        if not self._proc.is_alive():
            proc = self._proc
            proc.join(timeout=5)
            exitcode = proc.exitcode
            self._close_conn()
            self._proc = None
            raise AssertionError(
                f"spawn worker died unexpectedly between tasks with exitcode={exitcode}"
            )

    def _fail_pipe(self, exc: BaseException) -> NoReturn:
        self._close_conn()
        proc = self._proc
        exitcode: int | None = None
        if proc is not None:
            exitcode = self._reap(proc, force=False)
            self._proc = None
        raise AssertionError(
            f"spawn worker died during task with exitcode={exitcode}"
        ) from exc

    def send_task(self, op: str, payload: Any) -> None:
        try:
            self._conn.send((op, payload, dict(os.environ), os.getcwd()))
        except (EOFError, BrokenPipeError, OSError) as exc:
            self._fail_pipe(exc)

    def send(self, message: Any) -> None:
        try:
            self._conn.send(message)
        except (EOFError, BrokenPipeError, OSError) as exc:
            self._fail_pipe(exc)

    def recv(self, timeout: float = 20.0) -> Any:
        try:
            ready = self._conn.poll(timeout)
        except (EOFError, BrokenPipeError, OSError) as exc:
            self._fail_pipe(exc)
        if not ready:
            self.discard()
            raise TimeoutError(f"spawn worker did not reply within {timeout}s")
        try:
            return self._conn.recv()
        except (EOFError, BrokenPipeError, OSError) as exc:
            self._fail_pipe(exc)

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _reap(self, proc: Any, *, force: bool) -> int | None:
        if force and proc.is_alive():
            proc.terminate()
        proc.join(timeout=5)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=5)
        if proc.is_alive():
            raise RuntimeError(f"failed to reap spawn worker pid={proc.pid}")
        return proc.exitcode

    def discard(self) -> None:
        """Forcibly terminate and reap this worker after an incomplete exchange."""
        self._close_conn()
        proc = self._proc
        if proc is not None:
            self._reap(proc, force=True)
            self._proc = None

    def close(self, *, require_clean_exit: bool = True) -> None:
        proc = self._proc
        if self._conn is not None:
            try:
                if proc is not None and proc.is_alive():
                    self._conn.send(("shutdown", None, None, None))
            except OSError:
                pass
            self._close_conn()
        if proc is not None:
            exitcode = self._reap(proc, force=False)
            self._proc = None
            if require_clean_exit and exitcode != 0:
                raise AssertionError(
                    f"spawn worker exited abnormally with exitcode={exitcode}"
                )


def _discard_workers(*workers: _SpawnWorker) -> None:
    errors: list[BaseException] = []
    for worker in workers:
        try:
            worker.discard()
        except BaseException as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


def _run_two_worker_migrate(
    worker_a: _SpawnWorker,
    worker_b: _SpawnWorker,
    payload_a: tuple[Any, ...],
    payload_b: tuple[Any, ...],
) -> dict[str, tuple[str, Any]]:
    worker_a.ensure_alive()
    worker_b.ensure_alive()
    completed = False
    try:
        worker_a.send_task("migrate", payload_a)
        worker_b.send_task("migrate", payload_b)
        assert worker_a.recv(timeout=20) == "ready"
        assert worker_b.recv(timeout=20) == "ready"
        worker_a.send("go")
        worker_b.send("go")
        res_a = worker_a.recv(timeout=30)
        res_b = worker_b.recv(timeout=30)
        completed = True
    finally:
        if not completed:
            _discard_workers(worker_a, worker_b)
    return {r[0]: (r[1], r[2]) for r in (res_a, res_b)}


@pytest.fixture(scope="module")
def _spawn_workers() -> Any:
    worker_a = _SpawnWorker()
    worker_b = _SpawnWorker()
    try:
        yield worker_a, worker_b
    finally:
        errors: list[BaseException] = []
        for worker in (worker_a, worker_b):
            try:
                worker.close(require_clean_exit=True)
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise errors[0]


def _write_config(config_path: Path, lib: Path) -> None:
    config_path.write_text(
        f'mygenomes_library = "{lib.as_posix()}"\n',
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("mode_a", "mode_b"),
    [
        ("auto", "auto"),
        ("auto", "explicit"),
        ("explicit", "explicit"),
    ],
)
def test_concurrent_processes_preserve_marker_digests_and_repair_cohort_bindings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
    mode_a: str,
    mode_b: str,
) -> None:
    """Two processes migrating the same tree concurrently serialize marker reads,
    file rewrites and marker publication so saved digest transitions survive for
    later cohort SHA-256 repair."""
    lib = tmp_path / "mygenomes"
    cohort_dir = tmp_path / "cohorts"
    state_dir = tmp_path / "state"
    workspace_dir = tmp_path / "workspace"
    lib.mkdir()
    cohort_dir.mkdir()
    config_path = tmp_path / "config.toml"
    _write_config(config_path, lib)

    ancestry = lib / "alice.ancestry.manifest.json"
    relate = lib / "family.relate.manifest.json"
    ancestry.write_text(
        json.dumps(_manifest(_retired_for("ancestry admixture"))), encoding="utf-8"
    )
    relate.write_text(
        json.dumps(_manifest(_retired_for("ancestry relate"))), encoding="utf-8"
    )
    orig_ancestry_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    orig_relate_sha = hashlib.sha256(relate.read_bytes()).hexdigest()

    cohort_file = cohort_dir / "family.cohort.json"
    cohort_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {
                            "path": str(ancestry),
                            "sha256": orig_ancestry_sha,
                        },
                    },
                    {
                        "id": "p2",
                        "ancestry": {"path": str(ancestry), "sha256": "0" * 64},
                    },
                ],
                "relatedness": {
                    "result": {"path": str(relate), "sha256": orig_relate_sha}
                },
            }
        ),
        encoding="utf-8",
    )

    worker_a, worker_b = _spawn_workers
    outcomes = _run_two_worker_migrate(
        worker_a,
        worker_b,
        (
            mode_a,
            str(config_path),
            str(workspace_dir),
            str(state_dir),
            [],
            str(lib) if mode_a == "explicit" else None,
            0.03,
            "a",
        ),
        (
            mode_b,
            str(config_path),
            str(workspace_dir),
            str(state_dir),
            [],
            str(lib) if mode_b == "explicit" else None,
            0.0,
            "b",
        ),
    )
    assert outcomes["a"][0] == "ok", outcomes
    assert outcomes["b"][0] == "ok", outcomes
    # Exactly one worker rewrote the two manifests; the serialized second worker saw them current.
    rewritten_counts = sorted(count or 0 for _, count in outcomes.values())
    assert rewritten_counts == [0, 2]

    new_ancestry_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    new_relate_sha = hashlib.sha256(relate.read_bytes()).hexdigest()
    assert (
        json.loads(ancestry.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )
    assert (
        json.loads(relate.read_text(encoding="utf-8"))["command"] == "ancestry relate"
    )

    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker_doc["migrated_digests"][orig_ancestry_sha] == new_ancestry_sha
    assert marker_doc["migrated_digests"][orig_relate_sha] == new_relate_sha
    assert str(lib.resolve()) in marker_doc["migrated_roots"]

    # Phase 2: cohort migration repairs both valid bindings and leaves the tampered one intact.
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace", lambda: workspace_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )
    phase2 = ensure_migrated(extra_roots=[cohort_dir], state_dir=state_dir)
    assert phase2 is not None
    assert phase2.rewritten == 1

    repaired = json.loads(cohort_file.read_text(encoding="utf-8"))
    assert repaired["participants"][0]["ancestry"]["sha256"] == new_ancestry_sha
    assert repaired["participants"][1]["ancestry"]["sha256"] == "0" * 64
    assert repaired["relatedness"]["result"]["sha256"] == new_relate_sha


def test_concurrent_processes_disjoint_roots_merge_marker_state(
    tmp_path: Path,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
) -> None:
    """Two concurrent automatic migrations with different extra roots preserve
    both roots and both digest transitions in the shared marker."""
    lib = tmp_path / "mygenomes"
    root_a = tmp_path / "serve_a"
    root_b = tmp_path / "serve_b"
    state_dir = tmp_path / "state"
    workspace_dir = tmp_path / "workspace"
    for folder in (lib, root_a, root_b):
        folder.mkdir()
    config_path = tmp_path / "config.toml"
    _write_config(config_path, lib)

    file_a = root_a / "a.manifest.json"
    file_b = root_b / "b.manifest.json"
    file_a.write_text(
        json.dumps(_manifest(_retired_for("health hla"))), encoding="utf-8"
    )
    file_b.write_text(
        json.dumps(_manifest(_retired_for("health pgs"))), encoding="utf-8"
    )
    orig_a = hashlib.sha256(file_a.read_bytes()).hexdigest()
    orig_b = hashlib.sha256(file_b.read_bytes()).hexdigest()

    worker_a, worker_b = _spawn_workers
    outcomes = _run_two_worker_migrate(
        worker_a,
        worker_b,
        (
            "auto",
            str(config_path),
            str(workspace_dir),
            str(state_dir),
            [str(root_a)],
            None,
            0.03,
            "a",
        ),
        (
            "auto",
            str(config_path),
            str(workspace_dir),
            str(state_dir),
            [str(root_b)],
            None,
            0.03,
            "b",
        ),
    )
    assert outcomes["a"][0] == "ok", outcomes
    assert outcomes["b"][0] == "ok", outcomes

    new_a = hashlib.sha256(file_a.read_bytes()).hexdigest()
    new_b = hashlib.sha256(file_b.read_bytes()).hexdigest()
    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert str(root_a.resolve()) in marker_doc["migrated_roots"]
    assert str(root_b.resolve()) in marker_doc["migrated_roots"]
    assert marker_doc["migrated_digests"][orig_a] == new_a
    assert marker_doc["migrated_digests"][orig_b] == new_b


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: RuntimeError("unexpected migration error"),
        lambda: WGSExtractError("inner migration error"),
    ],
)
def test_migration_lock_released_on_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Any,
) -> None:
    """Any exception inside migration releases the cross-process lock and
    propagates untouched (inner WGSExtractError is not misreported as timeout)."""
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    state_dir = tmp_path / "state"
    manifest = lib / "sample.manifest.json"
    manifest.write_text(
        json.dumps(_manifest(_retired_for("health smn"))), encoding="utf-8"
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    real_walk = os.walk
    expected = error_factory()
    resolved_lib = lib.resolve()

    def _boom_walk(top: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(top).resolve() == resolved_lib:
            raise expected
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(os, "walk", _boom_walk)
    with pytest.raises(type(expected), match=str(expected)):
        ensure_migrated(state_dir=state_dir)

    # Lock is immediately acquirable without waiting, and subsequent migration succeeds.
    with exclusive_lock(state_dir.resolve() / MARKER_FILENAME, timeout=0):
        pass

    monkeypatch.setattr(os, "walk", real_walk)
    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None
    assert summary.rewritten == 1
    assert json.loads(manifest.read_text(encoding="utf-8"))["command"] == "health smn"


def test_automatic_migration_skips_with_warning_when_lock_held_and_retries_later(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
) -> None:
    """Automatic migration skips with a clear warning if another process holds
    the lock past timeout, leaving the marker absent so the next start retries."""
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    state_dir = tmp_path / "state"
    manifest = lib / "sample.manifest.json"
    old_cmd = _retired_for("health cyp2d6")
    manifest.write_text(json.dumps(_manifest(old_cmd)), encoding="utf-8")

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    holder, _ = _spawn_workers
    holder.ensure_alive()
    completed = False
    try:
        holder.send_task("hold_lock", str(state_dir))
        assert holder.recv(timeout=10) == "acquired", (
            "lock holder did not acquire migration lock"
        )
        try:
            with caplog.at_level(logging.WARNING):
                skipped = ensure_migrated(state_dir=state_dir, lock_timeout=0.02)
            assert skipped is None
            assert (
                json.loads(manifest.read_text(encoding="utf-8"))["command"] == old_cmd
            )
            assert not (state_dir / MARKER_FILENAME).exists()
            warnings = "\n".join(r.message for r in caplog.records)
            assert "another migration is still running" in warnings
            assert "retry on the next start" in warnings
        finally:
            holder.send("release")
            assert holder.recv(timeout=10) == ("ok", None)
            completed = True
    finally:
        if not completed:
            holder.discard()

    # Next start retries and completes cleanly.
    retried = ensure_migrated(state_dir=state_dir, lock_timeout=5.0)
    assert retried is not None
    assert retried.rewritten == 1
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"] == "health cyp2d6"
    )


def test_explicit_migrate_waits_for_lock_and_errors_clearly_on_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
) -> None:
    """Explicit ``mygenomes migrate`` waits for an active migration lock holder,
    and raises a clear WGSExtractError if the bounded wait expires."""
    import threading

    lib = tmp_path / "mygenomes"
    lib.mkdir()
    state_dir = tmp_path / "state"
    manifest = lib / "sample.manifest.json"
    manifest.write_text(
        json.dumps(_manifest(_retired_for("health acmg"))), encoding="utf-8"
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    holder, _ = _spawn_workers
    holder.ensure_alive()
    completed = False
    try:
        holder.send_task("hold_lock", str(state_dir))
        assert holder.recv(timeout=10) == "acquired", (
            "lock holder did not acquire migration lock"
        )
        try:
            with pytest.raises(
                WGSExtractError, match="Timed out.*command-name migration lock"
            ):
                migrate_workspace([lib], state_dir=state_dir, lock_timeout=0.02)
        finally:
            holder.send("release")
            assert holder.recv(timeout=10) == ("ok", None)
            completed = True
    finally:
        if not completed:
            holder.discard()

    # When the holder finishes within the bounded wait, explicit migrate waits and succeeds.
    holder.ensure_alive()
    completed2 = False
    try:
        holder.send_task("hold_lock", str(state_dir))
        assert holder.recv(timeout=10) == "acquired"
        release_lock = threading.Lock()
        released = False

        def _release_once() -> None:
            nonlocal released
            with release_lock:
                if not released:
                    released = True
                    holder.send("release")

        timer = threading.Timer(0.06, _release_once)
        timer.start()
        try:
            summary = migrate_workspace([lib], state_dir=state_dir, lock_timeout=5.0)
        finally:
            timer.cancel()
            timer.join(timeout=5)
            _release_once()
            assert holder.recv(timeout=10) == ("ok", None)
            completed2 = True
    finally:
        if not completed2:
            holder.discard()
    assert summary.rewritten == 1
    assert json.loads(manifest.read_text(encoding="utf-8"))["command"] == "health acmg"


def test_jobs_dir_owner_lock_held_while_migrating_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Migration holds ``state/server/jobs/owner.guard`` only for the jobs pass,
    and releases it before walking library/output roots."""
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    manifest = lib / "sample.manifest.json"
    manifest.write_text(
        json.dumps(_manifest(_retired_for("health smn"))), encoding="utf-8"
    )
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "job-1.json"
    job_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "id": "job-1",
                "op": _retired_for("health hla").replace(" ", "/"),
                "kind": "job",
                "params": {},
                "status": "succeeded",
                "created": "2026-12-01T00:00:00+00:00",
                "result": _manifest(_retired_for("health hla")),
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    real_walk = os.walk
    resolved_jobs = jobs_dir.resolve()
    resolved_lib = lib.resolve()
    owner_locked_during: dict[str, bool] = {}

    def _check_owner_lock(top: Any, *args: Any, **kwargs: Any) -> Any:
        resolved = Path(top).resolve()
        if resolved in (resolved_jobs, resolved_lib):
            label = "jobs" if resolved == resolved_jobs else "lib"
            try:
                with exclusive_lock(jobs_dir / "owner", timeout=0):
                    owner_locked_during[label] = False
            except WGSExtractError:
                owner_locked_during[label] = True
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(os, "walk", _check_owner_lock)
    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None and summary.rewritten == 2
    assert owner_locked_during == {"jobs": True, "lib": False}

    # Owner lock is released after migration finishes.
    with exclusive_lock(jobs_dir / "owner", timeout=0):
        pass


def test_serve_starts_during_long_cli_migration_of_library_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
) -> None:
    """A long CLI migration walking library roots does not hold ``owner.guard``,
    so a concurrently starting ``wgsextract serve`` starts cleanly even if its
    startup migration times out waiting for the migration lock."""
    import signal
    import threading
    import urllib.request

    from wgsextract_cli.cli import parser as cli_parser
    from wgsextract_cli.commands import serve as serve_cmd
    from wgsextract_cli.core import command_migration as cm
    from wgsextract_cli.core import stop

    lib = tmp_path / "mygenomes"
    lib.mkdir()
    lib_manifest = lib / "sample.manifest.json"
    lib_manifest.write_text(
        json.dumps(_manifest(_retired_for("health acmg"))), encoding="utf-8"
    )
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    job_file = jobs_dir / "job-1.json"
    job_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "id": "job-1",
                "op": _retired_for("health hla").replace(" ", "/"),
                "kind": "job",
                "params": {},
                "status": "succeeded",
                "created": "2026-12-01T00:00:00+00:00",
                "result": _manifest(_retired_for("health hla")),
            }
        ),
        encoding="utf-8",
    )
    workspace_dir = tmp_path / "workspace"
    config_path = tmp_path / "config.toml"
    _write_config(config_path, lib)

    cli_worker, _ = _spawn_workers
    cli_worker.ensure_alive()
    probe_errors: list[BaseException] = []
    observed_ops: list[str] = []
    probe_thread: threading.Thread | None = None
    completed = False
    try:
        cli_worker.send_task(
            "slow_library",
            (str(config_path), str(workspace_dir), str(state_dir), str(lib)),
        )
        assert cli_worker.recv(timeout=15) == "in_library", (
            "CLI worker did not reach library walk"
        )
        try:
            real_ensure_migrated = cm.ensure_migrated

            def _short_timeout_ensure_migrated(*args: Any, **kwargs: Any) -> Any:
                kwargs.setdefault("lock_timeout", 0.02)
                return real_ensure_migrated(*args, **kwargs)

            monkeypatch.setattr(cm, "ensure_migrated", _short_timeout_ensure_migrated)
            monkeypatch.setattr(
                "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
            )
            monkeypatch.setattr(
                "wgsextract_cli.core.users_workspace.users_workspace",
                lambda: workspace_dir,
            )
            monkeypatch.setattr(
                "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
            )
            daemon_bin = ensure_wgsextractd_binary()
            monkeypatch.setenv(
                "PATH",
                os.pathsep.join(
                    filter(None, (str(daemon_bin.parent), os.environ.get("PATH")))
                ),
            )

            parser, base = cli_parser.build_parser()
            args, _ = cli_parser.parse_args(
                parser, base, ["serve", "--allow", str(lib), "--port", "0"]
            )
            discovery_path = state_dir / "server" / "server.json"

            def _probe_and_stop() -> None:
                try:
                    deadline = time.monotonic() + 15.0
                    while not discovery_path.is_file():
                        if time.monotonic() >= deadline:
                            raise TimeoutError("serve did not publish server.json")
                        time.sleep(0.01)
                    discovery = json.loads(discovery_path.read_text(encoding="utf-8"))
                    req = urllib.request.Request(
                        f"{discovery['url']}/jobs",
                        headers={"Authorization": f"Bearer {discovery['token']}"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        if resp.status != 200:
                            raise AssertionError(
                                f"unexpected HTTP status {resp.status}"
                            )
                        payload = json.loads(resp.read().decode("utf-8"))
                    observed_ops.extend(job["op"] for job in payload["jobs"])
                except BaseException as exc:  # pragma: no cover - surfaced below
                    probe_errors.append(exc)
                finally:
                    stop.signum = signal.SIGTERM

            with stop.signal_handlers():
                probe_thread = threading.Thread(target=_probe_and_stop, daemon=True)
                probe_thread.start()
                serve_cmd.run(args)
                probe_thread.join(timeout=10)
                assert not probe_thread.is_alive()

            assert not probe_errors, probe_errors
            assert observed_ops == ["health/hla"]
        finally:
            stop.signum = signal.SIGTERM
            if probe_thread is not None and probe_thread.is_alive():
                probe_thread.join(timeout=5)
            stop.reset()
            cli_worker.send("release")
            status, rewritten = cli_worker.recv(timeout=20)
            completed = True
    finally:
        if not completed:
            cli_worker.discard()

    assert status == "ok", rewritten
    assert rewritten == 2
    assert (
        json.loads(lib_manifest.read_text(encoding="utf-8"))["command"] == "health acmg"
    )


def test_reverse_order_cohort_repair_rescans_already_migrated_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a cohort's root was migrated before its manifests' root appeared,
    migrating the later root rescans cohorts in already-migrated roots and
    repairs valid SHA-256 bindings while leaving tampered hashes untouched."""
    cohort_dir = tmp_path / "cohorts"
    cohort_dir.mkdir()
    missing_out = tmp_path / "later_drive" / "out"
    state_dir = tmp_path / "state"

    ancestry_path = missing_out / "alice.ancestry.manifest.json"
    relate_path = missing_out / "family.relate.manifest.json"
    ancestry_raw = json.dumps(_manifest(_retired_for("ancestry admixture"))).encode(
        "utf-8"
    )
    relate_raw = json.dumps(_manifest(_retired_for("ancestry relate"))).encode("utf-8")
    orig_ancestry_sha = hashlib.sha256(ancestry_raw).hexdigest()
    orig_relate_sha = hashlib.sha256(relate_raw).hexdigest()

    cohort_file = cohort_dir / "family.cohort.json"
    cohort_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {
                            "path": str(ancestry_path),
                            "sha256": orig_ancestry_sha,
                        },
                    },
                    {
                        "id": "p2",
                        "ancestry": {"path": str(ancestry_path), "sha256": "0" * 64},
                    },
                ],
                "relatedness": {
                    "result": {"path": str(relate_path), "sha256": orig_relate_sha}
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {
            "mygenomes_library": str(cohort_dir),
            "output_directory": str(missing_out),
        },
    )

    # Pass 1: cohort_dir is migrated while output_directory is still missing.
    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    assert first.rewritten == 0
    assert str(missing_out) in first.missing_roots

    # Later, output_directory appears with the retired-command manifests.
    missing_out.mkdir(parents=True)
    ancestry_path.write_bytes(ancestry_raw)
    relate_path.write_bytes(relate_raw)

    # Pass 2: output_directory is migrated and cohort_dir is automatically rescanned.
    second = ensure_migrated(state_dir=state_dir)
    assert second is not None
    assert second.rewritten == 3
    assert second.scanned == second.rewritten + second.unchanged + second.skipped

    new_ancestry_sha = hashlib.sha256(ancestry_path.read_bytes()).hexdigest()
    new_relate_sha = hashlib.sha256(relate_path.read_bytes()).hexdigest()
    repaired = json.loads(cohort_file.read_text(encoding="utf-8"))
    assert repaired["participants"][0]["ancestry"]["sha256"] == new_ancestry_sha
    assert repaired["participants"][1]["ancestry"]["sha256"] == "0" * 64
    assert repaired["relatedness"]["result"]["sha256"] == new_relate_sha


def test_2650_lock_free_fast_path_skips_lock_and_root_stat_when_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
) -> None:
    """When command-migration.json is already at MIGRATION_VERSION and
    configured roots are recorded, ensure_migrated() skips the exclusive lock
    and skips statting/scanning migrated roots, while still locking on absent,
    older, corrupt, or newly added roots."""
    lib = tmp_path / "mygenomes"
    outdir = tmp_path / "out"
    lib.mkdir()
    outdir.mkdir()
    state_dir = tmp_path / "state"

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(lib), "output_directory": str(outdir)},
    )

    # First run migrates and writes the current marker.
    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    marker = state_dir / MARKER_FILENAME
    assert marker.is_file()

    # Hold the exclusive migration lock from another process.
    holder, _ = _spawn_workers
    holder.ensure_alive()
    completed = False
    try:
        holder.send_task("hold_lock", str(state_dir))
        assert holder.recv(timeout=10) == "acquired", (
            "lock holder did not acquire migration lock"
        )
        try:
            # Fast path: must return None immediately without waiting on the lock or
            # statting/walking the already-migrated roots.
            real_stat = Path.stat

            def _forbid_root_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
                if self in (lib, outdir):
                    raise AssertionError(f"fast path unexpectedly statted {self}")
                return real_stat(self, *args, **kwargs)

            def _forbid_walk(*args: Any, **kwargs: Any) -> Any:
                raise AssertionError("fast path unexpectedly walked roots")

            with monkeypatch.context() as mp:
                mp.setattr(Path, "stat", _forbid_root_stat)
                mp.setattr(os, "walk", _forbid_walk)
                caplog.clear()
                with caplog.at_level(logging.WARNING):
                    assert (
                        ensure_migrated(state_dir=state_dir, lock_timeout=0.02) is None
                    )
            assert caplog.records == []

            # New unmigrated root must bypass the fast path and try to acquire the lock.
            new_root = tmp_path / "new_allowed"
            new_root.mkdir()
            (new_root / "old.manifest.json").write_text(
                json.dumps(_manifest(_retired_for("health hla"))), encoding="utf-8"
            )
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                assert (
                    ensure_migrated(
                        extra_roots=[new_root], state_dir=state_dir, lock_timeout=0.02
                    )
                    is None
                )
            assert any(
                "another migration is still running" in r.message
                for r in caplog.records
            )

            # Older marker version must also acquire the lock.
            marker_doc = json.loads(marker.read_text(encoding="utf-8"))
            saved_doc = dict(marker_doc)
            marker_doc["version"] = 1
            marker.write_text(json.dumps(marker_doc), encoding="utf-8")
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                assert ensure_migrated(state_dir=state_dir, lock_timeout=0.02) is None
            assert any(
                "another migration is still running" in r.message
                for r in caplog.records
            )

            # Corrupt marker must also acquire the lock.
            marker.write_text("{corrupt", encoding="utf-8")
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                assert ensure_migrated(state_dir=state_dir, lock_timeout=0.02) is None
            assert any(
                "another migration is still running" in r.message
                for r in caplog.records
            )

            # Restore valid marker before releasing lock so new_root migrates next.
            marker.write_text(json.dumps(saved_doc), encoding="utf-8")
        finally:
            holder.send("release")
            assert holder.recv(timeout=10) == ("ok", None)
            completed = True
    finally:
        if not completed:
            holder.discard()

    # Once unlocked, the new root migrates atomically.
    migrated = ensure_migrated(extra_roots=[new_root], state_dir=state_dir)
    assert migrated is not None
    assert migrated.rewritten == 1
    assert (
        json.loads((new_root / "old.manifest.json").read_text(encoding="utf-8"))[
            "command"
        ]
        == "health hla"
    )


def test_2650_lock_free_fast_path_invalidates_on_retargeted_symlink_and_cwd_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retargeting a symlinked root or changing cwd for a relative root
    invalidates the lock-free fast path so retired records in the new target
    are migrated cleanly."""
    state_dir = tmp_path / "state"
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )

    # Case 1: retargeting a symlinked root (current -> library-A to library-B).
    lib_a = tmp_path / "library-A"
    lib_b = tmp_path / "library-B"
    lib_a.mkdir()
    lib_b.mkdir()
    (lib_a / "a.manifest.json").write_text(
        json.dumps(_manifest(_retired_for("health hla"))), encoding="utf-8"
    )
    (lib_b / "b.manifest.json").write_text(
        json.dumps(_manifest(_retired_for("health smn"))), encoding="utf-8"
    )
    current_link = tmp_path / "current"
    try:
        current_link.symlink_to(lib_a, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(current_link)},
    )

    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    assert first.rewritten == 1
    assert (
        json.loads((lib_a / "a.manifest.json").read_text(encoding="utf-8"))["command"]
        == "health hla"
    )
    # Still pointing at library-A -> fast path succeeds without re-migrating.
    assert ensure_migrated(state_dir=state_dir) is None

    # Retarget current -> library-B -> must invalidate fast path and migrate B.
    current_link.unlink()
    current_link.symlink_to(lib_b, target_is_directory=True)
    second = ensure_migrated(state_dir=state_dir)
    assert second is not None
    assert second.rewritten == 1
    assert (
        json.loads((lib_b / "b.manifest.json").read_text(encoding="utf-8"))["command"]
        == "health smn"
    )
    assert ensure_migrated(state_dir=state_dir) is None

    # Case 2: relative root ("out") across working-directory changes.
    dir_a = tmp_path / "cwd-a"
    dir_b = tmp_path / "cwd-b"
    (dir_a / "out").mkdir(parents=True)
    (dir_b / "out").mkdir(parents=True)
    (dir_a / "out" / "first.manifest.json").write_text(
        json.dumps(_manifest(_retired_for("health hla"))), encoding="utf-8"
    )
    (dir_b / "out" / "second.manifest.json").write_text(
        json.dumps(_manifest(_retired_for("health smn"))), encoding="utf-8"
    )
    state_rel = tmp_path / "state-rel"
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"output_directory": "out"},
    )

    monkeypatch.chdir(dir_a)
    rel_first = ensure_migrated(state_dir=state_rel)
    assert rel_first is not None
    assert rel_first.rewritten == 1
    assert ensure_migrated(state_dir=state_rel) is None

    monkeypatch.chdir(dir_b)
    rel_second = ensure_migrated(state_dir=state_rel)
    assert rel_second is not None
    assert rel_second.rewritten == 1
    assert (
        json.loads(
            (dir_b / "out" / "second.manifest.json").read_text(encoding="utf-8")
        )["command"]
        == "health smn"
    )
    assert ensure_migrated(state_dir=state_rel) is None


def test_2650_lock_free_fast_path_waits_for_active_rewrite_pass_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _spawn_workers: tuple[_SpawnWorker, _SpawnWorker],
) -> None:
    """An active rewrite pass (even rewriting a previously recorded root's
    sample workspace, which creates no digest journal) publishes a recoverable
    in-progress marker so concurrent startups cannot bypass it."""
    import threading

    lib = tmp_path / "mygenomes"
    entry = lib / "alice"
    entry.mkdir(parents=True)
    state_dir = tmp_path / "state"
    workspace_dir = tmp_path / "workspace"
    config_path = tmp_path / "config.toml"
    _write_config(config_path, lib)

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: workspace_dir,
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(lib)},
    )

    # First run marks lib as already migrated.
    initial = ensure_migrated(state_dir=state_dir)
    assert initial is not None
    assert ensure_migrated(state_dir=state_dir) is None

    # Place a retired sample workspace inside the already-recorded root.
    retired_cmd = _retired_for("health hla")
    sample_ws = entry / "wgsextract.sample.toml"
    sample_ws.write_text(
        'schema = "wgsextract.sample/1"\n\n'
        '[outputs."alice.manifest.json"]\n'
        f'command = "{retired_cmd}"\n'
        'status = "ok"\n'
        'at = "2026-12-01T00:00:00+00:00"\n',
        encoding="utf-8",
    )

    writer, _ = _spawn_workers
    writer.ensure_alive()
    completed = False
    try:
        writer.send_task(
            "paused_rewrite",
            (str(config_path), str(workspace_dir), str(state_dir), str(lib)),
        )
        assert writer.recv(timeout=15) == "paused", (
            "writer did not pause inside workspace rewrite"
        )
        released = False

        def _release_writer() -> None:
            nonlocal released
            if not released:
                released = True
                writer.send("release")

        try:
            assert (state_dir / IN_PROGRESS_FILENAME).is_file()
            assert not (state_dir / DIGEST_JOURNAL_FILENAME).exists()

            # Concurrent startup with a short timeout must NOT bypass via fast path.
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                assert ensure_migrated(state_dir=state_dir, lock_timeout=0.02) is None
            assert any(
                "another migration is still running" in r.message
                for r in caplog.records
            )

            # A concurrent startup that waits until the writer finishes enters the
            # migration lock and sees the rewritten sample workspace when it returns.
            from wgsextract_cli.core import file_lock

            waiter_entered_lock = threading.Event()
            real_exclusive_lock = file_lock.exclusive_lock
            marker_lock_target = state_dir.resolve() / MARKER_FILENAME

            @contextlib.contextmanager
            def _tracking_lock(path: Any, *args: Any, **kwargs: Any) -> Any:
                if Path(path) == marker_lock_target:
                    waiter_entered_lock.set()
                with real_exclusive_lock(path, *args, **kwargs):
                    yield

            observed_after_wait: list[str] = []

            def _waiter() -> None:
                ensure_migrated(state_dir=state_dir, lock_timeout=15.0)
                observed_after_wait.append(sample_ws.read_text(encoding="utf-8"))

            with monkeypatch.context() as mp:
                mp.setattr(file_lock, "exclusive_lock", _tracking_lock)
                thread = threading.Thread(target=_waiter)
                thread.start()
                assert waiter_entered_lock.wait(timeout=10), (
                    "waiter bypassed migration lock"
                )
                _release_writer()
                thread.join(timeout=15)
                assert not thread.is_alive()
        finally:
            _release_writer()
            writer_outcome = writer.recv(timeout=15)
            completed = True
    finally:
        if not completed:
            writer.discard()

    assert writer_outcome == ("ok", 1)
    assert len(observed_after_wait) == 1
    assert 'command = "health hla"' in observed_after_wait[0]
    assert not (state_dir / IN_PROGRESS_FILENAME).exists()

    # Recovery: a leftover in-progress marker from a crashed pass forces the
    # next automatic startup to re-scan the interrupted root and clear it.
    bob_ws = lib / "bob" / "wgsextract.sample.toml"
    bob_ws.parent.mkdir(parents=True)
    bob_ws.write_text(
        'schema = "wgsextract.sample/1"\n\n'
        '[outputs."bob.manifest.json"]\n'
        f'command = "{retired_cmd}"\n'
        'status = "ok"\n'
        'at = "2026-12-01T00:00:00+00:00"\n',
        encoding="utf-8",
    )
    (state_dir / IN_PROGRESS_FILENAME).write_text(
        json.dumps(
            {
                "schema": "wgsextract.command-migration/1",
                "version": 9,
                "roots": [str(lib.resolve())],
            }
        ),
        encoding="utf-8",
    )
    recovered = ensure_migrated(state_dir=state_dir)
    assert recovered is not None
    assert recovered.rewritten == 1
    assert 'command = "health hla"' in bob_ws.read_text(encoding="utf-8")
    assert not (state_dir / IN_PROGRESS_FILENAME).exists()


def test_2673_lock_free_fast_path_invalidates_when_ordinary_root_or_ancestor_becomes_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replacing a previously ordinary migrated root (or its ordinary ancestor)
    with a symlink to an unmigrated directory invalidates the lock-free fast
    path and migrates the new destination."""
    state_dir = tmp_path / "state"
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )

    # Case 1: ordinary migrated root replaced with a symlink to an unmigrated folder.
    lib = tmp_path / "library"
    lib_old = tmp_path / "library-old"
    lib_new = tmp_path / "library-new"
    lib.mkdir()
    lib_new.mkdir()
    (lib_new / "new.manifest.json").write_text(
        json.dumps(_manifest(_retired_for("health hla"))), encoding="utf-8"
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(lib)},
    )
    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    assert ensure_migrated(state_dir=state_dir) is None

    lib.rename(lib_old)
    try:
        lib.symlink_to(lib_new, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    second = ensure_migrated(state_dir=state_dir)
    assert second is not None
    assert second.rewritten == 1
    assert (
        json.loads((lib_new / "new.manifest.json").read_text(encoding="utf-8"))[
            "command"
        ]
        == "health hla"
    )
    assert ensure_migrated(state_dir=state_dir) is None

    # Case 2: ordinary ancestor of a migrated root replaced with a symlink.
    parent = tmp_path / "parent"
    parent_old = tmp_path / "parent-old"
    parent_new = tmp_path / "parent-new"
    out_dir = parent / "out"
    out_dir.mkdir(parents=True)
    (parent_new / "out").mkdir(parents=True)
    (parent_new / "out" / "anc.manifest.json").write_text(
        json.dumps(_manifest(_retired_for("health smn"))), encoding="utf-8"
    )
    state_anc = tmp_path / "state-anc"
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"output_directory": str(out_dir)},
    )
    anc_first = ensure_migrated(state_dir=state_anc)
    assert anc_first is not None
    assert ensure_migrated(state_dir=state_anc) is None

    parent.rename(parent_old)
    parent.symlink_to(parent_new, target_is_directory=True)

    anc_second = ensure_migrated(state_dir=state_anc)
    assert anc_second is not None
    assert anc_second.rewritten == 1
    assert (
        json.loads(
            (parent_new / "out" / "anc.manifest.json").read_text(encoding="utf-8")
        )["command"]
        == "health smn"
    )
    assert ensure_migrated(state_dir=state_anc) is None
