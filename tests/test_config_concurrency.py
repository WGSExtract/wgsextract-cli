"""Issue #1230: concurrent saves of config.toml keep every change."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import tomllib

from wgsextract_cli.core import config
from wgsextract_cli.core.file_lock import shared_file_lock
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def temp_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "get_config_path", lambda: config_path)
    saved = dict(config.settings)
    yield config_path
    config.settings.clear()
    config.settings.update(saved)


# Stands in for the app saving config.toml at the same moment: it reads the
# file under the shared lock, then writes its change once the parent releases it.
_APP_SAVE = """
import sys
from pathlib import Path
from wgsextract_cli.core.file_lock import shared_file_lock
with shared_file_lock(Path(sys.argv[1])) as target:
    text = target.read_text(encoding="utf-8")
    print("holding", flush=True)
    sys.stdin.readline()
    target.write_text(text + 'app_setting = "kept"\\n', encoding="utf-8")
"""


def _lock_record(pid: int) -> str:
    return json.dumps({"pid": pid, "host": socket.gethostname(), "token": "test"})


def _start_app_save(path: Path) -> subprocess.Popen[str]:
    child = subprocess.Popen(
        [sys.executable, "-c", _APP_SAVE, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert child.stdout is not None and child.stdout.readline() == "holding\n"
    return child


@pytest.mark.parametrize("alias", [False, True])
def test_1230_concurrent_saves_keep_both_changes(
    temp_config, tmp_path, monkeypatch, alias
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
    child = _start_app_save(path)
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
                assert child.stdin is not None
                child.stdin.write("release\n")
                child.stdin.flush()
            raise

    monkeypatch.setattr(os, "open", release_child_once_save_contends)
    try:
        config.save_config({"reference_library": "/ref"})
        assert child.wait(10) == 0
    finally:
        if child.stdin is not None:
            child.stdin.close()
        if child.poll() is None:
            child.kill()
            child.wait()
    assert contended.is_set()
    assert tomllib.loads(temp_config.read_text(encoding="utf-8")) == {
        "output_directory": "/out",
        "reference_library": "/ref",
        "app_setting": "kept",
    }


def test_1230_a_crashed_savers_lock_does_not_block_saves(temp_config):
    # Issue #1230: a save interrupted by a crash leaves its lock behind.
    dead = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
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


def test_1230_a_lock_still_being_written_is_not_taken(temp_config):
    temp_config.with_name(".config.toml.lock").write_text("", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="Timed out waiting"):
        with shared_file_lock(temp_config, timeout=0.2):
            pytest.fail("took a lock its maker is still writing")


def test_1230_a_save_that_cannot_get_the_lock_fails_loudly(temp_config):
    # Issue #1230: a save must fail rather than overwrite a concurrent one.
    temp_config.write_text('output_directory = "/out"\n', encoding="utf-8")
    child = _start_app_save(temp_config)
    # However long the save has taken, its owner is alive: never overtake it.
    hour_ago = time.time() - 3600
    os.utime(temp_config.with_name(".config.toml.lock"), (hour_ago, hour_ago))
    try:
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock(temp_config, timeout=0.2):
                pytest.fail("took a lock another save holds")
    finally:
        if child.stdin is not None:
            child.stdin.close()
        child.kill()
        child.wait()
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
    temp_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two threads racing on save_config synchronize at lock creation and keep
    both top-level and nested-table updates on disk and in settings."""
    temp_config.write_text('output_directory = "/out"\n', encoding="utf-8")
    lock_path = temp_config.resolve().with_name(".config.toml.lock")
    barrier = threading.Barrier(2, timeout=5)
    synced_threads: set[int] = set()
    synced_lock = threading.Lock()
    real_open = os.open

    def sync_first_lock_attempt(
        target_path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        **kwargs: Any,
    ) -> int:
        if Path(target_path) == lock_path and (flags & os.O_EXCL):
            tid = threading.get_ident()
            wait_now = False
            with synced_lock:
                if tid not in synced_threads:
                    synced_threads.add(tid)
                    wait_now = True
            if wait_now:
                barrier.wait()
        return real_open(target_path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", sync_first_lock_attempt)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            config.save_config, {"cpu_threads": 4, "server": {"port": 9001}}
        )
        second = pool.submit(
            config.save_config, {"memory_limit": "8G", "server": {"host": "127.0.0.1"}}
        )
        first.result(timeout=10)
        second.result(timeout=10)

    expected = {
        "output_directory": "/out",
        "cpu_threads": 4,
        "memory_limit": "8G",
        "server": {"port": 9001, "host": "127.0.0.1"},
    }
    assert tomllib.loads(temp_config.read_text(encoding="utf-8")) == expected
    assert dict(config.settings) == expected
    assert not lock_path.exists()


