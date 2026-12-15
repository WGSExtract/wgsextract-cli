"""Issue #1230: concurrent saves of config.toml keep every change."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import tomllib

from wgsextract_cli.core import config, file_lock
from wgsextract_cli.core.file_lock import shared_file_lock
from wgsextract_cli.core.utils import WGSExtractError


class _FastFileLockTime:
    """Module proxy for ``file_lock.time`` that advances its monotonic clock on
    ``sleep`` without wall-clock delays in deterministic timeout tests."""

    def __init__(self) -> None:
        self._now = time.monotonic()

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += max(0.0, float(seconds))

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)


def _use_fast_lock_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_lock, "time", _FastFileLockTime())


@pytest.fixture
def temp_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "get_config_path", lambda: config_path)
    saved = dict(config.settings)
    yield config_path
    config.settings.clear()
    config.settings.update(saved)


# Persistent peer process standing in for the app saving config.toml from a
# separate OS PID: for each request it acquires the shared lock, reads the file,
# signals "holding", then either appends its setting ("write") or releases
# without writing ("abort") before signalling "done".
_APP_SAVE_WORKER = """
import json
import sys
from pathlib import Path
from wgsextract_cli.core.file_lock import shared_file_lock

for raw in sys.stdin:
    line = raw.strip()
    if not line or line == "quit":
        break
    path = Path(json.loads(line)["path"])
    with shared_file_lock(path) as target:
        text = target.read_text(encoding="utf-8")
        print("holding", flush=True)
        action = sys.stdin.readline().strip()
        if action == "write":
            target.write_text(text + 'app_setting = "kept"\\n', encoding="utf-8")
    print("done", flush=True)
