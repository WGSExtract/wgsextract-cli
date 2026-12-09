"""In-process execution for FakeDocker and FakeDeepVariant in workflow tests.

Runs the exact same validation, mount checks, JSON logs, joblog resume and real
samtools/bcftools calls as tests/fakes/docker.py and tests/fakes/deepvariant.py
without spawning ~20 Python interpreters per DeepVariant run. Cases that test
real OOM events or SIGINT container cancellation fall back to the real
subprocess stand-ins.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shlex
import signal
import subprocess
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
from wgsextract_cli.commands.vcf.deepvariant_pipeline import resources as dv_resources
from wgsextract_cli.core import containers, dependency_checks
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.process_registry import run_captured, terminate_trees
from wgsextract_cli.core.utils import popen, run_command

_TOOL_VERSIONS: dict[tuple[str, str | None, bool], str | None] = {}
_REAL_GET_TOOL_VERSION = dependency_checks.get_tool_version


def _cached_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
    key = (tool, get_tool_path(tool), full_banner)
    if key not in _TOOL_VERSIONS:
        _TOOL_VERSIONS[key] = _REAL_GET_TOOL_VERSION(tool, full_banner=full_banner)
    return _TOOL_VERSIONS[key]


class _FakeEventsProcess:
    """Minimal Popen-like stream for `docker events` when no OOM is simulated."""

    def __init__(self) -> None:
        r_fd, w_fd = os.pipe()
        self._w_fd: int | None = w_fd
        self.stdout = os.fdopen(r_fd, "r", encoding="utf-8")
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


def _docker_state(docker: FakeDocker) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads((docker.root / "state.json").read_text(encoding="utf-8")),
    )


def _docker_log(docker: FakeDocker, record: dict[str, Any]) -> None:
    with (docker.root / "docker.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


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

    opts: dict[str, Any] = {"-e": [], "-v": [], "--mount": []}
    i = 1
    while args[i].startswith("-"):
        if args[i] == "--rm" or args[i].startswith(("--pull=", "--network=")):
            opts[args[i].split("=")[0]], i = args[i], i + 1
        elif args[i] in ("-e", "-v", "--mount"):
            opts[args[i]].append(args[i + 1])
            i += 2
        else:
            opts[args[i]], i = args[i + 1], i + 2
    image, command = args[i], args[i + 1 :]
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
        outcome = run_dv_command(dv, command, env)
    finally:
        record.unlink(missing_ok=True)
    return outcome


def enable_in_process_dv(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, dv: FakeDeepVariant
) -> None:
    """Intercept FakeDocker calls for this test in-process unless OOM or SIGINT
    simulation requires real OS processes."""
    docker_bin = (docker.root.parent / "bin" / "docker").resolve()

    def is_fake_docker(cmd: Sequence[Any]) -> bool:
        if not cmd:
            return False
        try:
            return Path(str(cmd[0])).resolve() == docker_bin
        except OSError:
            return False

    def patched_run_command(command: list[Any], **kwargs: Any) -> Any:
        cmd = [str(item) for item in command]
        if is_fake_docker(cmd) and not needs_real_subprocess(dv):
            outcome = _run_fake_docker(docker, dv, cmd)
            if outcome is not None:
                code, out, err = outcome
                if code != 0 and kwargs.get("check", True):
                    raise subprocess.CalledProcessError(
                        code, cmd, output=out, stderr=err
                    )
                return subprocess.CompletedProcess(cmd, code, out, err)
        return run_command(command, **kwargs)

    def patched_run_captured(cmd: Sequence[Any], **kwargs: Any) -> Any:
        tokens = [str(item) for item in cmd]
        if is_fake_docker(tokens) and not needs_real_subprocess(dv):
            outcome = _run_fake_docker(docker, dv, tokens)
            if outcome is not None:
                code, out, err = outcome
                return subprocess.CompletedProcess(tokens, code, out, err)
        return run_captured(cmd, **kwargs)

    def patched_popen(command: Sequence[Any], **kwargs: Any) -> Any:
        tokens = [str(item) for item in command]
        if (
            is_fake_docker(tokens)
            and len(tokens) > 1
            and tokens[1] == "events"
            and not needs_real_subprocess(dv)
        ):
            return _FakeEventsProcess()
        return popen(command, **kwargs)

    def patched_terminate_trees(processes: Sequence[Any]) -> None:
        real = []
        for proc in processes:
            if isinstance(proc, _FakeEventsProcess):
                proc.close_stream()
            else:
                real.append(proc)
        if real:
            terminate_trees(real)

    monkeypatch.setattr(containers, "run_command", patched_run_command)
    monkeypatch.setattr(dv_resources, "run_command", patched_run_command)
    monkeypatch.setattr(containers, "run_captured", patched_run_captured)
    monkeypatch.setattr(containers, "popen", patched_popen)
    monkeypatch.setattr(containers, "terminate_trees", patched_terminate_trees)
    monkeypatch.setattr(dependency_checks, "get_tool_version", _cached_tool_version)
