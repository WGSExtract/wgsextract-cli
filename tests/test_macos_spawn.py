"""The posix_spawn starter gives a child exactly what subprocess's fork gives it."""

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import macos_spawn

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS process start")

_PROBE = """
import os, sys
fds = []
for fd in sorted({*range(256), int(sys.argv.pop())}):
    try:
        os.fstat(fd)
        fds.append(fd)
    except OSError:
        pass
import json, signal
print(json.dumps({
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "env": {k: v for k, v in os.environ.items() if k.startswith("PROBE_")},
    "fds": fds,
    "stdin": sys.stdin.read() if 0 in fds else None,
    "leads_session": os.getsid(0) == os.getpid(),
    "leads_group": os.getpgid(0) == os.getpid(),
    "blocked": sorted(map(int, signal.pthread_sigmask(signal.SIG_BLOCK, []))),
}), flush=True)
print("to stderr", file=sys.stderr)
sys.exit(7)
"""
_PROBE_COMMAND = [sys.executable, "-S", "-E", "-c", _PROBE, "one", "", "two é"]


def _refuse(*_call: Any) -> int:
    raise AssertionError("fell back to fork")


@pytest.fixture
def both(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., tuple[Any, Any]]]:
    """Run one check with the original starter, then with posix_spawn alone."""
    original = macos_spawn._original
    assert original is not None

    def run(check: Callable[[], Any], *, fallback: bool = False) -> tuple[Any, Any]:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "_fork_exec", original)
            forked = check()
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "_fork_exec", macos_spawn.spawn_exec)
            if not fallback:
                patch.setattr(macos_spawn, "_original", _refuse)
            return forked, check()

    yield run


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({}, id="defaults"),
        pytest.param({"stderr": subprocess.STDOUT}, id="stderr-to-stdout"),
        pytest.param({"cwd": "/"}, id="cwd"),
        pytest.param({"cwd": "/", "close_fds": False}, id="inherit-fds"),
        pytest.param({"env": {"PROBE_B": "2=3", "PROBE_C": ""}}, id="env"),
        pytest.param({"start_new_session": True}, id="session"),
        pytest.param({"process_group": 0}, id="group"),
    ],
)
@pytest.mark.parametrize("minimum_fd", [0, 300])
def test_child_gets_the_same_setup_as_from_fork(
    both: Callable[..., tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
    minimum_fd: int,
) -> None:
    monkeypatch.setenv("PROBE_A", "inherited")
    import resource

    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    required_limit = minimum_fd + 1
    if limits[1] != resource.RLIM_INFINITY and limits[1] < required_limit:
        pytest.skip(
            f"hard open-file limit {limits[1]} cannot support descriptor {minimum_fd}"
        )
    leaked = writer = None

    def check() -> tuple[Any, ...]:
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR2])
        try:
            child = subprocess.Popen(
                [*_PROBE_COMMAND, str(leaked)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                **{"stderr": subprocess.PIPE, **options},
            )
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        out, err = child.communicate(b"typed")
        report, _, rest = out.partition(b"\n")
        return child.returncode, json.loads(report), rest, err

    try:
        if limits[0] != resource.RLIM_INFINITY and limits[0] < required_limit:
            resource.setrlimit(resource.RLIMIT_NOFILE, (required_limit, limits[1]))
        leaked, writer = os.pipe()
        if minimum_fd:
            import fcntl

            high_fd = fcntl.fcntl(leaked, fcntl.F_DUPFD, minimum_fd)
            os.close(leaked)
            leaked = high_fd
        os.set_inheritable(leaked, True)
        forked, spawned = both(check)
    finally:
        if leaked is not None:
            os.close(leaked)
        if writer is not None:
            os.close(writer)
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)
    assert spawned == forked
    code, report, *_ = spawned
    assert (code, report["stdin"], report["argv"]) == (7, "typed", ["one", "", "two é"])
    assert (leaked in report["fds"]) is (options.get("close_fds") is False)


def test_pass_fds_and_inherited_streams_reach_the_child(
    both: Callable[..., tuple[Any, Any]], tmp_path: Path
) -> None:
    kept, writer = os.pipe()
    os.set_blocking(kept, False)
    script = f"echo kept >&{writer}; echo out; echo err >&2"

    def check() -> tuple[bytes, bytes]:
        with (tmp_path / "log").open("w+b") as log:
            saved = os.dup(1)
            try:
                os.dup2(log.fileno(), 1)
                # stdout is inherited, and stderr follows it.
                subprocess.run(
                    ["/bin/sh", "-c", script],
                    pass_fds=[writer],
                    stderr=subprocess.STDOUT,
                    check=True,
                )
            finally:
                os.dup2(saved, 1)
                os.close(saved)
            log.seek(0)
            return os.read(kept, 100), log.read()

    try:
        assert both(check) == ((b"kept\n", b"out\nerr\n"),) * 2
    finally:
        os.close(kept)
        os.close(writer)


