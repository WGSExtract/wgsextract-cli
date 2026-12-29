"""Running tools from Docker images: Parabricks on a GPU, Google's DeepVariant.

The CLI doesn't install Docker or pull images; it checks for them and says
what's missing. A tool runs in a container that sees the files it reads and
writes at their own paths, as the calling user, so paths in arguments need no
translation and outputs aren't owned by root.
"""

import csv
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wgsextract_cli.core import stop
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import ToolLaunchError
from wgsextract_cli.core.execution_context import context_thread, current
from wgsextract_cli.core.process_registry import (
    close_pipes,
    run_captured,
    terminate_trees,
)
from wgsextract_cli.core.ref_library.lookup import REF_PATH
from wgsextract_cli.core.steps import RUN_TAG
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    WGSExtractError,
    popen,
    run_command,
)
from wgsextract_cli.core.windows_app_control import launch_error_message

# Seconds a failed container's OOM event may trail its exit.
OOM_EVENT_GRACE = 5.0
# Seconds each `docker kill` or `docker rm -f` of a cleanup may take.
CLEANUP_CALL_TIMEOUT = 10
# Seconds to wait for the OOM watcher's cleanup (both calls, plus a margin)
# before reporting the OOM without it, and how often that wait checks for
# cancellation.
OOM_KILL_WAIT = 2 * CLEANUP_CALL_TIMEOUT + 5.0
OOM_KILL_POLL = 0.1
# Labels each container with the step run (RUN_TAG) that started it.
STEP_LABEL = "wgsextract.step"
# A local REF_PATH avoids older HTSlib's default EBI lookup.
CONTAINER_REF_PATH = "/tmp/hts-ref/%2s/%2s/%s"
# Do not pull missing images or let older HTSlib follow CRAM reference URLs.
LOCAL_RUN_OPTIONS = ("--pull=never", "--network=none")


def docker(setup: str) -> str:
    path = get_tool_path("docker")
    if not path:
        raise MissingDependencyError(f"Docker not found. {setup}")
    return path


