"""The container runner against fake Docker executables."""

import io
import logging
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from wgsextract_cli.api import CancelToken
from wgsextract_cli.core import containers, stop
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.utils import WGSExtractError

from .fake_tools import FakeDocker, require_bare_name_fakes

# `run` blocks like a container whose worker pool waits on a killed worker;
# `events` reports an OOM kill once it is running; `kill` stops it. With
# exit-on-oom, `run` ends on its own after the OOM; kill-delay holds the
# seconds `kill` takes, and kill-calls lists the containers it was asked for.
FAKE_DOCKER = """#!/bin/sh
state="$(dirname "$0")"
check_pid() {
  case "$1" in ""|*[!0-9]*) exit 2;; esac
  [ "$1" -ge 2 ] 2>/dev/null && [ "$1" -le 2147483647 ] 2>/dev/null || exit 2
}
case "$1" in
  run)
    while [ "$1" != "--name" ]; do shift; done
    if [ -e "$state/stop-before-start" ]; then
      printf '%s\\n' "$2" > "$state/created"
    else
      printf '%s\\n' "$2" > "$state/running"
    fi
    printf '%s\\n' $$ > "$state/run.pid.tmp" && mv "$state/run.pid.tmp" "$state/run.pid"
    if [ -e "$state/exit-on-oom" ]; then
      while [ ! -e "$state/oom-reported" ]; do sleep 0.005; done
      exit 137
    fi
    exec sleep 60 ;;
  events)
    [ -e "$state/no-oom" ] && exec sleep 60
    if [ -e "$state/oom-on-shutdown" ]; then
      sleep 60 & sleep_pid=$!
      trap 'check_pid "$sleep_pid"; kill "$sleep_pid" 2>/dev/null || true; wait "$sleep_pid" 2>/dev/null || true; echo oom; exit 0' TERM
      touch "$state/events-ready"
      wait "$sleep_pid"
      exit 0
    fi
    while [ ! -e "$state/run.pid" ]; do sleep 0.005; done
    echo oom
    touch "$state/oom-reported"
    exec sleep 60 ;;
  kill)
    if [ -e "$state/exit-on-oom" ]; then
      # Start once the caller has reaped `run`, so kill-calls marks its OOM wait.
      pid="$(cat "$state/run.pid")"
      check_pid "$pid"
      while kill -0 "$pid" 2>/dev/null; do sleep 0.005; done
    fi
    printf '%s\\n' "$2" >> "$state/kill-calls"
    [ -e "$state/kill-delay" ] && sleep "$(cat "$state/kill-delay")"
    [ -e "$state/running" ] || exit 1
    [ "$2" = "$(cat "$state/running")" ] || exit 1
    mv "$state/running" "$state/killed"
    if [ ! -e "$state/no-oom" ] && [ ! -e "$state/oom-on-shutdown" ] && [ ! -e "$state/exit-on-oom" ]; then
      pid="$(cat "$state/run.pid")"
      check_pid "$pid"
      kill "$pid"
    fi ;;
  rm)
    [ "$2" = "-f" ] && [ "$3" = "$(cat "$state/created")" ] || exit 1
    if [ -e "$state/refuse-removal" ]; then
      echo "daemon refused removal" >&2
      exit 1
    fi
    mv "$state/created" "$state/removed" ;;
  *)
    printf 'unexpected docker subcommand: %s\\n' "$1" >&2
    exit 2 ;;
esac
"""


