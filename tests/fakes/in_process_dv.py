"""In-process execution for FakeDocker and FakeDeepVariant in workflow tests.

Routes through production ``run_command``/``popen``/``run_captured`` and fakes
only the process launch at ``ProcessRegistry.spawn`` so stop checkpoints,
command recording, provenance hooks, ``_shows_step`` and ``ToolExecutionError``
behave identically to real subprocesses. Cases that simulate real OOM events or
SIGINT container cancellation fall back to the real subprocess stand-ins.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest

from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.docker import FakeDocker
from tests.fakes.in_process_dv_tools import (
    can_run_dv_command,
    needs_real_subprocess,
    run_dv_command,
)
from tests.tool_version_cache import cached_tool_version
from wgsextract_cli.core import containers, dependency_checks, process_registry, utils


class _FakeProcess:
    """Base for in-process stand-ins returned from ``ProcessRegistry.spawn``."""

    args: list[str]
    pid: int
    returncode: int | None
    stdin: Any
    stdout: Any
    stderr: Any

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        raise NotImplementedError

    def terminate(self) -> None:
        raise NotImplementedError

    def kill(self) -> None:
        self.terminate()


class _FakeEventsProcess(_FakeProcess):
    """Minimal Popen-like stream for `docker events` when no OOM is simulated."""

    def __init__(self, args: list[str], *, text: bool = False) -> None:
        r_fd, w_fd = os.pipe()
        self._w_fd: int | None = w_fd
        self._closed = threading.Event()
        self.args = args
        self.stdout = (
            os.fdopen(r_fd, "r", encoding="utf-8") if text else os.fdopen(r_fd, "rb")
        )
        self.stdin = None
        self.stderr = None
        self.pid = 0
        self.returncode: int | None = None

    def close_stream(self) -> None:
        if self._w_fd is not None:
            w_fd, self._w_fd = self._w_fd, None
            with suppress(OSError):
                os.close(w_fd)
        self.returncode = -15
        self._closed.set()

    def wait(self, timeout: float | None = None) -> int:
        if not self._closed.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        return self.returncode if self.returncode is not None else -15

    def terminate(self) -> None:
        self.close_stream()


def _capture_target(spec: Any) -> tuple[Any, int | None]:
    if spec == subprocess.PIPE:
        return "PIPE", None
    if spec in (None, subprocess.DEVNULL, subprocess.STDOUT):
        return spec, None
    if isinstance(spec, int) and spec >= 0:
        duped = os.dup(spec)
        return duped, duped
    return spec, None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        offset += os.write(fd, view[offset:])


def _deliver_stream(
    target: Any,
    content: str,
    *,
    text: bool,
    encoding: str,
    default_stream: Any,
) -> str | bytes | None:
    if target == "PIPE":
        return content if text else content.encode(encoding)
    if isinstance(target, int):
        if content:
            _write_all(target, content.encode(encoding))
        return None
    if target == subprocess.DEVNULL:
        return None
    if target is None:
        if content:
            default_stream.write(content)
        return None
    if content:
        payload: str | bytes = (
            content
            if (isinstance(target, io.TextIOBase) or text)
            else content.encode(encoding)
        )
        target.write(payload)
        if hasattr(target, "flush"):
            target.flush()
    return None


class _FakeDockerProcess(_FakeProcess):
    """Popen-compatible in-process execution of a FakeDocker command."""

    def __init__(
        self,
        docker: FakeDocker,
        dv: FakeDeepVariant,
        args: list[str],
        kwargs: dict[str, Any],
    ) -> None:
        self._docker = docker
        self._dv = dv
        self.args = args
        self.pid = 0
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._text = bool(kwargs.get("text", False))
        self._encoding = str(kwargs.get("encoding") or "utf-8")
        self._stdout_target, self._stdout_owned_fd = _capture_target(
            kwargs.get("stdout")
        )
        self._stderr_target, self._stderr_owned_fd = _capture_target(
            kwargs.get("stderr")
        )
        self._done = False
        self._pipe_out: str | bytes | None = None
        self._pipe_err: str | bytes | None = None

    def _close_owned_fds(self) -> None:
        if self._stdout_owned_fd is not None:
            fd, self._stdout_owned_fd = self._stdout_owned_fd, None
            with suppress(OSError):
                os.close(fd)
        if self._stderr_owned_fd is not None:
            fd, self._stderr_owned_fd = self._stderr_owned_fd, None
            with suppress(OSError):
                os.close(fd)

    def _execute(self) -> None:
        if self._done:
            return
        self._done = True
        try:
            outcome = _run_fake_docker(self._docker, self._dv, self.args)
            assert outcome is not None
            code, out, err = outcome
            if self._stderr_target == subprocess.STDOUT:
                out = out + err
                err = ""
            self._pipe_out = _deliver_stream(
                self._stdout_target,
                out,
                text=self._text,
                encoding=self._encoding,
                default_stream=sys.stdout,
            )
            if self._stderr_target != subprocess.STDOUT:
                self._pipe_err = _deliver_stream(
                    self._stderr_target,
                    err,
                    text=self._text,
                    encoding=self._encoding,
                    default_stream=sys.stderr,
                )
            self.returncode = code
        finally:
            self._close_owned_fds()

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        del input, timeout
        self._execute()
        return self._pipe_out, self._pipe_err

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self._execute()
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self._close_owned_fds()
        if self.returncode is None:
            self.returncode = -15


def _docker_state(docker: FakeDocker) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads((docker.root / "state.json").read_text(encoding="utf-8")),
    )


def _docker_log(docker: FakeDocker, record: dict[str, Any]) -> None:
    with (docker.root / "docker.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def _parse_docker_run(
    args: list[str],
) -> tuple[dict[str, Any], str, list[str]] | None:
    opts: dict[str, Any] = {"-e": [], "-v": [], "--mount": []}
    i = 1
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--rm" or args[i].startswith(("--pull=", "--network=")):
            opts[args[i].split("=")[0]], i = args[i], i + 1
        elif args[i] in ("-e", "-v", "--mount"):
            if i + 1 >= len(args):
                return None
            opts[args[i]].append(args[i + 1])
            i += 2
        else:
            if i + 1 >= len(args):
                return None
            opts[args[i]], i = args[i + 1], i + 2
    if i >= len(args):
        return None
    return opts, args[i], args[i + 1 :]


def _can_handle_docker(cmd: list[str]) -> bool:
    args = cmd[1:]
    if not args:
        return False
    if args[0] in ("info", "ps", "kill"):
        return True
    if args[:2] == ["image", "inspect"]:
        return True
    if args[0] == "run":
        parsed = _parse_docker_run(args)
        if parsed is None:
            return False
        opts, _, command = parsed
        effective = (
            [opts["--entrypoint"], *command] if opts.get("--entrypoint") else command
        )
        return can_run_dv_command(effective)
    return False


def _run_fake_docker(
    docker: FakeDocker,
    dv: FakeDeepVariant,
    cmd: list[str],
) -> tuple[int, str, str] | None:
    args = cmd[1:]
    if not args:
        return None
    st = _docker_state(docker)
    running = docker.root / "running"

    def flag(name: str) -> str:
        return args[args.index(name) + 1]

    if args[0] == "info":
        _docker_log(docker, {"cmd": args[0], "args": args})
        if st["info_error"]:
            return 1, "", f"{st['info_error']}\n"
        values = {
            "{{json .ServerVersion}}": '"27.3.1"',
            "{{.Architecture}}": st["arch"],
            "{{.MemTotal}}": str(st["mem_total"]),
            "{{json .Runtimes}}": st["runtimes"],
        }
        return 0, values[flag("--format")] + "\n", ""

    if args[:2] == ["image", "inspect"]:
        _docker_log(docker, {"cmd": args[0], "args": args})
        image = st["images"].get(args[-1])
        if image is None:
            return 1, "", f"Error: No such image: {args[-1]}\n"
        if "--format" in args:
            out = image["id"] if flag("--format") == "{{.Id}}" else image["platform"]
            return 0, out + "\n", ""
        system, _, machine = image["platform"].partition("/")
        payload = [
            {
                "Id": image["id"],
                "RepoDigests": image["digests"],
                "Os": system,
                "Architecture": machine,
                "Config": {"Labels": image.get("labels") or None},
            }
        ]
        return 0, json.dumps(payload) + "\n", ""

    if args[0] == "ps":
        _docker_log(docker, {"cmd": args[0], "args": args})
        if st["ps_error"]:
            return 1, "", f"{st['ps_error']}\n"
        label = flag("--filter").removeprefix("label=")
        names = [
            name
            for name in sorted(os.listdir(running))
            if json.loads((running / name).read_text(encoding="utf-8"))["label"]
            == label
        ]
        return 0, ("\n".join(names) + "\n" if names else ""), ""

    if args[0] == "kill":
        _docker_log(docker, {"cmd": args[0], "args": args})
        record = running / args[1]
        try:
            pid = json.loads(record.read_text(encoding="utf-8"))["pid"]
            record.unlink()
            if pid > 0:
                os.kill(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass
        return 0, "", ""

    if args[0] != "run":
        return None

    parsed = _parse_docker_run(args)
    if parsed is None:
        return None
    opts, image, command = parsed
    effective_command = (
        [opts["--entrypoint"], *command] if opts.get("--entrypoint") else command
    )
    if not can_run_dv_command(effective_command):
        return None

    env = dict(e.split("=", 1) for e in opts["-e"])
    mounts = [v.split(":")[0] for v in opts["-v"]]
    for mount in opts["--mount"]:
        fields = dict(
            field.split("=", 1) for field in next(csv.reader([mount], strict=True))
        )
        if fields["type"] != "bind" or fields["source"] != fields["target"]:
            return (
                1,
                "",
                "fake docker: expected a bind mount at the same host and container path\n",
            )
        mounts.append(fields["target"])
    name = opts.get("--name", "anonymous")
    _docker_log(
        docker,
        {
            "cmd": "run",
            "image": image,
            "name": name,
            "label": opts.get("--label"),
            "entrypoint": opts.get("--entrypoint"),
            "pull": opts.get("--pull"),
            "network": opts.get("--network"),
            "gpus": opts.get("--gpus"),
            "cpus": opts.get("--cpus"),
            "env": env,
            "mounts": mounts,
            "command": command,
        },
    )
    if image not in st["images"]:
        return 1, "", f"docker: Error response from daemon: No such image: {image}\n"
    if "--gpus" in opts and not st["gpus"]:
        return (
            1,
            "",
            "docker: Error response from daemon: could not select device driver with capabilities: [[gpu]]\n",
        )
    if (
        mounts
        and hasattr(os, "getuid")
        and opts.get("-u") != f"{os.getuid()}:{os.getgid()}"
    ):
        return 1, "", "fake docker: would run as root and leave root-owned outputs\n"
    if opts.get("--entrypoint"):
        command = [opts["--entrypoint"], *command]

    def visible(path: str) -> bool:
        return any(os.path.commonpath([path, m]) == m for m in mounts) and (
            not os.path.exists(path)
            or any(
                os.path.commonpath([os.path.realpath(path), os.path.realpath(m)])
                == os.path.realpath(m)
                for m in mounts
            )
        )

    words = shlex.split(command[2]) if command[:2] == ["/bin/bash", "-c"] else command
    paths: list[str | None] = []
    for word in words:
        value = (
            word.split("=", 1)[-1] if word.startswith("--") and "=" in word else word
        )
        if value.startswith("/"):
            paths.append(value)
        else:
            paths.extend(re.findall(r"/[^\s\"']+", value))
    paths += [env.get("HOME"), env.get("TMPDIR"), opts.get("-w")]
    for path in paths:
        if (
            path
            and path != "/tmp"
            and not path.startswith(("/opt/", "/bin/", "/usr/"))
            and not visible(path)
        ):
            return (
                1,
                "",
                f"{path}: No such file or directory (not mounted in the container)\n",
            )

    if command[0].startswith(("/opt/deepvariant/bin/", "/opt/bin/")):
        command = [
            os.path.join(str(dv.bin), os.path.basename(command[0])),
            *command[1:],
        ]
    elif command[:2] == ["/bin/bash", "-c"]:
        command = [
            command[0],
            command[1],
            command[2].replace("/opt/deepvariant/bin/", str(dv.bin) + "/"),
        ]
    record = running / name
    record.write_text(
        json.dumps({"label": opts.get("--label"), "pid": 0}), encoding="utf-8"
    )
    try:
        outcome = run_dv_command(dv, command, env, cwd=opts.get("-w"))
    finally:
        record.unlink(missing_ok=True)
    return outcome


def enable_in_process_dv(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, dv: FakeDeepVariant
) -> None:
    """Intercept FakeDocker launches at ProcessRegistry.spawn unless OOM or
    SIGINT simulation requires real OS processes."""
    docker_bin = (docker.root.parent / "bin" / "docker").resolve()
    orig_spawn = process_registry.ProcessRegistry.spawn
    orig_terminate_trees = process_registry.terminate_trees

    def is_fake_docker(cmd: Sequence[Any]) -> bool:
        if not cmd:
            return False
        head = str(cmd[0])
        resolved = shutil.which(head) if Path(head).name == head else head
        if not resolved:
            return False
        try:
            return Path(resolved).resolve() == docker_bin
        except OSError:
            return False

    def patched_spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        tokens = [str(item) for item in command]
        if is_fake_docker(tokens) and not needs_real_subprocess(dv):
            if len(tokens) > 1 and tokens[1] == "events":
                _docker_log(docker, {"cmd": "events", "args": tokens[1:]})
                return _FakeEventsProcess(tokens, text=bool(kwargs.get("text", False)))
            if _can_handle_docker(tokens):
                return _FakeDockerProcess(docker, dv, tokens, kwargs)
        return orig_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    def patched_terminate_trees(processes: Sequence[Any]) -> None:
        real = []
        for proc in processes:
            if isinstance(proc, _FakeProcess):
                proc.terminate()
            else:
                real.append(proc)
        if real:
            orig_terminate_trees(real)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", patched_spawn)
    monkeypatch.setattr(process_registry, "terminate_trees", patched_terminate_trees)
    monkeypatch.setattr(utils, "terminate_trees", patched_terminate_trees)
    monkeypatch.setattr(containers, "terminate_trees", patched_terminate_trees)
    monkeypatch.setattr(dependency_checks, "get_tool_version", cached_tool_version)