def test_2294_save_config_refuses_stale_publish_after_lock_takeover(
    temp_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save_config whose lock is deleted and taken over before os.replace
    refuses to publish, cleans up its staged copy, and leaves the replacement
    writer's lock and committed update intact."""
    temp_config.write_text('output_directory = "/out"\n', encoding="utf-8")
    lock_path = temp_config.resolve().with_name(".config.toml.lock")

    a_staged = threading.Event()
    release_a = threading.Event()
    b_holding = threading.Event()
    release_b = threading.Event()
    real_fsync = os.fsync
    a_tid: list[int] = []
    b_tid: list[int] = []

    def orchestrate_fsync(fd: int) -> None:
        real_fsync(fd)
        tid = threading.get_ident()
        if a_tid and tid == a_tid[0]:
            a_staged.set()
            assert release_a.wait(5)
        elif b_tid and tid == b_tid[0]:
            b_holding.set()
            assert release_b.wait(5)

    monkeypatch.setattr(os, "fsync", orchestrate_fsync)

    a_error: list[BaseException] = []

    def run_a() -> None:
        a_tid.append(threading.get_ident())
        try:
            config.save_config({"cpu_threads": 4})
        except BaseException as error:  # noqa: BLE001 - asserted below
            a_error.append(error)

    def run_b() -> None:
        b_tid.append(threading.get_ident())
        config.save_config({"memory_limit": "8G"})

    thread_a = threading.Thread(target=run_a)
    thread_b = threading.Thread(target=run_b)
    try:
        thread_a.start()
        assert a_staged.wait(5)

        # Simulate the lock being deleted out of band and acquired by writer B.
        lock_path.unlink()
        thread_b.start()
        assert b_holding.wait(5)

        # Writer A resumes while writer B holds the lock: A must refuse to publish
        # and must not unlink B's live lock.
        release_a.set()
        thread_a.join(5)
        assert not thread_a.is_alive()
        assert len(a_error) == 1
        assert isinstance(a_error[0], WGSExtractError)
        assert "Lost the lock" in str(a_error[0])
        assert lock_path.exists()

        # Writer B finishes cleanly and commits its update without interference.
        release_b.set()
        thread_b.join(5)
        assert not thread_b.is_alive()
    finally:
        release_a.set()
        release_b.set()
        if thread_a.is_alive():
            thread_a.join(5)
        if thread_b.is_alive():
            thread_b.join(5)

    assert tomllib.loads(temp_config.read_text(encoding="utf-8")) == {
        "output_directory": "/out",
        "memory_limit": "8G",
    }
    assert sorted(p.name for p in temp_config.parent.iterdir()) == ["config.toml"]


def test_2294_save_config_racing_select_process_config_never_publishes_stale_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If another thread switches the process config after save_config commits
    config_a.toml and releases its lock, save_config's reload never reverts
    the selected path or publishes config_a's settings over config_b."""
    config_a = tmp_path / "config_a.toml"
    config_b = tmp_path / "config_b.toml"
    config_a.write_text('output_directory = "/a"\n', encoding="utf-8")
    config_b.write_text(
        'output_directory = "/b"\nmemory_limit = "16G"\n', encoding="utf-8"
    )
    previous_path = config.get_config_path()
    previous_settings = dict(config.settings)
    lock_a = config_a.resolve().with_name(".config_a.toml.lock")

    unlocked = threading.Event()
    switched = threading.Event()
    real_unlink = Path.unlink

    def pause_after_unlock(self: Path, missing_ok: bool = False) -> None:
        real_unlink(self, missing_ok=missing_ok)
        if self == lock_a and not unlocked.is_set():
            unlocked.set()
            assert switched.wait(5)

    try:
        config.select_process_config(config_a)
        monkeypatch.setattr(Path, "unlink", pause_after_unlock)

        errors: list[BaseException] = []

        def save_a() -> None:
            try:
                config.save_config({"cpu_threads": 4})
            except BaseException as error:  # noqa: BLE001 - asserted below
                errors.append(error)

        worker = threading.Thread(target=save_a)
        worker.start()
        assert unlocked.wait(5)

        config.select_process_config(config_b)
        switched.set()
        worker.join(5)
        assert not worker.is_alive()
        assert not errors

        assert config.get_config_path() == config_b.resolve()
        assert dict(config.settings) == {
            "output_directory": "/b",
            "memory_limit": "16G",
        }
        assert tomllib.loads(config_a.read_text(encoding="utf-8")) == {
            "output_directory": "/a",
            "cpu_threads": 4,
        }
    finally:
        monkeypatch.undo()
        config.select_process_config(previous_path)
        config.settings.clear()
        config.settings.update(previous_settings)
