"""In-process execution for FakeDocker and FakeDeepVariant in workflow tests.

Routes through production ``run_command``/``popen``/``run_captured`` and fakes
only the process launch at ``ProcessRegistry.spawn`` so stop checkpoints,
command recording, provenance hooks, ``_shows_step`` and ``ToolExecutionError``
behave identically to real subprocesses. Cases that simulate real OOM events or
SIGINT container cancellation fall back to the real subprocess stand-ins.
"""

from __future__ import annotations

import ast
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
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar, cast

import pytest

from tests.fake_tool_launchers import HOST_IS_WINDOWS, HOST_IS_WINDOWS_ARM64
from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.docker import FakeDocker
from tests.fakes.in_process_callers import (
    _BCFTOOLS,
    _CompletedProcess,
    _is_bgzip_pipe_cmd,
    _is_vcf_alleles_cmd,
    _ThreadedBgzipProcess,
    _ThreadedVcfAllelesProcess,
    _try_cached_samtools_header,
    use_real_stand_ins,
)
from tests.fakes.in_process_dv_tools import (
    can_run_dv_command,
    map_container_command,
    needs_real_subprocess,
    run_dv_command,
    run_wgse_dv_command,
)
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.core import containers, process_registry, utils

_F = TypeVar("_F", bound=Callable[..., Any])


def real_dv_subprocess(func: _F) -> _F:
    """Opt a test out of in-process FakeDocker/FakeDeepVariant interception."""
    cast(Any, func).IN_PROCESS_DV = False
    return func


def uses_in_process_dv(node: Any) -> bool:
    """Return whether ``dv`` opts ``node`` into in-process DV interception."""
    obj = getattr(node, "obj", None)
    if obj is not None and hasattr(obj, "IN_PROCESS_DV"):
        return bool(obj.IN_PROCESS_DV)
    module = getattr(node, "module", None)
    return bool(getattr(module, "IN_PROCESS_DV", True))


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


def _is_text_stream(target: Any, *, default: bool) -> bool:
    seen: set[int] = set()
    current = target
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, io.TextIOBase):
            return True
        if isinstance(current, (io.BufferedIOBase, io.RawIOBase)):
            return False
        inner = getattr(current, "file", None)
        if inner is None:
            inner = getattr(current, "_file", None)
        if inner is None:
            break
        current = inner
    mode = getattr(target, "mode", None)
    if isinstance(mode, str):
        return "b" not in mode
    return default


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
    if target == subprocess.DEVNULL:
        return None
    if isinstance(target, int) and target >= 0:
        if content:
            _write_all(target, content.encode(encoding))
        return None
    if target is None:
        if content:
            default_stream.write(content)
        return None
    if content:
        payload: str | bytes = (
            content
            if _is_text_stream(target, default=text)
            else content.encode(encoding)
        )
        target.write(payload)
        if hasattr(target, "flush"):
            target.flush()
    return None


class _InProcessCommand(_FakeProcess):
    """Popen-compatible in-process execution of a stand-in command."""

    def __init__(
        self,
        args: list[str],
        kwargs: dict[str, Any],
        runner: Callable[[], tuple[int, str, str] | None],
    ) -> None:
        self._runner = runner
        self.args = args
        self.pid = 0
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._text = bool(
            kwargs.get("text")
            or kwargs.get("universal_newlines")
            or kwargs.get("encoding")
            or kwargs.get("errors")
        )
        self._encoding = str(kwargs.get("encoding") or "utf-8")
        self._stdout_target, self._stdout_owned_fd = _capture_target(
            kwargs.get("stdout")
        )
        self._stderr_target, self._stderr_owned_fd = _capture_target(
            kwargs.get("stderr")
        )
        self._lock = threading.Lock()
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
        with self._lock:
            if self._done:
                return
            self._done = True
            try:
                outcome = self._runner()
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


def _can_handle_docker(cmd: list[str], dv: FakeDeepVariant | None) -> bool:
    args = cmd[1:]
    if not args:
        return False
    if args[0] == "events":
        return False
    if args[0] != "run":
        return True
    if dv is not None:
        parsed = _parse_docker_run(args)
        if parsed is None:
            return False
        opts, _, command = parsed
        effective = (
            [opts["--entrypoint"], *command] if opts.get("--entrypoint") else command
        )
        return can_run_dv_command(dv, map_container_command(dv, effective))
    return False


