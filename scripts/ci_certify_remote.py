"""Coordinate token-free native certification over registered SSH hosts."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

from scripts.ci_certifications import (
    ARTIFACT_BUILDS,
    MACOS_PR_LAYERS,
    RELEASE_MACOS,
    CertificationTestFailure,
    eligible_macos_jobs,
    gh_api,
    macos_selection_url,
    post_status,
    publish_certification,
)
from scripts.ci_certify import format_layer_summary, validate_head
from scripts.ci_certify_hosts import RemoteHost, hosts_for
from scripts.ci_certify_ssh import (
    RESULT,
    RemoteStillRunning,
    probe_remote,
    stream_remote,
)

REPOSITORY = "WGSExtract/wgsextract-cli"
LOCK_CREATION_FLAGS: int = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


class CertificationInterrupted(ValueError):
    """Interrupt the operation instead of trying the next SSH host."""


# Only literal code enters the remote shell. PR metadata travels as Python data
# over stdin, never as shell arguments (SSH joins its command with spaces).
BOOTSTRAP = r"""
import os
import pathlib
import re
import shutil
import subprocess
import sys

def check_space():
    if shutil.disk_usage(pathlib.Path.cwd()).free < 30 * 1024**3:
        raise ValueError("Remote setup needs 30 GiB free, preserving 25 GiB")

root = pathlib.Path.home() / "src/wgsextract-cli"
os.chdir(root)
check_space()
for key in list(os.environ):
    if key.startswith(("GH_", "GITHUB_", "GIT_")):
        del os.environ[key]
os.environ.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                  GIT_CONFIG_GLOBAL=os.devnull)
os.environ["PATH"] = str(pathlib.Path.home() / ".pixi/bin") + os.pathsep + os.environ["PATH"]
url = "https://github.com/WGSExtract/wgsextract-cli.git"
effective_url = subprocess.check_output(["git", "ls-remote", "--get-url", url],
                                        encoding="utf-8").strip()
http_config = subprocess.run(["git", "config", "--name-only", "--get-regexp",
                              "^http[.]"], capture_output=True, encoding="utf-8")
if effective_url != url or http_config.returncode != 1:
    raise ValueError("Remote checkout must use unmodified public HTTPS without HTTP overrides")
worktree = root / "scratch" / ("certify-" + request["sha"])
prepared_only = request.get("prepared_only", False)
release = request.get("release", False)
build = request["layer"].startswith("macos/")
mac = release or build or request["layer"] == "macos-arm64"
if mac:
    if sys.version_info < (3, 11):
        raise ValueError("Remote macOS certification requires Python 3.11+ as python3")
    os.environ["PATH"] = str(pathlib.Path.home() / ".local/bin") + os.pathsep + os.environ["PATH"]
coordinator = shutil.which("agent-coord")
if mac and not coordinator:
    raise ValueError("Remote macOS certification requires agent-coord")
workers = request["workers"]
default_workers = os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS", "")
# As scripts/ci_worker_lease.py: a lease's own core count is a default, not a choice.
leased = (default_workers == os.environ.get("COMPUTE_LEASE_CORES")
          and os.environ.get("COMPUTE_LEASE_MEM", "").isdecimal())
if workers is None and not leased:
    try:
        workers = int(default_workers)
    except ValueError:
        pass
cores = workers or 4
if release and request["layer"] in {"macos_aligners.yml", "macos_deepvariant.yml"}:
    # One CMake job can spawn HTSlib's make -j4 while other jobs keep running.
    cores += 3
mem = request.get("mem", "8G")
if not isinstance(mem, str) or not re.fullmatch(r"[1-9]\d{0,3}[GM]", mem):
    raise ValueError(f"Invalid remote certification memory lease: {mem!r}")
resources = ["--cores", str(cores), "--mem", mem,
             "--lock", "wgsextract-certification", "--label", "remote certification"]
if prepared_only:
    if not worktree.is_dir():
        raise ValueError("Remote certification checkout is not prepared; use hosted CI")
    if coordinator:
        subprocess.run([coordinator, "check", *resources], check=True,
                       stdin=subprocess.DEVNULL, timeout=10)
