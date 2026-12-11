"""Observe consent-sensitive Python I/O independently of the job's approval checks.

This does not trace native subprocesses, stat calls, or pre-opened descriptors.
Descriptor-relative opens are resolved on Linux (procfs) and macOS.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any
from unittest.mock import patch

from wgsextract_cli.core.paths import is_cloud_offline_path


@dataclass
class ConsentAccess:
    opened_paths: set[Path] = field(default_factory=set)
    fetched_urls: set[str] = field(default_factory=set)
    deleted_paths: set[Path] = field(default_factory=set)

    def assert_disclosed(
        self,
        *,
        paths: Iterable[Path] = (),
        urls: Iterable[str] = (),
        deletions: Iterable[Path] = (),
    ) -> None:
        extra_paths = self.opened_paths - {path.resolve() for path in paths}
        extra_urls = self.fetched_urls.difference(urls)
        extra_deletions = self.deleted_paths - {_deletion_path(p) for p in deletions}
        assert not (extra_paths or extra_urls or extra_deletions), (
            f"Undisclosed job access: paths={sorted(map(str, extra_paths))}, "
            f"urls={sorted(extra_urls)}, deletions={sorted(map(str, extra_deletions))}"
        )


_active: ConsentAccess | None = None
_deletion_roots: tuple[Path, ...] = ()
_installed = False
_open_dir_fd: ContextVar[int | None] = ContextVar("_open_dir_fd", default=None)


def _directory_path(dir_fd: int) -> Path:
    if sys.platform == "darwin":
        import fcntl

        data = fcntl.fcntl(dir_fd, fcntl.F_GETPATH, bytes(1024))
        return Path(os.fsdecode(data.split(b"\0", 1)[0]))
    return Path(os.readlink(f"/proc/self/fd/{dir_fd}"))


def _deletion_path(path: Path) -> Path:
    # Unlink removes the directory entry, not its symlink target.
    return path.parent.resolve() / path.name


def _audit_access(event: str, args: tuple[Any, ...]) -> None:
    if _active is None:
        return
    if event == "open":
        dir_fd = _open_dir_fd.get()
    elif _deletion_roots and event in {"os.remove", "os.unlink", "os.rmdir"}:
        dir_fd = None if args[1] == -1 else args[1]
    else:
        return
    if not isinstance(args[0], (str, bytes)):
        return
    path = Path(os.fsdecode(args[0]))
    if dir_fd is not None and not path.is_absolute():
        try:
            path = _directory_path(dir_fd) / path
        except OSError:
            # Never attribute an unresolved descriptor to the working directory.
            return
    if event == "open":
        if is_cloud_offline_path(path):
            _active.opened_paths.add(path.resolve())
    else:
        path = _deletion_path(path)
        if any(root == path or root in path.parents for root in _deletion_roots):
            _active.deleted_paths.add(path)


@contextmanager
def record_consent_access(
    *, deletion_roots: Iterable[Path] = ()
) -> Iterator[ConsentAccess]:
    """Record cloud-placeholder opens, HTTP requests, and deletion attempts.

    Deletions are opt-in and scoped to the supplied roots, so internal job
    scratch cleanup need not be included in the user-facing disclosure.

    HTTPConnection is below urllib's policy check, so a rejected redirect is
    not mistaken for a fetch. Worker tests use a dedicated process or run one
    in-process job at a time.
    """
    global _active, _deletion_roots, _installed
    assert _active is None, "Consent recording is process-wide"
    if not _installed:
        sys.addaudithook(_audit_access)
        _installed = True
    recorder = ConsentAccess()
    putrequest = HTTPConnection.putrequest
    open_file = os.open

    def open_with_dir_fd(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is None:
            return open_file(path, flags, mode)
        # The audit event runs before the open but omits dir_fd. Convert any
        # path-like object first so its own I/O cannot inherit this descriptor.
        name = os.fspath(path)
        token = _open_dir_fd.set(dir_fd)
        try:
            return open_file(name, flags, mode, dir_fd=dir_fd)
        finally:
            _open_dir_fd.reset(token)

    def record_request(
        connection: HTTPConnection, method: str, target: str, **kwargs: Any
    ) -> None:
        putrequest(connection, method, target, **kwargs)
        if method == "CONNECT":
            return
        if target.startswith(("http://", "https://")):
            recorder.fetched_urls.add(target)
        else:
            tls = isinstance(connection, HTTPSConnection)
            host = connection._tunnel_host or connection.host
            port = (
                connection._tunnel_port if connection._tunnel_host else connection.port
            )
            host = f"[{host}]" if ":" in host else host
            authority = host if port == (443 if tls else 80) else f"{host}:{port}"
            recorder.fetched_urls.add(
                f"{'https' if tls else 'http'}://{authority}{target}"
            )

    supports_dir_fd = os.supports_dir_fd
    if open_file in supports_dir_fd:
        supports_dir_fd = supports_dir_fd | {open_with_dir_fd}
    _deletion_roots = tuple(root.resolve() for root in deletion_roots)
    _active = recorder
    try:
        with (
            patch.object(HTTPConnection, "putrequest", record_request),
            patch.object(os, "open", open_with_dir_fd),
            patch.object(os, "supports_dir_fd", supports_dir_fd),
        ):
            yield recorder
    finally:
        _active = None
        _deletion_roots = ()