def _readiness_probe(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return engine_call(command)
    except OSError as error:
        raise ToolLaunchError(launch_error_message(command[0], error)) from error


def docker_info(setup: str, field: str = "{{json .ServerVersion}}") -> str:
    """`docker info --format <field>`, raising when the daemon isn't usable."""
    try:
        info = _readiness_probe([docker(setup), "info", "--format", field])
    except subprocess.TimeoutExpired as error:
        raise MissingDependencyError(f"Docker readiness timed out. {setup}") from error
    if info.returncode != 0:
        raise MissingDependencyError(
            f"Docker isn't usable: {(info.stderr or '').strip()}. Start the Docker "
            "service, and add your user to the docker group (then log in again)."
        )
    return info.stdout or ""


def require_image(image: str, missing: str) -> None:
    inspect = [docker(missing), "image", "inspect", image]
    try:
        result = _readiness_probe(inspect)
    except subprocess.TimeoutExpired as error:
        raise MissingDependencyError(
            f"Docker readiness timed out. {missing}"
        ) from error
    if result.returncode != 0:
        raise MissingDependencyError(missing)


def image_record(image: str) -> dict[str, str]:
    """What a step record says ran: ``image``, a reference Docker can pull,
    and for a tag ``image_id``, the local ID of the build the tag named, so a
    replaced tag reruns (#601).

    ``image`` is the tag's registry digest (``repo@sha256:...``) when Docker
    has one, else the tag itself, as for a locally built image. A reference
    already pinned to a digest (#597), or one Docker can't inspect, is kept.
    """
    if "@" in image:
        return {"image": image}
    found = inspect_image(image) or {}
    image_id = found.get("Id")
    if not image_id:
        return {"image": image}
    return {
        "image": _pull_reference(image, found.get("RepoDigests") or []),
        "image_id": image_id,
    }


def inspect_image(image: str) -> dict[str, Any] | None:
    """What the local engine knows of ``image`` (``docker image inspect``,
    which never pulls), or None when Docker or the image isn't there."""
    docker_path = get_tool_path("docker")
    if not docker_path:
        return None
    try:
        inspected = _readiness_probe([docker_path, "image", "inspect", image])
    except subprocess.TimeoutExpired:
        return None
    try:
        records = (
            json.loads(inspected.stdout or "") if inspected.returncode == 0 else None
        )
        found = records[0] if isinstance(records, list) and records else None
    except (ValueError, IndexError, TypeError):
        return None
    return found if isinstance(found, dict) else None


def _pull_reference(image: str, repo_digests: list[str]) -> str:
    """``image``'s repo pinned to the digest Docker pulled it by, else ``image``."""
    name, _, tag = image.rpartition(":")
    repo = name if name and "/" not in tag else image
    short = repo.removeprefix("docker.io/").removeprefix("library/")
    for digest in repo_digests:
        digest_repo = digest.partition("@")[0]
        if digest_repo.removeprefix("docker.io/").removeprefix("library/") == short:
            return digest
    return image


def host_path(path: str) -> str:
    """The absolute path a file has both outside and inside the container."""
    return os.path.abspath(path)


def link_chain(path: str) -> list[str]:
    """``path`` and, if it is a symlink, each file it leads to: given to
    run_container, every folder on the way to its target is mounted, so the
    link still opens in the container (pbrun takes an interval file's format
    from its name, so ``panel.bed`` linked to a store's ``dataset_7.dat`` is
    passed as itself)."""
    chain = [path]
    while Path(chain[-1]).is_symlink() and len(chain) <= 40:
        link = chain[-1]
        chain.append(host_path(os.path.join(os.path.dirname(link), os.readlink(link))))
    target = str(Path(path).resolve())
    return chain if target in chain else [*chain, target]


def _bind_mount(path: str) -> list[str]:
    if sys.platform == "win32" or ":" not in path:
        return ["-v", f"{path}:{path}"]
    # Both engines parse --mount as CSV, with separate source and target
    # fields. Keep Docker Desktop's existing Windows drive-path syntax.
    spec = io.StringIO()
    csv.writer(spec).writerow(["type=bind", f"source={path}", f"target={path}"])
    return ["--mount", spec.getvalue().removesuffix("\r\n")]


def run_container(
    image: str,
    command: list[str],
    paths: Iterable[str | None],
    *,
    gpus: bool = False,
    cpus: int | None = None,
    entrypoint: str | None = None,
    temporary_directory: str | None = None,
    working_directory: str | None = None,
    oom_error: str | None = None,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``command`` in an installed image without network access.

    ``paths`` are the files and directories it reads or writes, and
    ``command`` names them by host_path; their directories
    are mounted at the same paths in the container. POSIX mount paths with
    both a colon and a comma or double quote require an engine with CSV
    ``--mount`` support (Docker or Podman 4.9 and later).

    With ``oom_error``, an out-of-memory kill of any process in the container
    stops it and raises that message, for tools such as DeepVariant whose
    worker pools wait forever on a killed worker. ``capture_output`` returns
    its output instead of showing it. ``cpus`` caps the CPUs the container
    may use. ``working_directory`` must be among the mounted directories."""
    mounts = sorted(
        {host_path(p) if Path(p).is_dir() else str(Path(host_path(p)).parent)
         for p in paths if p}
    )  # fmt: skip
    cmd = [
        docker(""),
        "run",
        "--rm",
        *LOCAL_RUN_OPTIONS,
        *(["--gpus", "all"] if gpus else []),
    ]
    if cpus is not None:
        cmd += ["--cpus", str(cpus)]
    if entrypoint is not None:
        cmd += ["--entrypoint", entrypoint]
    # The user has no home in the image; tools that write settings use /tmp.
    # Docker Desktop on Windows maps file ownership itself and has no POSIX ids.
    if sys.platform != "win32":
        cmd += ["-u", f"{os.getuid()}:{os.getgid()}"]
    home = host_path(temporary_directory) if temporary_directory else "/tmp"
    cmd += ["-e", f"HOME={home}"]
    if temporary_directory:
        cmd += ["-e", f"TMPDIR={home}"]
    # The image's htslib may be old enough to fetch a reference it can't find
    # from EBI unless REF_PATH is set; the host's caches aren't mounted, so it
    # gets an empty folder of its own (#636).
    cmd += ["-e", f"{REF_PATH}={CONTAINER_REF_PATH}"]
    for mount in mounts:
        cmd += _bind_mount(mount)
    name = f"wgsextract-{uuid.uuid4().hex[:12]}"
    cmd += ["--name", name]
    if tag := os.environ.get(RUN_TAG):
        # A rerun finds the container of a step whose wgsextract was killed.
        cmd += ["--label", f"{STEP_LABEL}={tag}"]
    cwd = (
        host_path(working_directory) if working_directory else next(iter(mounts), None)
    )
    cmd += [*(["-w", cwd] if cwd else []), image, *command]
    token = current().cancel
    interrupted = False
    oom: _OomEvents | None = None
    try:
        if oom_error is None:
            return run_command(cmd, capture_output=capture_output)
        with _oom_watch(cmd[0], name) as oom:
            try:
                return run_command(cmd, capture_output=capture_output)
            except subprocess.CalledProcessError as error:
                if not (token and token.cancelled) and oom.seen.wait(OOM_EVENT_GRACE):
                    # The grace covers the event's delivery, not the kill:
                    # a slow `docker kill` must not hide the OOM (#796).
                    if _wait_for_oom_kill(oom, name):
                        raise WGSExtractError(oom_error) from error
                raise
    except (KeyboardInterrupt, SystemExit):
        interrupted = True
        raise
    finally:
        # The engine, not the `docker run` process, owns the container. The
        # OOM watcher's cleanup isn't repeated: that would double its time.
        if (interrupted or (token and token.cancelled)) and not (
            oom and oom.kill_started.is_set()
        ):
            _kill_container(cmd[0], name)


def _wait_for_oom_kill(oom: "_OomEvents", name: str) -> bool:
    """Wait up to OOM_KILL_WAIT for the OOM watcher's cleanup of container
    ``name``; False if the run is cancelled meanwhile. A CLI stop request
    (Ctrl+C or SIGTERM) raises KeyboardInterrupt."""
    token = current().cancel
    deadline = time.monotonic() + OOM_KILL_WAIT
    while True:
        stop.checkpoint()
        handled = oom.handled.wait(OOM_KILL_POLL)
        # A stop that came during the same wait as the cleanup still wins.
        stop.checkpoint()
        if token and token.cancelled:
            return False
        if handled:
            return True
        if time.monotonic() >= deadline:
            logging.warning(
                f"Stopping container {name} after it ran out of memory wasn't "
                f"confirmed within {OOM_KILL_WAIT:g} seconds."
            )
            return True


def _kill_container(docker_path: str, name: str) -> None:
    failures = []
    # Cancellation can interrupt `run` between creation and start, when only
    # force-removal works. Leave time for both calls before server escalation.
    for args in (["kill"], ["rm", "-f"]):
        try:
            result = run_captured(
                [docker_path, *args, name],
                timeout=CLEANUP_CALL_TIMEOUT,
                during_cleanup=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            failures.append(f"{args[0]}: {error}")
            continue
        if result.returncode == 0:
            return
        stderr = result.stderr.strip()
        if args[0] == "rm" and (
            "no such container" in stderr.lower()
            or "no container with name or id" in stderr.lower()
        ):
            return
        failures.append(f"{args[0]}: {stderr or f'exit {result.returncode}'}")
    logging.warning("Could not clean up container %s (%s).", name, "; ".join(failures))


def engine_call(
    cmd: list[str], *, timeout: float = 30
) -> subprocess.CompletedProcess[str]:
    """A quick container engine query or command, bounded in case the daemon
    hangs. Unlike run_command, it works once the run has been cancelled."""
    return run_captured(cmd, timeout=timeout)


def tagged_containers(tags: Iterable[str]) -> list[str]:
    """Running containers that step runs tagged with one of ``tags`` started.
    Empty when there is no container engine, or it doesn't answer."""
    docker_path = get_tool_path("docker")
    if not docker_path:
        return []
    found: list[str] = []
    for tag in sorted(tags):
        try:
            listed = engine_call(
                [docker_path, "ps", "--filter", f"label={STEP_LABEL}={tag}",
                 "--format", "{{.Names}}"]
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError) as error:
            logging.debug(f"Couldn't list containers: {error}")
            return found
        if listed.returncode != 0:
            logging.debug(f"Couldn't list containers: {listed.stderr.strip()}")
            return found
        found += [f"container {name}" for name in listed.stdout.split()]
    return found


@dataclass(frozen=True)
class _OomEvents:
    """``seen`` is set on a container's first OOM event, ``kill_started``
    when the watcher starts cleaning the container up after it, and
    ``handled`` once that cleanup has ended, whether or not it worked."""

    seen: threading.Event = field(default_factory=threading.Event)
    kill_started: threading.Event = field(default_factory=threading.Event)
    handled: threading.Event = field(default_factory=threading.Event)


@contextmanager
def _oom_watch(docker_path: str, name: str) -> Iterator[_OomEvents]:
    """Kill container ``name`` on its first OOM kill, reporting it in the
    yielded events.

    Docker reports an "oom" event when the container's cgroup records an OOM
    kill, whether from a --memory cap or the host running out of memory.
    """
    oom = _OomEvents()
    kill_deadline = 0.0
    try:
        events = popen(
            [docker_path, "events", "--filter", f"container={name}",
             "--filter", "event=oom", "--format", "{{.Action}}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True,
        )  # fmt: skip
    except OSError as error:
        logging.warning(f"Out-of-memory kills won't be detected: {error}")
        yield oom
        return

    def watch() -> None:
        nonlocal kill_deadline
        assert events.stdout is not None
        # Only the first event matters. Reading on could outlast the caller,
        # who may stop waiting and close the pipe during a slow kill.
        if not events.stdout.readline():
            return
        oom.seen.set()
        # The caller waits for `handled`, so nothing here, not even a
        # failing log handler, may skip setting it.
        try:
            kill_deadline = time.monotonic() + OOM_KILL_WAIT
            oom.kill_started.set()
            try:
                logging.error(f"A process in container {name} ran out of memory.")
            finally:
                _kill_container(docker_path, name)
        finally:
            oom.handled.set()

    watcher = context_thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield oom
    finally:
        terminate_trees([events])
        close_pipes(events)
        # The watcher is a daemon thread and its cleanup (`docker kill`, then
        # `docker rm -f`) isn't repeated by the caller, so a cancelled or
        # interrupted run waits for it, within its budget, before exiting.
        budget = kill_deadline - time.monotonic() if oom.kill_started.is_set() else 0
        watcher.join(timeout=max(0.1, budget))