for revision in dict.fromkeys((request["sha"], request["base"])):
    subprocess.run(["git", "-c", "credential.helper=", "fetch", "--no-tags",
                    url, revision], check=True, stdin=subprocess.DEVNULL)
if not worktree.exists():
    subprocess.run(["git", "worktree", "add", "--detach",
                    str(worktree), request["sha"]], check=True)
os.chdir(worktree)
check_space()
head = subprocess.check_output(["git", "rev-parse", "HEAD"], encoding="utf-8").strip()
dirty = subprocess.check_output(
    ["git", "status", "--porcelain", "--untracked-files=all"], encoding="utf-8")
if head != request["sha"] or dirty:
    raise ValueError("Remote checkout is dirty or HEAD changed before execution")
if workers is None:
    try:
        source = pathlib.Path("scripts/ci_certify_remote_worker.py").read_text(encoding="utf-8")
    except OSError:
        source = ""
    workers = "auto" if "AUTO_WORKERS_PROTOCOL = 1" in source.splitlines() else 4
    if workers == 4:
        print("Older certification worker: retaining its four-worker default.", flush=True)
worker_args = ["scripts/ci_certify_remote_worker.py", request["sha"],
               request["base"], request["layer"], request["platform"], str(workers)]
pixi_args = ["--locked", "-e", "dev"] if build else ["--no-install"]
command = ["pixi", "run", *pixi_args, "python", "-I", "-X", "utf8", *worker_args]
if release:
    command = [sys.executable, "-I", "-X", "utf8", "-u", *worker_args, "--release"]
    if request["weights_url"]:
        command += ["--weights-url", request["weights_url"]]
if prepared_only:
    command.append("--prepared-only")
if coordinator:
    wait = ["--max-wait", "0"] if prepared_only else []
    command = [coordinator, "run", *resources, *wait, "--", *command]
