"""The container runner against fake Docker executables."""

import logging
import signal
import subprocess
import sys
import threading
import time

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
    (docker / "kill-delay").write_text("2", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="^out of memory$"):
        containers.run_container(
            "image", ["tool"], [str(docker)], oom_error="out of memory"
        )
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_cancel_during_a_failing_oom_kill_waits_for_the_removal_fallback(docker):
    # #796: a cancelled run returned while the daemon watcher was still in a
    # slow `docker kill`, so a CLI exiting then lost its `docker rm -f`.
    (docker / "exit-on-oom").touch()
    (docker / "stop-before-start").touch()
    (docker / "kill-delay").write_text("1", encoding="utf-8")
    token = CancelToken()
    worker = during_the_oom_kill_wait(docker, token.cancel)
    try:
        with (
            bound(cancel=token),
            pytest.raises(subprocess.CalledProcessError),
        ):
            containers.run_container(
                "image", ["tool"], [str(docker)], oom_error="out of memory"
            )
    finally:
        worker.join()
    assert (docker / "removed").exists()
    assert len((docker / "kill-calls").read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_cancel_in_the_same_wait_as_the_oom_kill_keeps_the_cancellation(
    docker, monkeypatch
):
    # #796: when cancellation and the end of the kill fell in one poll, the
    # finished wait skipped the cancel check and raised the OOM error.
    monkeypatch.setattr(containers, "OOM_KILL_POLL", containers.OOM_KILL_WAIT)
    (docker / "exit-on-oom").touch()
    (docker / "kill-delay").write_text("1", encoding="utf-8")
    token = CancelToken()
    worker = during_the_oom_kill_wait(docker, token.cancel)
    try:
        with (
            bound(cancel=token),
            pytest.raises(subprocess.CalledProcessError),
        ):
            containers.run_container(
                "image", ["tool"], [str(docker)], oom_error="out of memory"
            )
    finally:
        worker.join()
    assert (docker / "killed").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_ctrl_c_during_a_slow_oom_kill_interrupts_the_wait(docker):
    # #796: the wait polled only the API cancel token, so a CLI stop request
    # (stop.signum from SIGINT or SIGTERM) waited out the kill and the OOM
    # error replaced the interrupt.
    (docker / "exit-on-oom").touch()
    (docker / "kill-delay").write_text("1", encoding="utf-8")

    def interrupt():
        stop.signum = signal.SIGINT

    stop.reset(installed=True)
    worker = during_the_oom_kill_wait(docker, interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            containers.run_container(
                "image", ["tool"], [str(docker)], oom_error="out of memory"
            )
    finally:
        worker.join()
        stop.reset()
    assert (docker / "killed").exists()
    assert len((docker / "kill-calls").read_text(encoding="utf-8").splitlines()) == 1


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


def during_the_oom_kill_wait(docker, action):
    """Run ``action`` once the failed run's OOM kill has started, while
    run_container waits for that kill."""

    def act():
        wait_for_file(docker / "kill-calls")
        action()

    worker = threading.Thread(target=act, daemon=True)
    worker.start()
    return worker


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