@pytest.fixture
def docker(tmp_path, monkeypatch):
    path = tmp_path / "docker"
    path.write_text(FAKE_DOCKER, encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setattr(containers, "get_tool_path", lambda _tool: str(path))
    return tmp_path


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_oom_kill_stops_a_hung_container_with_the_given_error(docker):
    started = time.monotonic()
    with pytest.raises(WGSExtractError, match="^out of memory$"):
        containers.run_container(
            "image", ["tool"], [str(docker)], oom_error="out of memory"
        )
    assert time.monotonic() - started < 30
    assert (docker / "killed").read_text(encoding="utf-8").startswith("wgsextract-")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_oom_error_waits_for_a_kill_slower_than_the_event_grace(docker, monkeypatch):
    # #796: the run exited on its own and `docker kill` outlasted the grace,
    # so the OOM was logged but the plain exit status was raised.
    monkeypatch.setattr(containers, "OOM_EVENT_GRACE", 0.5)
    (docker / "exit-on-oom").touch()
    release = docker / "release-kill"
    executable = docker / "docker"
    source = executable.read_text(encoding="utf-8")
    delay = '[ -e "$state/kill-delay" ] && sleep "$(cat "$state/kill-delay")"'
    assert source.count(delay) == 1
    executable.write_text(
        source.replace(
            delay, 'while [ ! -e "$state/release-kill" ]; do sleep 0.005; done'
        ),
        encoding="utf-8",
    )
    original_wait = threading.Event.wait
    caller = threading.current_thread()
    grace_results = []

    def wait(event, timeout=None):
        if (
            threading.current_thread() is caller
            and timeout == containers.OOM_EVENT_GRACE
        ):
            deadline = time.monotonic() + timeout
            result = original_wait(event, timeout)
            original_wait(threading.Event(), max(0, deadline - time.monotonic()))
            grace_results.append(result)
            release.touch()
            return result
        return original_wait(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", wait)
    try:
        with pytest.raises(WGSExtractError, match="^out of memory$"):
            containers.run_container(
                "image", ["tool"], [str(docker)], oom_error="out of memory"
            )
    finally:
        release.touch()
    assert grace_results == [True]
    assert (docker / "killed").read_text(encoding="utf-8").startswith("wgsextract-")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_oom_error_follows_a_log_handler_that_raises(docker, monkeypatch):
    # #796: the watcher logged the OOM before the block that marks it
    # handled, so a failing handler left the caller waiting forever.
    class RaisingHandler(logging.Handler):
        def emit(self, record):
            if "ran out of memory" in record.getMessage():
                raise RuntimeError("handler failed")

    thread_errors = []
    monkeypatch.setattr(
        threading, "excepthook", lambda args: thread_errors.append(args.exc_value)
    )
    (docker / "exit-on-oom").touch()
    handler = RaisingHandler()
    logging.getLogger().addHandler(handler)
    raised = []

    def run():
        try:
            containers.run_container(
                "image", ["tool"], [str(docker)], oom_error="out of memory"
            )
        except Exception as error:
            raised.append(error)

    caller = threading.Thread(target=run, daemon=True)
    try:
        caller.start()
        caller.join(timeout=containers.OOM_KILL_WAIT)
    finally:
        logging.getLogger().removeHandler(handler)
    assert not caller.is_alive()
    assert [str(error) for error in raised] == ["out of memory"]
    assert [str(error) for error in thread_errors] == ["handler failed"]
    assert (docker / "killed").read_text(encoding="utf-8").startswith("wgsextract-")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_oom_error_is_raised_when_the_kill_outlasts_its_wait(
    docker, monkeypatch, caplog
):
    monkeypatch.setattr(containers, "OOM_KILL_WAIT", 0.2)
    (docker / "exit-on-oom").touch()
    (docker / "kill-delay").write_text("2", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="^out of memory$"):
        containers.run_container(
            "image", ["tool"], [str(docker)], oom_error="out of memory"
        )
    assert "wasn't confirmed within 0.2 seconds" in caplog.text
    wait_for_file(docker / "killed")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_cancel_during_a_slow_oom_kill_does_not_repeat_it(docker):
    # #796: cancelling while the caller waited for the watcher's kill ran a
    # second cleanup after it, doubling the time cancellation took.
    (docker / "exit-on-oom").touch()
    (docker / "kill-delay").write_text("2", encoding="utf-8")
    token = CancelToken()
    scope = object()
    token.on_cancel(lambda: proc_registry.cancel(scope))

    def cancel_during_kill():
        wait_for_file(docker / "kill-calls")
        token.cancel()

    worker = threading.Thread(target=cancel_during_kill, daemon=True)
    worker.start()
    try:
        with (
            bound(cancel=token, process_scope=scope),
            pytest.raises(subprocess.CalledProcessError),
        ):
            containers.run_container(
                "image", ["tool"], [str(docker)], oom_error="out of memory"
            )
    finally:
        worker.join()
        proc_registry.accept_new(scope)
    assert (docker / "killed").exists()
    assert len((docker / "kill-calls").read_text(encoding="utf-8").splitlines()) == 1


@pytest.fixture
def held_oom_cleanup(docker, monkeypatch):
    """Hold real watcher cleanup and the caller's public OOM wait separately."""
    cleanup = SimpleNamespace(
        token=CancelToken(),
        trace=[],
        errors=[],
        kill_returncode=0,
        kill_entered=threading.Event(),
        release_kill=threading.Event(),
        removal_entered=threading.Event(),
        release_removal=threading.Event(),
        wait_entered=threading.Event(),
        release_wait=threading.Event(),
        watcher=None,
    )
    original_wait = threading.Event.wait
    original_join = threading.Thread.join
    original_context_thread = containers.context_thread

    def wait_for(event):
        assert original_wait(event, 5), "cleanup barrier was not reached"

    cleanup.wait_for = wait_for

    def capture_watcher(**kwargs):
        cleanup.watcher = original_context_thread(**kwargs)
        return cleanup.watcher

    def run_command(cmd, **kwargs):
        wait_for(cleanup.kill_entered)
        raise subprocess.CalledProcessError(137, cmd)

    def run_captured(cmd, **kwargs):
        if cmd[1] == "kill":
            cleanup.trace.append("kill")
            cleanup.kill_entered.set()
            wait_for(cleanup.release_kill)
            return subprocess.CompletedProcess(cmd, cleanup.kill_returncode, "", "")
        assert cmd[1:3] == ["rm", "-f"]
        cleanup.trace.append("rm")
        cleanup.removal_entered.set()
        wait_for(cleanup.release_removal)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def run():
        try:
            with bound(cancel=cleanup.token):
                containers.run_container(
                    "image", ["tool"], [], oom_error="out of memory"
                )
        except (KeyboardInterrupt, Exception) as error:
            cleanup.errors.append(error)
        finally:
            cleanup.trace.append("caller-return")

    cleanup.run = run
    cleanup.caller = threading.Thread(target=run, daemon=True)

    def wait(event, timeout=None):
        if (
            threading.current_thread() is cleanup.caller
            and timeout == containers.OOM_KILL_POLL
        ):
            cleanup.trace.append("wait-entered")
            cleanup.wait_entered.set()
            wait_for(cleanup.release_wait)
            handled = original_wait(event, 0)
            cleanup.trace.append(f"wait-{handled}")
            return handled
        return original_wait(event, timeout)

    events = SimpleNamespace(stdout=io.StringIO("oom\n"))
    monkeypatch.setattr(containers, "popen", lambda *args, **kwargs: events)
    monkeypatch.setattr(containers, "run_command", run_command)
    monkeypatch.setattr(containers, "run_captured", run_captured)
    monkeypatch.setattr(containers, "context_thread", capture_watcher)
    monkeypatch.setattr(containers, "terminate_trees", lambda processes: None)
    monkeypatch.setattr(
        containers, "close_pipes", lambda process: process.stdout.close()
    )
    monkeypatch.setattr(threading.Event, "wait", wait)
    try:
        yield cleanup
    finally:
        cleanup.release_wait.set()
        cleanup.release_kill.set()
        cleanup.release_removal.set()
        for thread in (cleanup.caller, cleanup.watcher):
            if (
                thread is not None
                and thread is not threading.current_thread()
                and thread.ident is not None
            ):
                original_join(thread, timeout=5)
                assert not thread.is_alive(), "cleanup thread did not finish"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="container runtime fakes are exercised on POSIX lanes",
)
def test_cancel_during_a_failing_oom_kill_waits_for_the_removal_fallback(
    held_oom_cleanup, monkeypatch
):
    # #796: returning during the watcher's kill lost its `docker rm -f` fallback.
    cleanup = held_oom_cleanup
    cleanup.kill_returncode = 1
    join_entered = threading.Event()
    release_join = threading.Event()
    join_timeouts = []
    original_join = threading.Thread.join
    original_monotonic = time.monotonic
    clock = [100.0]

    def monotonic():
        if threading.current_thread() in (cleanup.caller, cleanup.watcher):
            return clock[0]
        return original_monotonic()

    def join(thread, timeout=None):
        if thread is cleanup.watcher and threading.current_thread() is cleanup.caller:
            join_timeouts.append(timeout)
            join_entered.set()
            cleanup.wait_for(release_join)
        return original_join(thread, timeout)

    monkeypatch.setattr(time, "monotonic", monotonic)
    monkeypatch.setattr(threading.Thread, "join", join)
    cleanup.caller.start()
    try:
        cleanup.wait_for(cleanup.wait_entered)
        clock[0] += 3
        cleanup.trace.append("cancel")
        cleanup.token.cancel()
        cleanup.release_wait.set()
        cleanup.wait_for(join_entered)
        # The watcher still owns both cleanup calls, not a 0.1-second grace.
        assert join_timeouts == [containers.OOM_KILL_WAIT - 3], (
            "remaining cleanup budget"
        )
        release_join.set()
        cleanup.release_kill.set()
        cleanup.wait_for(cleanup.removal_entered)
        assert cleanup.caller.is_alive()
        cleanup.release_removal.set()
    finally:
        release_join.set()
    cleanup.caller.join(timeout=5)
    assert not cleanup.caller.is_alive()
    assert [type(error) for error in cleanup.errors] == [subprocess.CalledProcessError]
    assert cleanup.errors[0].returncode == 137
    assert cleanup.trace == [
        "kill",
        "wait-entered",
        "cancel",
        "wait-False",
        "rm",
        "caller-return",
    ]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="container runtime fakes are exercised on POSIX lanes",
)
def test_cancel_in_the_same_wait_as_the_oom_kill_keeps_the_cancellation(
    held_oom_cleanup,
):
    # #796: cleanup completing in the same poll skipped the cancellation check.
    cleanup = held_oom_cleanup
    cleanup.caller.start()
    cleanup.wait_for(cleanup.wait_entered)
    cleanup.trace.append("cancel")
    cleanup.token.cancel()
    cleanup.release_kill.set()
    # Joining the real target acknowledges its finally block's handled.set().
    cleanup.watcher.join(timeout=5)
    assert not cleanup.watcher.is_alive()
    cleanup.trace.append("cleanup-complete")
    cleanup.release_wait.set()
    cleanup.caller.join(timeout=5)
    assert not cleanup.caller.is_alive()
    assert [type(error) for error in cleanup.errors] == [subprocess.CalledProcessError]
    assert cleanup.errors[0].returncode == 137
    assert cleanup.trace == [
        "kill",
        "wait-entered",
        "cancel",
        "cleanup-complete",
        "wait-True",
        "caller-return",
    ]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="container runtime fakes are exercised on POSIX lanes",
)
def test_ctrl_c_in_the_same_wait_as_the_oom_kill_keeps_the_interrupt(held_oom_cleanup):
    # #796: polling only the API cancel token let the OOM replace a CLI interrupt.
    cleanup = held_oom_cleanup
    # CLI checkpoints intentionally ignore helper threads.
    cleanup.caller = threading.main_thread()
    controller_errors = []

    def interrupt():
        try:
            cleanup.wait_for(cleanup.wait_entered)
            cleanup.trace.append("signal")
            stop.signum = signal.SIGINT
            cleanup.release_kill.set()
            # The same held wait must return True, without another poll.
            cleanup.watcher.join(timeout=5)
            assert not cleanup.watcher.is_alive()
            cleanup.trace.append("cleanup-complete")
        except Exception as error:
            controller_errors.append(error)
        finally:
            cleanup.release_wait.set()

    worker = threading.Thread(target=interrupt, daemon=True)
    stop.reset(installed=True)
    try:
        worker.start()
        cleanup.run()
    finally:
        cleanup.release_kill.set()
        cleanup.release_wait.set()
        worker.join(timeout=5)
        stop.reset()
    assert not worker.is_alive()
    assert controller_errors == []
    assert [type(error) for error in cleanup.errors] == [KeyboardInterrupt]
    assert cleanup.trace == [
        "kill",
        "wait-entered",
        "signal",
        "cleanup-complete",
        "wait-True",
        "caller-return",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_other_failures_keep_their_error(docker, monkeypatch):
    monkeypatch.setattr(containers, "OOM_EVENT_GRACE", 0.02)
    (docker / "no-oom").touch()

    def stop_run():
        wait_for_file(docker / "run.pid")
        from wgsextract_cli.core.process_registry import safe_kill_pid

        safe_kill_pid(int((docker / "run.pid").read_text(encoding="utf-8")), 15)

    threading.Thread(target=stop_run, daemon=True).start()
    with pytest.raises(subprocess.CalledProcessError) as error:
        containers.run_container("image", ["tool"], [str(docker)], oom_error="oom")
    assert "oom" not in str(error.value)
    assert not (docker / "killed").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
@pytest.mark.parametrize(
    ("oom_error", "before_start", "refuse_removal"),
    [
        (None, False, False),
        ("out of memory", False, False),
        (None, True, False),
        (None, True, True),
    ],
)
def test_issue_1207_cancel_token_cleans_up_or_warns(
    docker, oom_error, before_start, refuse_removal, caplog
):
    (docker / "no-oom").touch()
    if before_start:
        (docker / "stop-before-start").touch()
    if refuse_removal:
        (docker / "refuse-removal").touch()
    token = CancelToken()
    scope = object()
    token.on_cancel(lambda: proc_registry.cancel(scope))

    def cancel_running_container():
        wait_for_file(docker / "run.pid")
        token.cancel()

    worker = threading.Thread(target=cancel_running_container, daemon=True)
    worker.start()
    try:
        with (
            bound(cancel=token, process_scope=scope),
            pytest.raises(subprocess.CalledProcessError),
        ):
            containers.run_container("image", ["tool"], [], oom_error=oom_error)
    finally:
        worker.join()
        proc_registry.accept_new(scope)
    if refuse_removal:
        name = (docker / "created").read_text(encoding="utf-8").strip()
        assert name in caplog.text
        assert "daemon refused removal" in caplog.text
        return
    assert not (docker / "running").exists()
    assert not (docker / "created").exists()
    assert (
        (docker / ("removed" if before_start else "killed"))
        .read_text(encoding="utf-8")
        .startswith("wgsextract-")
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_issue_1207_oom_stops_container_with_refusing_registry(docker):
    (docker / "oom-on-shutdown").touch()
    scope = object()

    def stop_registered_processes():
        wait_for_file(docker / "events-ready")
        wait_for_file(docker / "run.pid")
        proc_registry.cancel(scope)

    worker = threading.Thread(target=stop_registered_processes, daemon=True)
    worker.start()
    try:
        with bound(process_scope=scope), pytest.raises(WGSExtractError, match="memory"):
            containers.run_container("image", ["tool"], [], oom_error="out of memory")
    finally:
        worker.join()
        proc_registry.accept_new(scope)
    assert not (docker / "running").exists()
    assert (docker / "killed").read_text(encoding="utf-8").startswith("wgsextract-")


def wait_for_file(path):
    deadline = time.monotonic() + 10
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.002)
    assert path.exists(), path


def test_issue_1207_mount_keeps_colons_and_csv_characters(tmp_path, monkeypatch):
    require_bare_name_fakes()
    engine = FakeDocker(tmp_path / "bin", tmp_path / "dv")
    engine.add_image("image")
    monkeypatch.setattr(
        containers, "get_tool_path", lambda _tool: str(tmp_path / "bin" / "docker")
    )
    folder = tmp_path / 'sample: run, "a"'
    folder.mkdir()
    sample = folder / "sample.txt"
    sample.write_text("mounted", encoding="utf-8")
    result = containers.run_container(
        "image", ["/bin/cat", str(sample)], [str(sample)], capture_output=True
    )
    assert result.stdout == "mounted"


@pytest.mark.parametrize(
    ("mode", "allow_large"), [("full", False), ("low", True), ("off", False)]
)
def test_1591_local_compute_uses_no_network_or_automatic_pull(
    tmp_path, monkeypatch, mode, allow_large
):
    require_bare_name_fakes()
    engine = FakeDocker(tmp_path / "bin", tmp_path / "dv")
    engine.add_image("local-image")
    monkeypatch.setattr(
        containers, "get_tool_path", lambda _tool: str(tmp_path / "bin" / "docker")
    )
    with network_options(mode, allow_large):
        containers.run_container("local-image", ["/usr/bin/true"], [])

    (run,) = engine.runs()
    # contract: isolate local-compute traffic and never pull as part of a launch.
    assert (run["network"], run["pull"]) == ("--network=none", "--pull=never")