sys.exit(subprocess.run(command, stdin=subprocess.DEVNULL).returncode)
"""


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def remote_layer(
    repository: str,
    pr: dict[str, Any],
    sha: str,
    name: str,
    workers: int | None,
    host: RemoteHost,
    *,
    prepared_only: bool = False,
) -> tuple[str, str]:
    if repository != REPOSITORY or name not in {host.platform, "generic"}:
        raise ValueError("Unsupported remote certification repository/layer")
    code, result, log = remote_result(
        host, sha, pr["base"]["sha"], name, workers, prepared_only=prepared_only
    )
    current = gh_api(f"repos/{repository}/pulls/{pr['number']}")
    validate_head(current, sha, repository)
    if current["base"]["sha"] != pr["base"]["sha"]:
        raise ValueError("PR base changed during remote certification")
    verify_remote_result(code, result, log, host)
    digest = hashlib.sha256(log.read_bytes()).hexdigest()
    count = _non_negative_int(result.get("pytest_count"))
    duration = _non_negative_int(result.get("duration_s"))
    if count is not None and duration is not None and (count or name != RELEASE_MACOS):
        summary = format_layer_summary(host.alias, count, duration, digest)
        if len(summary) <= 140:
            return summary, str(log)
    if name == RELEASE_MACOS:
        raise ValueError(f"Missing or malformed native macOS test evidence; see {log}")
    return f"{host.alias} sha256:{digest}", str(log)


def remote_result(
    host: RemoteHost,
    sha: str,
    base: str,
    name: str,
    workers: int | None,
    *,
    prepared_only: bool = False,
    release: bool = False,
    weights_url: str = "",
) -> tuple[int, dict[str, Any], Path]:
    if not all(re.fullmatch(r"[a-f0-9]{40}", revision) for revision in (sha, base)):
        raise ValueError("Remote certification needs full commit SHAs")
    request = {
        "sha": sha,
        "base": base,
        "layer": name,
        "platform": host.platform,
        "workers": workers,
        "mem": host.lease_memory,
        "prepared_only": prepared_only,
        "release": release,
        "weights_url": weights_url,
    }
    script = f"request = {request!r}\n" + BOOTSTRAP
    directory = Path("out/certify") / sha / f"remote-{host.alias}" / name
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / ("release.log" if release else "run.log")
    code, message = stream_remote(host, script, log)
    if not message:
        raise ValueError(f"Remote transport/setup refused (exit {code}); see {log}")
    result: dict[str, Any] = json.loads(message.removeprefix(RESULT))
    if (
        result.get("sha_before") != sha
        or result.get("sha_after") != sha
        or result.get("base") != base
        or result.get("release", False) is not release
        or result.get("platform") != host.platform
        or result.get("layer") != name
    ):
        raise ValueError(f"Remote SHA/platform binding failed; see {log}")
    return code, result, log


def verify_remote_result(
    code: int, result: dict[str, Any], log: Path, host: RemoteHost
) -> None:
    if code == 1 and result.get("state") == "failure":
        raise CertificationTestFailure(code, ["ssh", host.alias])
    if code or result.get("state") != "success":
        raise ValueError(f"Remote certification refused; see {log}")


def remote_release_layer(
    sha: str, name: str, workers: int | None, host: RemoteHost, *, weights_url: str = ""
) -> tuple[str, str]:
    from scripts.ci_release_gate import MACOS_BUILD_GATES

    if host.platform != RELEASE_MACOS or name not in (
        RELEASE_MACOS,
        *MACOS_BUILD_GATES,
    ):
        raise ValueError("Unsupported macOS release certification platform/layer")
    code, result, log = remote_result(
        host, sha, sha, name, workers, release=True, weights_url=weights_url
    )
    verify_remote_result(code, result, log, host)
    summary = result.get("summary")
    if not isinstance(summary, str) or not summary:
        raise ValueError(f"Missing remote macOS build or test evidence; see {log}")
    return summary, str(log)


def build_summary(alias: str, duration: int, log: Path, artifact: str) -> str:
    def encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    with log.open("rb") as stream:
        log_hash = encode(hashlib.file_digest(stream, "sha256").digest())
    art = "-" if artifact == "-" else encode(bytes.fromhex(artifact))
    return f"{alias[:24]} {duration}s sha256:log={log_hash} art={art}"


def remote_build(
    repository: str,
    pr: dict[str, Any],
    sha: str,
    workflow: str,
    workers: int | None,
    host: RemoteHost,
) -> tuple[str, str]:
    if host.platform != RELEASE_MACOS or repository != REPOSITORY:
        raise ValueError("PR builds require a registered native macOS ARM64 host")
    base = pr["base"]["sha"]
    start = time.monotonic()
    code, result, log = remote_result(
        host, sha, base, MACOS_PR_LAYERS[workflow], workers
    )
    verify_remote_result(code, result, log, host)
    artifact = result.get("artifact")
    pattern = r"[a-f0-9]{64}" if workflow in ARTIFACT_BUILDS else "-"
    if not isinstance(artifact, str) or not re.fullmatch(pattern, artifact):
        raise ValueError(f"Missing or malformed macOS build evidence; see {log}")
    current = gh_api(f"repos/{repository}/pulls/{pr['number']}")
    validate_head(current, sha, repository)
    if current["base"]["sha"] != base:
        raise ValueError("PR base changed during macOS build")
    duration = int(time.monotonic() - start)
    return build_summary(host.alias, duration, log, artifact), str(log)


def acquire_host_lock(alias: str) -> None:
    subprocess.run(
        [
            "agent-coord",
            "lock",
            alias,
            "--reason",
            "remote certification",
            "--pid",
            str(os.getpid()),
        ],
        check=True,
        start_new_session=sys.platform != "win32",
        creationflags=LOCK_CREATION_FLAGS,
    )


@contextmanager
def available_host(hosts: list[RemoteHost]) -> Iterator[RemoteHost]:
    refused = []
    for host in hosts:
        locked = False
        try:
            try:
                probe_remote(host)
                interrupted: list[int] = []

                def defer(
                    signum: int, frame: Any, pending: list[int] = interrupted
                ) -> None:
                    pending.append(signum)

                # Learn whether the coordinator granted the lock before acting
                # on a signal delivered while the command was in flight.
                previous = signal.signal(signal.SIGTERM, defer)
                previous_int = signal.signal(signal.SIGINT, defer)
                try:
                    acquire_host_lock(host.alias)
                    locked = True
                finally:
                    signal.signal(signal.SIGINT, previous_int)
                    signal.signal(signal.SIGTERM, previous)
                    if interrupted:
                        raise CertificationInterrupted(
                            f"Certification interrupted by signal {interrupted[0]}"
                        )
            except CertificationInterrupted:
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                refused.append(f"{host.alias}: {error}")
                continue
            yield host
        except RemoteStillRunning:
            locked = False
            raise
        finally:
            if locked:
                subprocess.run(["agent-coord", "unlock", host.alias], check=True)
        return
    raise ValueError("No available certification host:\n" + "\n".join(refused))


@contextmanager
def remote_certification_host(hosts: list[RemoteHost]) -> Iterator[RemoteHost]:
    def interrupted(signum: int, frame: Any) -> None:
        raise CertificationInterrupted(f"Certification interrupted by signal {signum}")

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        with available_host(hosts) as host:
            yield host
    finally:
        signal.signal(signal.SIGTERM, previous)


def refused_builds(workflows: list[str]) -> str:
    return "macOS builds not certified: " + ", ".join(workflows)


def certify_remote(
    repository: str, pr: dict[str, Any], sha: str, args: argparse.Namespace
) -> None:
    if repository != REPOSITORY:
        raise ValueError("Unsupported remote certification repository")
    hosts = hosts_for(args.remote, args.remote_config)
    builds = getattr(args, "builds", None)
    requested = set(builds or ())
    if (
        hosts[0].platform == RELEASE_MACOS
        and not args.generic_only
        and (not builds or args.platform_only)
    ):
        requested.add(RELEASE_MACOS)
    if requested:
        refused = requested - eligible_macos_jobs(
            repository, pr["base"]["sha"], sha, gh_api
        )
        if refused:
            raise ValueError(
                "Mac setup or workflow changed or unverifiable; use hosted CI for "
                + ", ".join(sorted(refused))
            )
    summaries = []
    failed: list[str] = []

    with remote_certification_host(hosts) as host:
        if builds:
            if host.platform != RELEASE_MACOS:
                raise ValueError("PR builds require native macOS ARM64")
            for workflow in dict.fromkeys(builds):
                layer = MACOS_PR_LAYERS[workflow]
                if failed:
                    # A moved head or base invalidates every later build too.
                    current = gh_api(f"repos/{repository}/pulls/{pr['number']}")
                    validate_head(current, sha, repository)
                    if current["base"]["sha"] != pr["base"]["sha"]:
                        raise ValueError("PR base changed during macOS builds")
                try:
                    summary, log = publish_certification(
                        repository,
                        sha,
                        layer,
                        partial(
                            remote_build,
                            repository,
                            pr,
                            sha,
                            workflow,
                            args.workers,
                            host,
                        ),
                    )
                except (RemoteStillRunning, CertificationInterrupted):
                    raise
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    failed.append(workflow)
                    print(
                        f"{layer}: not certified ({error}); hosted CI covers this job",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                print(f"{layer}: {summary} (log {log})", flush=True)
            if not args.platform_only:
                if failed:
                    raise ValueError(refused_builds(failed))
                return
        layers = ([] if args.generic_only else [host.platform]) + (
            [] if args.platform_only else ["generic"]
        )
        for name in layers:

            def operation(name: str = name) -> tuple[str, str]:
                return remote_layer(
                    repository,
                    pr,
                    sha,
                    name,
                    args.workers,
                    host,
                    prepared_only=args.prepared_only or bool(builds),
                )

            post = post_status
            if name == RELEASE_MACOS:
                post = partial(
                    post_status,
                    target_url=macos_selection_url(repository, pr["base"]["sha"], sha),
                )
            summary, log = publish_certification(repository, sha, name, operation, post)
            summaries.append(f"{name}: {summary} (log `{log}`)")
    subprocess.run(
        [
            "gh",
            "pr",
            "comment",
            str(pr["number"]),
            "--body",
            f"(AI): remotely self-certified `{sha}` — " + "; ".join(summaries),
        ],
        check=True,
    )
    if failed:
        raise ValueError(refused_builds(failed))