"""


class _AppSaveWorker:
    def __init__(self) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, "-c", _APP_SAVE_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self._holding = False
        self._released = False

    def hold(self, path: Path) -> None:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        assert self._proc.poll() is None
        self._proc.stdin.write(json.dumps({"path": str(path)}) + "\n")
        self._proc.stdin.flush()
        assert self._proc.stdout.readline() == "holding\n"
        self._holding = True
        self._released = False

    def trigger_release(self, *, write: bool) -> None:
        assert self._proc.stdin is not None
        self._released = True
        self._proc.stdin.write("write\n" if write else "abort\n")
        self._proc.stdin.flush()

    def finish(self) -> None:
        if not self._holding:
            return
        assert self._proc.stdout is not None
        self._holding = False
        self._released = False
        assert self._proc.stdout.readline() == "done\n"

    def ensure_released(self) -> None:
        if self._holding and self._proc.poll() is None:
            if not self._released:
                self.trigger_release(write=False)
            self.finish()

    def close(self) -> None:
        try:
            if self._proc.poll() is None:
                try:
                    self.ensure_released()
                    if self._proc.stdin is not None and not self._proc.stdin.closed:
                        self._proc.stdin.write("quit\n")
                        self._proc.stdin.flush()
                        self._proc.stdin.close()
                    self._proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError, AssertionError):
                    self._proc.kill()
                    self._proc.wait()
        finally:
            for stream in (self._proc.stdin, self._proc.stdout):
                if stream is not None and not stream.closed:
                    stream.close()


@pytest.fixture(scope="module")
def app_save_worker():
    worker = _AppSaveWorker()
    try:
        yield worker
    finally:
        worker.close()


def _lock_record(pid: int) -> str:
    return json.dumps({"pid": pid, "host": socket.gethostname(), "token": "test"})


@pytest.mark.parametrize("alias", [False, True])
def test_1230_concurrent_saves_keep_both_changes(
    temp_config, tmp_path, monkeypatch, alias, app_save_worker
):
    # Issue #1230: the app and a command saving config.toml at once each read
    # it, and the later write silently dropped the other's change.
    temp_config.write_text('output_directory = "/out"\n', encoding="utf-8")
    path = temp_config
    if alias:
        link = tmp_path / "alias"
        try:
            link.symlink_to(tmp_path, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"symlinks unavailable: {error}")
        path = link / "config.toml"
    lock_path = temp_config.resolve().with_name(".config.toml.lock")
    app_save_worker.hold(path)
    contended = threading.Event()
    real_open = os.open

    def release_child_once_save_contends(
        target_path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        **kwargs: Any,
    ) -> int:
        try:
            return real_open(target_path, flags, mode, **kwargs)
        except FileExistsError:
            if Path(target_path) == lock_path and not contended.is_set():
                contended.set()
                app_save_worker.trigger_release(write=True)
            raise

    monkeypatch.setattr(os, "open", release_child_once_save_contends)
    try:
        config.save_config({"reference_library": "/ref"})
        if contended.is_set():
            app_save_worker.finish()
    finally:
        app_save_worker.ensure_released()
    assert contended.is_set()
    assert tomllib.loads(temp_config.read_text(encoding="utf-8")) == {
        "output_directory": "/out",
        "reference_library": "/ref",
        "app_setting": "kept",
    }


def test_1230_a_crashed_savers_lock_does_not_block_saves(temp_config):
    # Issue #1230: a save interrupted by a crash leaves its lock behind.
    dead = subprocess.run(
        [sys.executable, "-S", "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    lock = temp_config.with_name(".config.toml.lock")
    lock.write_text(_lock_record(int(dead.stdout)), encoding="utf-8")
    config.save_config({"reference_library": "/ref"})
    assert tomllib.loads(temp_config.read_text(encoding="utf-8")) == {
        "reference_library": "/ref"
    }
    assert not lock.exists()


@pytest.mark.parametrize(
    "left",
    [
        # By this process, when removing it failed (Windows refused).
        _lock_record(os.getpid()),
        # Empty: its save crashed before writing who owned it.
        "",
    ],
    ids=["release-failed", "never-written"],
)
def test_1230_an_abandoned_lock_does_not_block_saves(temp_config, left):
    # Issue #1230: such a lock named this live process, or none, so every
    # later save timed out until it was deleted by hand.
    lock = temp_config.with_name(".config.toml.lock")
    lock.write_text(left, encoding="utf-8")
    if not left:
        minute_ago = time.time() - 60
        os.utime(lock, (minute_ago, minute_ago))
    with shared_file_lock(temp_config, timeout=5) as target:
        target.write_text("saved\n", encoding="utf-8")
    assert temp_config.read_text(encoding="utf-8") == "saved\n"
    assert not lock.exists()


def test_1230_a_lock_windows_would_not_let_its_maker_check_does_not_block(
    temp_config, monkeypatch
):
    # Issue #1230: a sharing error (an antivirus scan, say) on reading back a
    # new lock left it held by its maker, so that save and later ones timed out.
    monkeypatch.setattr(sys, "platform", "win32")
    lock = temp_config.with_name(".config.toml.lock")
    read_bytes = Path.read_bytes
    refused: list[Path] = []

    def refuse_first_read(self: Path) -> bytes:
        if self == lock and not refused:
            refused.append(self)
            raise PermissionError(13, "sharing violation", str(self))
        return read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", refuse_first_read)
    with shared_file_lock(temp_config, timeout=5) as target:
        target.write_text("saved\n", encoding="utf-8")
    assert refused
    assert temp_config.read_text(encoding="utf-8") == "saved\n"
    assert not lock.exists()


def test_1230_a_lock_still_being_written_is_not_taken(temp_config, monkeypatch):
    _use_fast_lock_clock(monkeypatch)
    temp_config.with_name(".config.toml.lock").write_text("", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="Timed out waiting"):
        with shared_file_lock(temp_config, timeout=0.2):
            pytest.fail("took a lock its maker is still writing")


def test_1230_a_save_that_cannot_get_the_lock_fails_loudly(
    temp_config, monkeypatch, app_save_worker
):
    # Issue #1230: a save must fail rather than overwrite a concurrent one.
    temp_config.write_text('output_directory = "/out"\n', encoding="utf-8")
    app_save_worker.hold(temp_config)
    # However long the save has taken, its owner is alive: never overtake it.
    hour_ago = time.time() - 3600
    os.utime(temp_config.with_name(".config.toml.lock"), (hour_ago, hour_ago))
    _use_fast_lock_clock(monkeypatch)
    try:
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock(temp_config, timeout=0.2):
                pytest.fail("took a lock another save holds")
    finally:
        app_save_worker.ensure_released()
    assert temp_config.read_text(encoding="utf-8") == 'output_directory = "/out"\n'


def test_1713_save_config_expands_paths_but_preserves_literal_settings(tmp_path):
    path = tmp_path / "config.toml"
    with config.scoped_config(path):
        config.save_config(
            {
                "output_directory": "~/results",
                "y_tree": "~/tree-id",
                "report_gene_list": Path("~/gene-list.bed"),
            }
        )
        expected = {
            "output_directory": str(Path.home() / "results"),
            "y_tree": "~/tree-id",
            "report_gene_list": str(Path.home() / "gene-list.bed"),
        }
        assert config.load_config() == expected
        assert tomllib.loads(path.read_text(encoding="utf-8")) == expected


def test_2294_concurrent_save_config_threads_preserve_nested_table_updates(
    tmp_path: Path,
) -> None:
    """Exhaustively interleave three concurrent save_config writers across
    lock acquisition, staging, unlock, and reload: every schedule keeps all
    top-level and nested-table updates on disk and in settings."""
    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )

    previous_path = config.get_config_path()
    saved_settings = dict(config.settings)
    run_index = 0

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        run_dir = tmp_path / f"merge-{run_index}"
        run_dir.mkdir()
        config_path = run_dir / "config.toml"
        config_path.write_text('output_directory = "/out"\n', encoding="utf-8")
        lock_path = config_path.resolve().with_name(".config.toml.lock")

        real_fsync = os.fsync
        real_unlink = Path.unlink
        real_sleep = time.sleep
        staged: set[str] = set()
        unlocked: set[str] = set()

        def hooked_fsync(fd: int) -> None:
            real_fsync(fd)
            op = scheduler.current_op()
            if op == "a" and op not in staged:
                staged.add(op)
                scheduler.hold("a:before_replace")

        def hooked_unlink(self: Path, missing_ok: bool = False) -> None:
            real_unlink(self, missing_ok=missing_ok)
            op = scheduler.current_op()
            if op is not None and self == lock_path:
                scheduler.unblock()
                if op == "b" and op not in unlocked:
                    unlocked.add(op)
                    scheduler.hold("b:after_unlock")

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        config.select_process_config(config_path)
        patch = pytest.MonkeyPatch()
        patch.setattr(os, "fsync", hooked_fsync)
        patch.setattr(Path, "unlink", hooked_unlink)
        patch.setattr(time, "sleep", hooked_sleep)

        def cleanup() -> None:
            patch.undo()
            config.select_process_config(previous_path)
            config.settings.clear()
            config.settings.update(saved_settings)

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            expected = {
                "output_directory": "/out",
                "cpu_threads": 4,
                "memory_limit": "8G",
                "keep_awake": True,
                "storage": {"working_copies": "always", "working_copy_idle_hours": 12},
            }
            assert tomllib.loads(config_path.read_text(encoding="utf-8")) == expected
            assert dict(config.settings) == expected
            assert sorted(p.name for p in run_dir.iterdir()) == ["config.toml"]

        return ScenarioSpec(
            operations={
                "a": lambda: config.save_config(
                    {"cpu_threads": 4, "storage": {"working_copies": "always"}}
                ),
                "b": lambda: config.save_config(
                    {"memory_limit": "8G", "storage": {"working_copy_idle_hours": 12}}
                ),
                "c": lambda: config.save_config({"keep_awake": True}),
            },
            check=check,
            cleanup=cleanup,
        )

    explored = explore_schedules(scenario, max_schedules=150)
    assert explored >= 20


def test_2294_save_config_refuses_stale_publish_after_lock_takeover(
    tmp_path: Path,
) -> None:
    """Exhaustively interleave two save_config writers and an out-of-band lock
    deletion: every writer whose lock is taken over before os.replace refuses
    to publish, cleans up its staged file, and never clobbers committed
    updates."""
    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )

    previous_path = config.get_config_path()
    saved_settings = dict(config.settings)
    run_index = 0
    saw_refusal = False

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        run_dir = tmp_path / f"takeover-{run_index}"
        run_dir.mkdir()
        config_path = run_dir / "config.toml"
        config_path.write_text('output_directory = "/out"\n', encoding="utf-8")
        lock_path = config_path.resolve().with_name(".config.toml.lock")

        real_fsync = os.fsync
        real_unlink = Path.unlink
        real_sleep = time.sleep
        staged: set[str] = set()

        def hooked_fsync(fd: int) -> None:
            real_fsync(fd)
            op = scheduler.current_op()
            if op in ("a", "b") and op not in staged:
                staged.add(op)
                scheduler.hold(f"{op}:staged")

        def hooked_unlink(self: Path, missing_ok: bool = False) -> None:
            real_unlink(self, missing_ok=missing_ok)
            if scheduler.is_tracked() and self == lock_path:
                scheduler.unblock()

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        config.select_process_config(config_path)
        patch = pytest.MonkeyPatch()
        patch.setattr(os, "fsync", hooked_fsync)
        patch.setattr(Path, "unlink", hooked_unlink)
        patch.setattr(time, "sleep", hooked_sleep)

        def delete_lock() -> None:
            lock_path.unlink(missing_ok=True)
            scheduler.unblock()

        def cleanup() -> None:
            patch.undo()
            config.select_process_config(previous_path)
            config.settings.clear()
            config.settings.update(saved_settings)

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            nonlocal saw_refusal
            assert outcomes["intruder"].status == "returned"
            on_disk = tomllib.loads(config_path.read_text(encoding="utf-8"))
            expected: dict[str, object] = {"output_directory": "/out"}
            for name, key, expected_value in (
                ("a", "cpu_threads", 4),
                ("b", "memory_limit", "8G"),
            ):
                out = outcomes[name]
                if out.status == "raised":
                    assert isinstance(out.error, WGSExtractError)
                    assert "Lost the lock" in str(out.error)
                    saw_refusal = True
                else:
                    expected[key] = expected_value
            # Exact equality proves both that every succeeded write persisted
            # and that refused writers' updates are absent from disk.
            assert on_disk == expected
            assert sorted(p.name for p in run_dir.iterdir()) == ["config.toml"]

        return ScenarioSpec(
            operations={
                "a": lambda: config.save_config({"cpu_threads": 4}),
                "b": lambda: config.save_config({"memory_limit": "8G"}),
                "intruder": delete_lock,
            },
            check=check,
            cleanup=cleanup,
        )

    explored = explore_schedules(scenario, max_schedules=200)
    assert explored >= 12
    assert saw_refusal


def test_2294_save_config_racing_select_process_config_never_publishes_stale_file(
    tmp_path: Path,
) -> None:
    """Exhaustively interleave two save_config writers and a concurrent
    select_process_config switch: across every ordering, the final selected
    path and loaded settings belong to config_b and no committed update is
    dropped."""
    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )

    previous_path = config.get_config_path()
    previous_settings = dict(config.settings)
    run_index = 0

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        run_dir = tmp_path / f"switch-{run_index}"
        run_dir.mkdir()
        config_a = run_dir / "config_a.toml"
        config_b = run_dir / "config_b.toml"
        config_a.write_text('output_directory = "/a"\n', encoding="utf-8")
        config_b.write_text(
            'output_directory = "/b"\nmemory_limit = "16G"\n', encoding="utf-8"
        )
        locks = {
            config_a.resolve().with_name(".config_a.toml.lock"),
            config_b.resolve().with_name(".config_b.toml.lock"),
        }

        real_unlink = Path.unlink
        real_sleep = time.sleep
        unlocked: set[str] = set()

        def hooked_unlink(self: Path, missing_ok: bool = False) -> None:
            real_unlink(self, missing_ok=missing_ok)
            op = scheduler.current_op()
            if op is not None and self in locks:
                scheduler.unblock()
                if op in ("save_1", "save_2") and op not in unlocked:
                    unlocked.add(op)
                    scheduler.hold(f"{op}:after_unlock")

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        config.select_process_config(config_a)
        patch = pytest.MonkeyPatch()
        patch.setattr(Path, "unlink", hooked_unlink)
        patch.setattr(time, "sleep", hooked_sleep)

        def cleanup() -> None:
            patch.undo()
            config.select_process_config(previous_path)
            config.settings.clear()
            config.settings.update(previous_settings)

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            data_a = tomllib.loads(config_a.read_text(encoding="utf-8"))
            data_b = tomllib.loads(config_b.read_text(encoding="utf-8"))
            assert data_a["output_directory"] == "/a"
            assert data_b["output_directory"] == "/b"
            assert config.get_config_path() == config_b.resolve()
            assert dict(config.settings) == data_b
            assert data_a.get("cpu_threads") == 4 or data_b.get("cpu_threads") == 4
            assert data_a.get("keep_awake") is True or data_b.get("keep_awake") is True
            assert sorted(p.name for p in run_dir.iterdir()) == [
                "config_a.toml",
                "config_b.toml",
            ]

        return ScenarioSpec(
            operations={
                "save_1": lambda: config.save_config({"cpu_threads": 4}),
                "save_2": lambda: config.save_config({"keep_awake": True}),
                "switch": lambda: config.select_process_config(config_b),
            },
            check=check,
            cleanup=cleanup,
        )

    explored = explore_schedules(scenario, max_schedules=200)
    assert explored >= 12
