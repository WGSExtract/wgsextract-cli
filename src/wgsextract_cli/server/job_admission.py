"""Job leases shared by this user's HTTP and MCP servers on this computer."""

import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import psutil
from platformdirs import user_state_path

from .request_validation import RequestError

_LEASE_NAME = re.compile(r"(job|remove)-([1-9]\d*)-(\d+)-[a-f0-9]+")


def _process_start(pid: int) -> int:
    return int(psutil.Process(pid).create_time() * 1_000_000)


@contextmanager
def job_admission(*, exclusive: bool) -> Iterator[None]:
    directory = user_state_path("wgsextract", appauthor=False) / "server-activity"
    kind = "remove" if exclusive else "job"
    pid = os.getpid()
    marker = directory / f"{kind}-{pid}-{_process_start(pid)}-{secrets.token_hex(8)}"
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        marker.touch(mode=0o600, exist_ok=False)
    except OSError as exc:
        raise RequestError(
            503, "busy", "Could not reserve server job activity."
        ) from exc
    try:
        # Publish before checking. Two conflicting requests cannot both miss
        # the other's marker; a just-starting job may lose admission instead.
        try:
            for other in directory.iterdir():
                match = _LEASE_NAME.fullmatch(other.name)
                if (
                    other == marker
                    or match is None
                    or (not exclusive and match[1] != "remove")
                ):
                    continue
                try:
                    alive = _process_start(int(match[2])) == int(match[3])
                except psutil.NoSuchProcess:
                    alive = False
                except psutil.AccessDenied:
                    alive = True
                if alive and other.exists():
                    raise RequestError(
                        409,
                        "in_use",
                        "Guarded removal requires all local job servers to be idle.",
                    )
                if not alive:
                    other.unlink(missing_ok=True)
        except OSError as exc:
            raise RequestError(
                503, "busy", "Could not check server job activity."
            ) from exc
        yield
    finally:
        with suppress(OSError):
            marker.unlink(missing_ok=True)