@pytest.mark.parametrize("restore", [True, False])
def test_ignored_sigpipe_is_reset_only_on_request(
    both: Callable[..., tuple[Any, Any]], restore: bool
) -> None:
    def check() -> int:
        return subprocess.run(
            ["/bin/sh", "-c", "kill -PIPE $$; exit 0"], restore_signals=restore
        ).returncode

    assert both(check) == ((-signal.SIGPIPE if restore else 0),) * 2


def test_start_failures_raise_what_fork_raises(
    both: Callable[..., tuple[Any, Any]], tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.write_text("echo no shebang\n")
    script = tmp_path / "script"
    script.write_text("echo no shebang\n")
    script.chmod(0o755)
    calls: list[tuple[list[str], dict[str, Any]]] = [
        ([str(tmp_path / "missing")], {}),
        (["missing-from-path"], {}),
        ([str(plain)], {}),
        ([str(script)], {}),
        (["/usr/bin/true"], {"cwd": tmp_path / "missing"}),
        (["/usr/bin/true", "a\0b"], {}),
        (["/usr/bin/true"], {"cwd": "/usr\0b"}),
        (["/usr/bin/true"], {"start_new_session": True, "process_group": 0}),
    ]

    def check() -> list[tuple[Any, ...]]:
        found = []
        for command, options in calls:
            with pytest.raises((OSError, ValueError)) as caught:
                subprocess.Popen(command, **options)
            error = caught.value
            found.append((type(error), error.args, getattr(error, "filename", None)))
        return found

    forked, spawned = both(check, fallback=True)
    assert spawned == forked


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"pass_fds": (2**32 + 3,)}, id="pass-fds"),
        pytest.param({"process_group": 2**32}, id="process-group"),
    ],
)
def test_out_of_range_values_raise_what_fork_raises(
    both: Callable[..., tuple[Any, Any]], options: dict[str, Any]
) -> None:
    def check() -> tuple[type[BaseException], tuple[Any, ...]]:
        with pytest.raises((OverflowError, ValueError)) as caught:
            subprocess.Popen(["/usr/bin/true"], **options)
        return type(caught.value), caught.value.args

    forked, spawned = both(check, fallback=True)
    assert spawned == forked


def test_options_posix_spawn_lacks_still_apply(
    both: Callable[..., tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for name in ("here", "there"):
        tool = tmp_path / name / "tool"
        tool.parent.mkdir()
        tool.write_text(f"#!/bin/sh\necho {name}\n")
        tool.chmod(0o755)
    monkeypatch.chdir(tmp_path / "here")

    def output(*command: str, **options: Any) -> Any:
        return subprocess.check_output(command, **options)

    def check() -> list[bytes]:
        return [
            output("/bin/sh", "-c", "umask", umask=0o27),
            output("/bin/pwd", preexec_fn=lambda: os.chdir("/usr")),
            output("./tool", cwd=tmp_path / "there"),
        ]

    assert both(check, fallback=True) == ([b"0027\n", b"/usr\n", b"there\n"],) * 2


def test_unusual_standard_streams_match_fork(
    both: Callable[..., tuple[Any, Any]], tmp_path: Path
) -> None:
    def check() -> tuple[bytes, bytes, bytes]:
        with (tmp_path / "log").open("w+b") as log:
            saved = [os.dup(fd) for fd in (0, 1)]
            try:
                os.dup2(log.fileno(), 1)
                # stderr takes the old stdout, which the pipe replaces.
                swapped = subprocess.run(
                    ["/bin/sh", "-c", "echo out; echo err >&2"],
                    stdout=subprocess.PIPE,
                    stderr=1,
                    check=True,
                ).stdout
                os.dup2(log.fileno(), 0, inheritable=False)
                closed = subprocess.run(
                    ["/bin/sh", "-c", "[ -e /dev/fd/0 ] || echo closed"],
                    stdout=subprocess.PIPE,
                    check=True,
                ).stdout
            finally:
                for fd, copy in enumerate(saved):
                    os.dup2(copy, fd)
                    os.close(copy)
            log.seek(0)
            return swapped, log.readline(), closed

    expected = (b"out\n", b"err\n", b"closed\n")
    assert both(check, fallback=True) == (expected,) * 2