def _run_fake_docker(
    docker: FakeDocker,
    dv: FakeDeepVariant | None,
    cmd: list[str],
) -> tuple[int, str, str] | None:
    args = cmd[1:]
    if not args:
        return None
    st = _docker_state(docker)
    running = docker.root / "running"

    def flag(name: str) -> str:
        return args[args.index(name) + 1]

    if args[0] == "--version":
        _docker_log(docker, {"cmd": args[0], "args": args})
        return 0, "Docker version 27.3.1, build ce12230\n", ""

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
            if pid > 1:
                process_registry.safe_kill_pid(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass
        return 0, "", ""

    if args[0] != "run":
        _docker_log(docker, {"cmd": args[0], "args": args})
        return 1, "", f"fake docker: unknown command {args}\n"

    if dv is None:
        return None

    parsed = _parse_docker_run(args)
    if parsed is None:
        return None
    opts, image, command = parsed
    effective_command = (
        [opts["--entrypoint"], *command] if opts.get("--entrypoint") else command
    )
    if not can_run_dv_command(dv, map_container_command(dv, effective_command)):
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

    command = map_container_command(dv, command)
    container_env = {
        "PATH": f"{dv.bin}:/usr/bin:/bin",
        **env,
        "FAKE_DV_IN_IMAGE": "1",
        "FAKE_CONTAINER": name,
        "FAKE_OOM_DIR": str(docker.root / "oom"),
        "FAKE_GPUS": "1" if "--gpus" in opts else "",
        "FAKE_MOUNTS": os.pathsep.join(mounts),
    }
    record = running / name
    record.write_text(
        json.dumps({"label": opts.get("--label"), "pid": 0}), encoding="utf-8"
    )
    try:
        outcome = run_dv_command(dv, command, container_env, cwd=opts.get("-w"))
    finally:
        record.unlink(missing_ok=True)
    return outcome


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _extract_nvidia_smi_gpus(launcher: Path) -> Path | None:
    script = (
        launcher.with_suffix(".py") if launcher.suffix in {".cmd", ".exe"} else launcher
    )
    try:
        for line in script.read_text(encoding="utf-8").splitlines():
            if line.startswith("GPUS = "):
                value = ast.literal_eval(line[len("GPUS = ") :])
                return Path(value) if isinstance(value, str) else None
    except (OSError, SyntaxError, ValueError):
        return None
    return None


def _run_fake_nvidia_smi(gpus_path: Path, argv: list[str]) -> tuple[int, str, str]:
    """In-process equivalent of ``_FAKE_NVIDIA_SMI`` in ``tests/fakes/gpu.py``."""
    if any(a.startswith("--query-gpu=") for a in argv):
        gpus = json.loads(gpus_path.read_text(encoding="utf-8"))
        if isinstance(gpus, str):
            return 1, "", f"{gpus}\n"
        if "--query-gpu=driver_version" in argv:
            return 0, "\n".join("550.54.14" for _ in gpus) + "\n", ""
        lines = []
        for i, g in enumerate(gpus):
            if g is None:
                lines.append(f"{i}, NVIDIA GB10, [N/A], [N/A]")
            else:
                lines.append(
                    f"{i}, NVIDIA GeForce RTX 3090, {g['total']}, {g['total'] - g['used']}"
                )
        return 0, ("\n".join(lines) + "\n" if lines else ""), ""
    return 0, "NVIDIA-SMI (fake)\n", ""


def _resolve_command(head: str, env: dict[str, str] | None) -> Path | None:
    path_env = env.get("PATH") if env is not None else None
    resolved = shutil.which(head, path=path_env) if Path(head).name == head else head
    if not resolved:
        return None
    try:
        return Path(resolved).resolve()
    except OSError:
        return None


def enable_in_process_dv(
    monkeypatch: pytest.MonkeyPatch,
    docker: FakeDocker,
    dv: FakeDeepVariant | None = None,
    *,
    gpus: Path | None = None,
    force: bool = False,
) -> None:
    """Intercept FakeDocker, wgse-deepvariant, and fake nvidia-smi launches at
    ``ProcessRegistry.spawn`` unless OOM or SIGINT simulation requires real OS
    processes.

    Skipped when ``--real-stand-ins`` is active unless ``force=True`` is passed
    by an interception-specific unit test."""
    if use_real_stand_ins() and not force:
        return
    ext = ".exe" if HOST_IS_WINDOWS_ARM64 else ".cmd" if HOST_IS_WINDOWS else ""
    bin_dir = docker.root.parent / "bin"
    docker_bin = (bin_dir / f"docker{ext}").resolve()
    nvidia_smi_bin = (bin_dir / f"nvidia-smi{ext}").resolve()
    native_identity = (
        _file_identity(dv.native_bin / f"wgse-deepvariant{ext}")
        if dv is not None
        else None
    )
    orig_spawn = process_registry.ProcessRegistry.spawn
    orig_terminate_trees = process_registry.terminate_trees

    def is_fake_docker(cmd: Sequence[str], env: dict[str, str] | None) -> bool:
        return bool(cmd) and _resolve_command(cmd[0], env) == docker_bin

    def resolve_wgse_dv(
        tokens: list[str], env: dict[str, str] | None
    ) -> tuple[str, list[str]] | None:
        if dv is None or native_identity is None:
            return None
        if not tokens:
            return None
        if tokens[:2] in (["/bin/bash", "-c"], ["bash", "-c"]) and len(tokens) == 3:
            script = tokens[2].strip()
            if any(op in script for op in ("|", "&&", "||", ";", ">", "<")):
                return None
            try:
                inner = shlex.split(script)
            except ValueError:
                return None
            if not inner:
                return None
            candidate = _resolve_command(inner[0], env)
            if candidate is not None and _file_identity(candidate) == native_identity:
                return str(candidate), inner[1:]
            return None
        candidate = _resolve_command(tokens[0], env)
        if candidate is not None and _file_identity(candidate) == native_identity:
            return str(candidate), tokens[1:]
        return None

    def resolve_nvidia_smi(
        tokens: list[str], env: dict[str, str] | None
    ) -> Path | None:
        if not tokens:
            return None
        candidate = _resolve_command(tokens[0], env)
        if candidate != nvidia_smi_bin or not candidate.is_file():
            return None
        return gpus if gpus is not None else _extract_nvidia_smi_gpus(candidate)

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
        raw_env = kwargs.get("env")
        env = dict(raw_env) if raw_env is not None else None
        subprocess_required = dv is not None and needs_real_subprocess(dv)
        if is_fake_docker(tokens, env) and not subprocess_required:
            if len(tokens) > 1 and tokens[1] == "events":
                _docker_log(docker, {"cmd": "events", "args": tokens[1:]})
                return _FakeEventsProcess(tokens, text=bool(kwargs.get("text", False)))
            if _can_handle_docker(tokens, dv):
                return _InProcessCommand(
                    tokens,
                    kwargs,
                    lambda: _run_fake_docker(docker, dv, tokens),
                )
        if (
            not subprocess_required
            and (wgse_call := resolve_wgse_dv(tokens, env)) is not None
        ):
            binary, argv = wgse_call
            effective_env = env if env is not None else dict(os.environ)
            cwd = kwargs.get("cwd")
            assert dv is not None
            return _InProcessCommand(
                tokens,
                kwargs,
                lambda: run_wgse_dv_command(
                    dv,
                    binary,
                    argv,
                    effective_env,
                    cwd=str(cwd) if cwd is not None else None,
                ),
            )
        if (gpus_path := resolve_nvidia_smi(tokens, env)) is not None:
            return _InProcessCommand(
                tokens,
                kwargs,
                lambda: _run_fake_nvidia_smi(gpus_path, tokens[1:]),
            )
        if (
            _is_vcf_alleles_cmd(tokens)
            and kwargs.get("stdout") not in (None, subprocess.DEVNULL)
            and shutil.which("bcftools") == _BCFTOOLS
        ):
            return _ThreadedVcfAllelesProcess(
                tokens,
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
            )
        if (
            _is_bgzip_pipe_cmd(tokens, env)
            and kwargs.get("stdin") not in (None, subprocess.DEVNULL)
            and kwargs.get("stdout") not in (None, subprocess.DEVNULL)
        ):
            return _ThreadedBgzipProcess(
                tokens,
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
            )
        cached_header = _try_cached_samtools_header(tokens, kwargs)
        if cached_header is not None:
            return cached_header
        return orig_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    def patched_terminate_trees(processes: Sequence[Any]) -> None:
        real = []
        for proc in processes:
            if isinstance(
                proc,
                (
                    _FakeProcess,
                    _CompletedProcess,
                    _ThreadedVcfAllelesProcess,
                    _ThreadedBgzipProcess,
                ),
            ):
                proc.terminate()
            else:
                real.append(proc)
        if real:
            orig_terminate_trees(real)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", patched_spawn)
    monkeypatch.setattr(process_registry, "terminate_trees", patched_terminate_trees)
    monkeypatch.setattr(utils, "terminate_trees", patched_terminate_trees)
    monkeypatch.setattr(containers, "terminate_trees", patched_terminate_trees)
    install_tool_version_cache(monkeypatch)
