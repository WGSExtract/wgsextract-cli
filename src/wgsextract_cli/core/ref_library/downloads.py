from __future__ import annotations

import dataclasses
import errno
import ftplib
import io
import json
import logging
import os
import queue
import re
import selectors
import shutil
import socket
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from email.message import Message
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse, urlsplit
from urllib.request import Request

from wgsextract_cli.core import download_progress, operation_signals
from wgsextract_cli.core.atomic_output import (
    output_publication_scope,
    publication_lock,
    publish_output_set,
)
from wgsextract_cli.core.cancellable_http import (
    RedirectRefused,
    cancellable_http,
    http_response,
)
from wgsextract_cli.core.cancellable_http import open_http as urlopen
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dev_download_cache import (
    restore_cached_download,
    store_download_in_dev_cache,
)
from wgsextract_cli.core.download_progress import (
    DownloadCancelled,
    DownloadIncomplete,
    FtpTarget,
    copy_response_to_file,
    parse_ftp_url,
    redact_urls,
    require_download_url,
    retryable_http_status,
)
from wgsextract_cli.core.errors import NetworkRestricted
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.network_policy import require_download, require_network
from wgsextract_cli.core.online_only import reference_read, reference_sha256
from wgsextract_cli.core.pinned_folder import (
    StagedPathError,
    open_staged,
    require_held,
)
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.policy import load_default_policy

from . import segmented
from .bgzf_repair import repair_bgzf
from .download_manifest import (
    ManifestMismatch,
    manifest_path,
    publish_first_use,
    recorded_sha256,
    stream_digest,
    warn_unpinned,
)
from .download_resume import bind_single_partial, read_source, write_source
from .download_sha256 import checksum_filename, verify_sha256
from .segmented import PARTIAL_LABEL, range_start


class CancelEvent(Protocol):
    def is_set(self) -> bool: ...


ProgressCallback = Callable[[int, int, float], None]
ChecksumVerifier = Callable[[Path], None]
_CommitStaged = Callable[[str, segmented.Revision], bool]

_STORAGE_LIMITS = load_default_policy().limits.storage
# Socket timeout (seconds) for stalled connections; not a cap on total download time.
DOWNLOAD_TIMEOUT_SECONDS = _STORAGE_LIMITS.download_timeout_seconds
# Attempts at one URL: an interrupted transfer resumes where it stopped.
DOWNLOAD_ATTEMPTS = _STORAGE_LIMITS.download_attempts
# Failures that leave a usable .partial behind.
_RESUMABLE = (DownloadIncomplete, IncompleteRead, TimeoutError, ConnectionError)
_MAX_RELEASE_METADATA = 4 * 1024 * 1024
_FTP_CANCEL_POLL_SECONDS = 0.1
_FTP_MDTM_REPLY_RE = re.compile(r"213\s+(\S+)")
_CONNECT_PENDING_ERRNOS = frozenset(
    {
        errno.EINPROGRESS,
        errno.EWOULDBLOCK,
        errno.EALREADY,
        errno.EINTR,
        getattr(errno, "WSAEWOULDBLOCK", 10035),
        getattr(errno, "WSAEINPROGRESS", 10036),
    }
)


def _validate_ftp_request(url: str) -> FtpTarget:
    """Validate FTP URL syntax and enforce public_http_origins scope."""
    target = parse_ftp_url(url)
    approved_origins = current().public_http_origins
    if approved_origins is not None:
        if target.username is not None or target.password is not None:
            raise NetworkRestricted(
                "This request with embedded URL credentials is outside the "
                "approved public download."
            )
        if target.origin not in approved_origins:
            raise NetworkRestricted(
                f"This request to {target.origin} is outside the approved "
                "public download."
            )
    return target


def _ftp_check_cancel(cancel_event: CancelEvent | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled("Download cancelled by user.")
    try:
        operation_signals.checkpoint()
    except operation_signals.Cancelled as exc:
        raise DownloadCancelled(str(exc)) from exc


def _connect_cancellable_tcp(
    host: str,
    port: int,
    deadline: float,
    cancel_event: CancelEvent | None,
    *,
    on_socket: Callable[[socket.socket | None], None],
) -> socket.socket:
    """Open a TCP socket while honoring cancellation during connect waits."""
    _ftp_check_cancel(cancel_event)
    # getaddrinfo has no timeout; bound the caller's wait, not the OS resolver.
    from wgsextract_cli.core.execution_context import context_thread

    resolved: queue.Queue[Any] = queue.Queue(maxsize=1)

    def resolve() -> None:
        try:
            resolved.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception as error:
            resolved.put(error)

    context_thread(target=resolve, daemon=True).start()
    while True:
        _ftp_check_cancel(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("FTP connection timed out.")
        try:
            addresses = resolved.get(timeout=min(_FTP_CANCEL_POLL_SECONDS, remaining))
            break
        except queue.Empty:
            continue
    if isinstance(addresses, Exception):
        raise addresses
    last_error: OSError = OSError("No address found for FTP connection")
    for family, kind, proto, _, address in addresses:
        _ftp_check_cancel(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("FTP connection timed out.")
        sock = socket.socket(family, kind, proto)
        on_socket(sock)
        try:
            sock.setblocking(False)
            code = sock.connect_ex(address)
            if code in (0, errno.EISCONN):
                sock.setblocking(True)
                return sock
            if code not in _CONNECT_PENDING_ERRNOS:
                last_error = OSError(code, os.strerror(code))
                on_socket(None)
                sock.close()
                continue
            with selectors.DefaultSelector() as selector:
                selector.register(sock, selectors.EVENT_WRITE)
                while True:
                    _ftp_check_cancel(cancel_event)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("FTP connection timed out.")
                    wait = (
                        min(_FTP_CANCEL_POLL_SECONDS, remaining)
                        if cancel_event is not None
                        else remaining
                    )
                    if not selector.select(wait):
                        continue
                    err_code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err_code == 0:
                        sock.setblocking(True)
                        return sock
                    last_error = OSError(err_code, os.strerror(err_code))
                    break
            on_socket(None)
            sock.close()
        except BaseException:
            on_socket(None)
            with suppress(OSError):
                sock.close()
            raise
    raise last_error


class _FtpPollingRawIO(io.RawIOBase):
    """Control-socket reader that checks cancellation while waiting for replies."""

    def __init__(
        self,
        sock: socket.socket,
        timeout: float,
        cancel_event: CancelEvent | None,
    ) -> None:
        self._sock = sock
        self._timeout = timeout
        self._cancel_event = cancel_event

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        deadline = time.monotonic() + self._timeout
        while True:
            _ftp_check_cancel(self._cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("FTP control connection timed out.")
            self._sock.settimeout(min(_FTP_CANCEL_POLL_SECONDS, remaining))
            try:
                count = self._sock.recv_into(buffer)
            except TimeoutError:
                continue
            except OSError:
                _ftp_check_cancel(self._cancel_event)
                raise
            if count == 0:
                _ftp_check_cancel(self._cancel_event)
            return count


class _CancellableFTP(ftplib.FTP):
    """Passive-only FTP client that registers sockets before greeting/transfer waits."""

    def __init__(
        self,
        *,
        timeout: float,
        cancel_event: CancelEvent | None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.set_pasv(True)
        self._cancel_event = cancel_event
        self._sock_lock = threading.Lock()
        self._active_sockets: dict[str, socket.socket | None] = {
            "ctrl": None,
            "data": None,
        }
        self._unregister: Callable[[], None] | None = None
        on_cancel = getattr(cancel_event, "on_cancel", None)
        if callable(on_cancel):
            self._unregister = on_cancel(self.abort_sockets)

    def set_watched_socket(self, kind: str, sock: socket.socket | None) -> None:
        with self._sock_lock:
            self._active_sockets[kind] = sock

    def abort_sockets(self) -> None:
        with self._sock_lock:
            sockets = [s for s in self._active_sockets.values() if s is not None]
        for sock in sockets:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def _connect_socket(
        self, kind: str, host: str, port: int, timeout: float
    ) -> socket.socket:
        deadline = time.monotonic() + timeout
        sock = _connect_cancellable_tcp(
            host,
            port,
            deadline,
            self._cancel_event,
            on_socket=lambda s: self.set_watched_socket(kind, s),
        )
        try:
            sock.settimeout(timeout)
            self.set_watched_socket(kind, sock)
            _ftp_check_cancel(self._cancel_event)
            return sock
        except BaseException:
            self.set_watched_socket(kind, None)
            with suppress(OSError):
                sock.close()
            raise

    def connect(
        self,
        host: str = "",
        port: int = 0,
        timeout: float = -999,
        source_address: tuple[str, int] | None = None,
    ) -> str:
        if host != "":
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if self.timeout is not None and not self.timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        if source_address is not None:
            self.source_address = source_address
        sys.audit("ftplib.connect", self, self.host, self.port)
        effective_timeout = (
            DOWNLOAD_TIMEOUT_SECONDS if self.timeout is None else self.timeout
        )
        self.sock = self._connect_socket(
            "ctrl", self.host, self.port, effective_timeout
        )
        self.af = self.sock.family
        self.file = (
            io.TextIOWrapper(
                io.BufferedReader(
                    _FtpPollingRawIO(self.sock, effective_timeout, self._cancel_event)
                ),
                encoding=self.encoding,
                newline="\n",
            )
            if self._cancel_event is not None
            else self.sock.makefile("r", encoding=self.encoding)
        )
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(
        self, cmd: str, rest: int | str | None = None
    ) -> tuple[socket.socket, int | None]:
        _ftp_check_cancel(self._cancel_event)
        host, port = self.makepasv()
        effective_timeout = (
            DOWNLOAD_TIMEOUT_SECONDS if self.timeout is None else self.timeout
        )
        conn = self._connect_socket("data", host, port, effective_timeout)
        try:
            if rest is not None:
                self.sendcmd(f"REST {rest}")
            resp = self.sendcmd(cmd)
            if resp[0] == "2":
                resp = self.getresp()
            if resp[0] != "1":
                raise ftplib.error_reply(resp)
        except BaseException:
            self.set_watched_socket("data", None)
            with suppress(OSError):
                conn.close()
            raise
        size = ftplib.parse150(resp) if resp[:3] == "150" else None
        return conn, size

    def close(self) -> None:
        if self._unregister is not None:
            self._unregister()
            self._unregister = None
        self.set_watched_socket("data", None)
        self.set_watched_socket("ctrl", None)
        super().close()


def _is_strong_ftp_mdtm(mdtm: str, *, now: datetime | None = None) -> bool:
    """An FTP MDTM token is strong for unpinned REST resume when it carries
    sub-second precision or is strictly older than 60 seconds (RFC 9110
    section 8.8.2.2 weak-vs-strong timestamp rule), preventing same-second
    upstream rewrites from splicing mixed bytes."""
    if not mdtm:
        return False
    if "." in mdtm:
        return True
    try:
        modified = datetime.strptime(mdtm[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return False
    current = now if now is not None else datetime.now(UTC)
    return (current - modified).total_seconds() >= 60.0


def _ftp_mdtm_token(ftp: ftplib.FTP, remote_path: str) -> str:
    """Query FTP MDTM (RFC 3659) and preserve full normalized fractional precision."""
    try:
        resp = ftp.sendcmd(f"MDTM {remote_path}")
    except (ftplib.error_perm, ftplib.error_reply):
        return ""
    match = _FTP_MDTM_REPLY_RE.fullmatch(resp.strip())
    if not match:
        return ""
    return segmented.normalize_ftp_mdtm(match.group(1))


class _FtpSocketResponse:
    """Adapt an FTP passive data socket to ``copy_response_to_file``."""

    def __init__(
        self,
        sock: socket.socket,
        headers: Message,
        *,
        timeout: float,
        cancel_event: CancelEvent | None,
        max_bytes: int | None = None,
    ) -> None:
        self._sock = sock
        self._headers = headers
        self._timeout = timeout
        self._cancel_event = cancel_event
        self._max_bytes = max_bytes
        self._received = 0

    def info(self) -> Message:
        return self._headers

    def read(self, size: int = -1) -> bytes:
        read_size = size if size > 0 else 1024 * 256
        if self._max_bytes is not None:
            allowed = max(0, self._max_bytes - self._received)
            # Read at most one byte past allowed so excess data is detected
            # before any excess bytes are written to disk.
            read_size = min(read_size, allowed + 1)
        deadline = time.monotonic() + self._timeout
        while True:
            _ftp_check_cancel(self._cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("FTP data connection timed out.")
            wait = (
                min(_FTP_CANCEL_POLL_SECONDS, remaining)
                if self._cancel_event is not None
                else remaining
            )
            self._sock.settimeout(wait)
            try:
                chunk = self._sock.recv(read_size)
            except TimeoutError:
                if self._cancel_event is None:
                    raise
                continue
            except OSError:
                _ftp_check_cancel(self._cancel_event)
                raise
            if not chunk:
                _ftp_check_cancel(self._cancel_event)
                return b""
            if (
                self._max_bytes is not None
                and self._received + len(chunk) > self._max_bytes
            ):
                raise WGSExtractError(
                    f"FTP transfer exceeded reported size "
                    f"(expected {self._max_bytes} bytes)"
                )
            self._received += len(chunk)
            return chunk


class DownloadChecksumError(WGSExtractError):
    """A caller-supplied checksum rejected the staged file."""


def resolve_github_release_asset_sha256(
    url: str, *, cancel_event: CancelEvent | None = None
) -> str | None:
    """Return GitHub's sha256 digest for a release asset URL, if applicable."""
    parsed = urlparse(url)
    if (parsed.hostname or "").rstrip(".") != "github.com":
        return None

    parts = [unquote(part) for part in parsed.path.strip("/").split("/")]
    tagged = parts[2:4] == ["releases", "download"]
    latest = parts[2:5] == ["releases", "latest", "download"]
    if not tagged and not latest:
        return None
    if len(parts) < 6 or (latest and len(parts) != 6):
        raise ValueError("Invalid GitHub release asset URL path.")
    owner, repo = parts[:2]
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", owner)
        or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", repo)
        or repo in {".", ".."}
    ):
        raise ValueError("Invalid owner or repository in GitHub release asset URL.")
    tag = "/".join(parts[4:-1])
    asset_name = parts[-1]
    if tagged and (
        any(part in {"", ".", ".."} for part in tag.split("/"))
        or re.search(r"[\\%?#\s\x00-\x1f\x7f]", tag)
    ):
        raise ValueError("Invalid tag in GitHub release asset URL.")
    if not asset_name or re.search(r"[/\\\x00-\x1f\x7f]", asset_name):
        raise ValueError("Invalid filename in GitHub release asset URL.")
    suffix = f"tags/{quote(tag, safe='')}" if tagged else "latest"
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/{suffix}"

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "wgsextract-cli",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    github_token = (
        os.environ.get("GITHUB_TOKEN")
        if current().public_http_origins is None
        else None
    )
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    require_network("GitHub release checksum lookup", large=False)
    req = Request(api_url, headers=headers)
    opened = (
        http_response(req, timeout=30, allow_cross_origin=False, cancel=cancel_event)
        if cancel_event is not None
        else urlopen(req, timeout=30, allow_cross_origin=False)
    )
    with opened as response:
        payload = response.read(_MAX_RELEASE_METADATA + 1)
    if len(payload) > _MAX_RELEASE_METADATA:
        raise ValueError("GitHub release metadata exceeded the response size limit.")
    release = json.loads(payload)
    if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
        raise ValueError("Unexpected GitHub release metadata; expected an assets list.")

    for asset in release["assets"]:
        if not isinstance(asset, dict) or asset.get("name") != asset_name:
            continue
        digest = str(asset.get("digest", ""))
        match = re.fullmatch(r"(?i)sha256:([a-f0-9]{64})", digest)
        if not match:
            raise ValueError(
                f"GitHub release asset {asset_name} did not include a sha256 digest."
            )
        return match.group(1).lower()

    raise ValueError(
        f"GitHub release asset metadata was not found for {asset_name} at {api_url}."
    )


def verify_download_sha256(path: str, expected_sha256: str | None) -> bool:
    """Verify a downloaded file against an expected SHA-256 digest."""
    return verify_sha256(path, expected_sha256)


def download_file(
    url: str,
    dest: str,
    progress_callback: ProgressCallback | None = None,
    cancel_event: CancelEvent | None = None,
    *,
    expected_sha256: str | None = None,
    resolve_release_digest: bool = True,
    use_cache: bool = True,
    use_mirrors: bool = True,
    large: bool = True,
    verify_checksum: ChecksumVerifier | None = None,
    manifest_for: Path | None = None,
    refresh_mutable: bool = False,
    stage_for: Path | None = None,
) -> bool:
    """Check a pin or an external verifier; otherwise record first-use trust.

    An external verifier must raise on mismatch. It runs on staged bytes
    before replacement, so its messages should use the destination's name,
    not the path it receives. Installers that transform source bytes
    may give their raw download a separate manifest key. Only explicit refresh
    of a catalogued mutable source may replace an observed digest. Use
    ``stage_for`` to keep the installed file's resume key and read its digest,
    but leave any new manifest beside ``dest`` for the caller to publish.
    """
    require_download(Path(dest).name)
    if cancel_event is None:
        cancel_event = current().cancel
    require_download_url(url, "download URL")
    if urlsplit(url).scheme == "ftp":
        _validate_ftp_request(url)
    if expected_sha256 is not None and not re.fullmatch(
        r"[a-fA-F0-9]{64}", expected_sha256
    ):
        raise WGSExtractError("Expected SHA256 must contain exactly 64 hex digits.")
    partial_dest = str(stage_for or dest) + ".partial"

    def checkpoint() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled(f"Download cancelled for {Path(dest).name}.")

    try:
        Path(partial_dest).parent.mkdir(parents=True, exist_ok=True)
        with publication_lock(Path(partial_dest), checkpoint=checkpoint):
            return _download_with_policy(
                url, dest, partial_dest, progress_callback, cancel_event,
                expected_sha256, resolve_release_digest, use_cache, use_mirrors, large,
                verify_checksum, manifest_for or stage_for or Path(dest),
                refresh_mutable, stage_for,
            )  # fmt: skip
    except DownloadCancelled:
        return False
    except OSError as exc:
        logging.error("Download error: %s", redact_urls(str(exc), sources=(url,)))
        return False


def _download_with_policy(
    url: str, dest: str, partial_dest: str, progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None, expected_sha256: str | None,
    resolve_release_digest: bool, use_cache: bool, use_mirrors: bool, large: bool,
    verify_checksum: ChecksumVerifier | None, manifest_for: Path,
    refresh_mutable: bool, stage_for: Path | None,
) -> bool:  # fmt: skip
    from wgsextract_cli.core.resource_mirrors import (
        download_mirror,
        mirror_for,
        resources,
    )

    entry = mirror_for(url) if use_mirrors else None
    refresh = bool(
        refresh_mutable
        and entry
        and entry.get("upstream_mutable")
        and expected_sha256 is None
        and verify_checksum is None
    )
    if entry and expected_sha256 is None and not entry.get("upstream_mutable", False):
        expected_sha256 = entry["sha256"]
    try:
        observed = recorded_sha256(manifest_for, url=url)
        if observed and expected_sha256 and observed != expected_sha256.lower():
            raise WGSExtractError(
                f"The pinned SHA-256 differs from the first-use digest for {dest}. "
                "Use a new destination for different bytes."
            )
    except OnlineOnlyError:
        raise
    except WGSExtractError as exc:
        logging.error("%s", exc)
        return False
    if not refresh:
        expected_sha256 = expected_sha256 or observed
    if (
        use_cache
        and verify_checksum is None
        and expected_sha256
        and _restore_download(url, dest, partial_dest, expected_sha256.lower())
    ):
        if observed:
            warn_unpinned(manifest_for, observed)
        return True
    if entry:
        if Path(partial_dest).exists():
            logging.info(
                "Resuming upstream partial for %s; skipping mirror.", entry["id"]
            )
        elif download_mirror(
            entry,
            dest,
            progress_callback,
            cancel_event,
            expected_sha256,
            use_cache,
            large=large,
            verify=verify_checksum,
            resume_for=str(stage_for) if stage_for is not None else None,
        ):
            if refresh and stage_for is None:
                # The catalog independently verified this snapshot.
                manifest_path(manifest_for).unlink(missing_ok=True)
            elif observed and not refresh:
                warn_unpinned(manifest_for, observed)
            return True
        if cancel_event and cancel_event.is_set():
            return False
    ok = _download_file(
        url,
        dest,
        partial_dest,
        progress_callback,
        cancel_event,
        expected_sha256=expected_sha256,
        resolve_release_digest=resolve_release_digest,
        use_cache=use_cache,
        large=large,
        verify_checksum=verify_checksum,
        manifest_for=Path(dest) if stage_for else manifest_for,
        warn_on_record=stage_for is None,
        refresh=refresh,
    )
    if ok and observed and not refresh:
        warn_unpinned(manifest_for, observed)
    mirror_work = Path(f"{stage_for or dest}.mirror")
    if ok and use_mirrors and mirror_work.exists():
        try:
            shutil.rmtree(mirror_work)
        except OSError as exc:
            logging.warning(
                "MIRROR_CLEANUP: upstream download installed, but mirror staging "
                "cleanup failed: %s",
                exc,
            )
    if (
        ok
        and use_mirrors
        and expected_sha256 is None
        and (entry := mirror_for(url))
        and entry.get("upstream_mutable", False)
    ):
        if reference_sha256(Path(dest)) != entry["sha256"]:
            logging.warning(
                "UPSTREAM_VERSION_DRIFT: %s upstream differs from the mirrored "
                "snapshot; accepting current upstream bytes from %s.",
                entry["id"],
                url,
            )
    if not ok and (entry := resources().get(url)) and not entry["redistributable"]:
        logging.error(
            "UPSTREAM_ONLY: %s could not be downloaded from %s. %s "
            "No redistribution mirror is permitted; retry upstream or supply "
            "a licensed local copy.",
            entry["id"],
            url,
            entry["reason"],
        )
    return ok


def _restore_download(url: str, dest: str, partial: str, expected_sha256: str) -> bool:
    target = Path(dest)
    if target.exists() or Path(partial).exists():
        return False
    with checksum_filename(target.name):
        if not restore_cached_download(
            url,
            target,
            checksum_hint=f"sha256:{expected_sha256}",
            verify=lambda path: verify_download_sha256(str(path), expected_sha256),
        ):
            return False
    Path(partial + ".source").unlink(missing_ok=True)
    return True


def _download_file(
    url: str,
    dest: str,
    partial_dest: str,
    progress_callback: ProgressCallback | None = None,
    cancel_event: CancelEvent | None = None,
    *,
    expected_sha256: str | None = None,
    resolve_release_digest: bool = True,
    use_cache: bool = True,
    large: bool = True,
    verify_checksum: ChecksumVerifier | None = None,
    manifest_for: Path,
    warn_on_record: bool,
    refresh: bool,
) -> bool:
    """Resume .partial files; replace dest only after verification.

    Disabling release metadata lookup does not disable an explicit checksum.
    Disabling cache use bypasses both restoration and publication.
    """
    require_network(Path(dest).name, large=large)
    pinned = expected_sha256 is not None
    try:
        if expected_sha256 is not None:
            expected_sha256 = expected_sha256.lower()
        elif resolve_release_digest and verify_checksum is None:
            options = {} if cancel_event is None else {"cancel_event": cancel_event}
            expected_sha256 = resolve_github_release_asset_sha256(url, **options)
    except DownloadCancelled:
        return False
    except (OSError, HTTPException, ValueError) as e:
        if isinstance(e, HTTPError):
            e.close()
        logging.error(
            "Could not resolve GitHub release asset checksum for %s: %s. "
            "Retry the lookup or supply an independently verified SHA-256.",
            redact_urls(url),
            redact_urls(str(e), sources=(url,)),
        )
        return False

    checksum_hint = f"sha256:{expected_sha256}" if expected_sha256 else None
    dest_path = Path(dest)
    partial_path = Path(partial_dest)
    segments_path = Path(partial_dest + ".segments")
    with reference_read(partial_path):
        if partial_path.exists() and not segments_path.exists():
            bind_single_partial(url, partial_path)
    use_cache = use_cache and expected_sha256 is not None and verify_checksum is None
    if (
        use_cache
        and not pinned
        and expected_sha256
        and _restore_download(url, dest, partial_dest, expected_sha256)
    ):
        return True

    def commit(path: str, revision: segmented.Revision) -> bool:
        # A linked partial is refused before it is hashed, repaired or published.
        # It stays open from its checks through publication, so a file swapped
        # in at its name can't reuse its inode number and is refused. A caller's
        # verify_checksum still reads it by name. Its own publication scope
        # releases the lock guards next to dest_path before it returns, so a
        # caller can remove a temporary destination folder on Windows.
        with (
            output_publication_scope(),
            reference_read(path),
            open_staged(path, os.O_RDONLY, "rb", label=PARTIAL_LABEL) as staged,
        ):
            held = os.fstat(staged.fileno())
            if held.st_nlink != 1:
                raise StagedPathError(f"{PARTIAL_LABEL} ({path}) has another hard link")
            if expected_sha256 is not None and not verify_sha256(
                path,
                expected_sha256,
                repair=lambda pin: repair_bgzf(
                    path, url, revision, pin, cancel_event, held=held
                ),
                filename=dest_path.name,
                opened=staged,
            ):
                return False
            if verify_checksum is not None:
                try:
                    verify_checksum(Path(path))
                except OnlineOnlyError:
                    raise
                except WGSExtractError as exc:
                    # Closed first: Windows can't remove a file open without
                    # delete sharing.
                    staged.close()
                    Path(path).unlink(missing_ok=True)
                    raise DownloadChecksumError(str(exc)) from exc
            elif expected_sha256 is None:
                digest = stream_digest(staged, cancel_event, name=dest_path.name)
                require_published = require_held(
                    staged, path, dest_path, label=PARTIAL_LABEL
                )
                try:
                    publish_first_use(
                        manifest_for,
                        dest_path,
                        Path(path),
                        url,
                        revision.shown_etag or revision.etag,
                        cancel_event,
                        digest=digest,
                        require_published=require_published,
                        refresh=refresh,
                        warn_on_record=warn_on_record,
                    )
                except ManifestMismatch as exc:
                    logging.error(
                        "Download verification failed: %s",
                        redact_urls(str(exc), sources=(url,)),
                    )
                    return False
                return True
            # Under the lock on dest_path, a refused file is moved back and the
            # previous dest_path restored.
            publish_output_set(
                {Path(path): dest_path},
                finalize=require_held(staged, path, dest_path, label=PARTIAL_LABEL),
                preserve_permissions=False,
                allow_empty=True,
                retain_staged_on_error=True,
            )
            return True

    # A large file over several connections (servers that cap each one), unless
    # an earlier single-connection attempt left a partial to resume or the URL
    # uses FTP (which transfers over a single passive binary data channel).
    is_ftp = urlsplit(url).scheme == "ftp"
    single_partial = partial_path.exists() and not segments_path.exists()
    if not is_ftp and not single_partial:
        remote = (
            None
            if not download_progress.SEGMENTED_SIZE_PROBES_ENABLED
            else (
                segmented.ranged_revision(url, cancel_event)
                if cancel_event is not None
                else segmented.ranged_revision(url)
            )
        )
        if cancel_event and cancel_event.is_set():
            return False
        if remote is None and segments_path.exists():
            # A started segmented download is finished as one: its partial is
            # full-size with holes, which one connection would take as done.
            remote = segmented.saved_revision(str(segments_path), url)
        # Pieces are only safe from one version of the file, which needs a
        # validator to name it (#1225).
        size = remote.size if remote is not None and remote.validator else None
        if size is None and segments_path.exists():
            logging.info("Unfinished download has no usable state; starting over.")
            partial_path.unlink(missing_ok=True)
            segments_path.unlink(missing_ok=True)
        elif (
            remote is not None
            and size is not None
            and (size >= segmented.SEGMENTED_MIN_SIZE or segments_path.exists())
        ):
            try:
                verified = segmented.download_segmented(
                    url,
                    dest,
                    remote,
                    progress_callback,
                    cancel_event,
                    partial=partial_dest,
                    commit=lambda path: commit(path, remote),
                )
            except segmented.RangesUnsupported:
                logging.info("Server ignores byte ranges; using one connection.")
                for leftover in (partial_dest, partial_dest + ".segments"):
                    Path(leftover).unlink(missing_ok=True)
            except segmented.RemoteChanged as e:
                for leftover in (partial_dest, partial_dest + ".segments"):
                    Path(leftover).unlink(missing_ok=True)
                logging.error(
                    "Download error: %s changed on the server during the download "
                    "(or sent another byte range than asked); its pieces were "
                    "discarded. Run the command again to download it from the start.",
                    redact_urls(str(e), sources=(url,)),
                )
                return False
            except DownloadCancelled as e:
                logging.info(redact_urls(str(e), sources=(url,)))
                return False
            except DownloadChecksumError:
                Path(partial_dest + ".segments").unlink(missing_ok=True)
                raise
            except OnlineOnlyError:
                raise
            except (OSError, HTTPException, WGSExtractError) as e:
                logging.error(
                    "Download error: %s (run the command again to resume)",
                    redact_urls(str(e), sources=(url,)),
                )
                return False
            else:
                if verified:
                    Path(partial_dest + ".source").unlink(missing_ok=True)
                if verified and use_cache:
                    store_download_in_dev_cache(
                        url, dest_path, checksum_hint=checksum_hint
                    )
                return verified

    bind_single_partial(url, partial_path)
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        if cancel_event and cancel_event.is_set():
            return False
        try:
            if is_ftp:
                return _ftp_download(
                    url,
                    dest,
                    partial_dest,
                    progress_callback,
                    cancel_event,
                    expected_sha256,
                    commit,
                    checksum_hint,
                    use_cache,
                )
            return _urllib_download(
                url,
                dest,
                partial_dest,
                progress_callback,
                cancel_event,
                expected_sha256,
                commit,
                checksum_hint,
                use_cache,
            )
        except _RESUMABLE as e:
            if cancel_event and cancel_event.is_set():
                return False
            if attempt == DOWNLOAD_ATTEMPTS:
                logging.error(
                    f"Download error: {redact_urls(str(e), sources=(url,))} (gave up after {attempt} attempts; "
                    "run the command again to resume)"
                )
                return False
            logging.warning(
                f"Download interrupted ({redact_urls(str(e), sources=(url,))}); resuming "
                f"(attempt {attempt + 1} of {DOWNLOAD_ATTEMPTS})..."
            )
            delay = min(30, 2**attempt)
            if cancel_event is None:
                time.sleep(delay)
            else:
                deadline = time.monotonic() + delay
                while not cancel_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.1, remaining))
    return False


def _ftp_download(
    url: str,
    dest: str,
    partial_dest: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
    expected_sha256: str | None,
    commit: _CommitStaged,
    checksum_hint: str | None,
    use_cache: bool = True,
) -> bool:
    """One passive binary FTP attempt; interrupted transfers raise _RESUMABLE
    and leave the .partial file for the next attempt to resume via REST."""
    target = _validate_ftp_request(url)
    partial_path = Path(partial_dest)
    source = read_source(partial_path)
    known = source[1] if source is not None else segmented.Revision()

    ftp = _CancellableFTP(
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
        cancel_event=cancel_event,
    )
    data_sock: socket.socket | None = None
    try:
        _ftp_check_cancel(cancel_event)
        ftp.connect(target.host, target.port, timeout=DOWNLOAD_TIMEOUT_SECONDS)
        _ftp_check_cancel(cancel_event)

        if target.username is not None:
            ftp.login(target.username, target.password or "")
        else:
            ftp.login()
        _ftp_check_cancel(cancel_event)
        ftp.voidcmd("TYPE I")
        _ftp_check_cancel(cancel_event)

        total_size: int | None = None
        try:
            probed = ftp.size(target.remote_path)
            if probed is not None and probed >= 0:
                total_size = probed
        except (ftplib.error_perm, ftplib.error_reply, ValueError):
            total_size = None
        _ftp_check_cancel(cancel_event)

        mdtm_token = _ftp_mdtm_token(ftp, target.remote_path)
        _ftp_check_cancel(cancel_event)
        served = segmented.Revision(size=total_size, mdtm=mdtm_token)

        # Resume via REST only when an authoritative revision validator (MDTM
        # matching the partial's recorded normalized MDTM and SIZE) or an
        # independent whole-file SHA-256 guarantees we cannot splice bytes from
        # two same-length revisions. Never publish a full-length unconfirmed
        # partial without a fresh RETR + 226/250 confirmation.
        existing = partial_path.stat().st_size if partial_path.exists() else 0
        revision_matched = (
            total_size is not None
            and 0 < existing < total_size
            and _is_strong_ftp_mdtm(served.mdtm)
            and known.same_as(served)
        )
        pin_authorized_resume = (
            not revision_matched
            and total_size is not None
            and 0 < existing < total_size
            and expected_sha256 is not None
            and (known.size is None or known.size == total_size)
            and not known.conflicts(served)
        )
        can_resume = revision_matched or pin_authorized_resume
        if existing > 0 and not can_resume:
            logging.info(
                "%s: restarting FTP download from byte 0 (unconfirmed or "
                "unvalidated partial).",
                Path(dest).name,
            )

        initial_size = existing if can_resume else 0
        cmd = f"RETR {target.remote_path}"
        if initial_size > 0:
            try:
                data_sock = ftp.transfercmd(cmd, rest=initial_size)
            except (ftplib.error_perm, ftplib.error_reply):
                _ftp_check_cancel(cancel_event)
                logging.info(
                    "%s: FTP server refused resume (REST); starting from scratch.",
                    Path(dest).name,
                )
                initial_size = 0
                pin_authorized_resume = False
                data_sock = ftp.transfercmd(cmd)
        else:
            data_sock = ftp.transfercmd(cmd)
        _ftp_check_cancel(cancel_event)

        whole = initial_size == 0
        start = os.O_TRUNC if whole else os.O_APPEND
        expected_remaining = (
            max(0, total_size - initial_size) if total_size is not None else None
        )
        headers = Message()
        if expected_remaining is not None:
            headers["Content-Length"] = str(expected_remaining)
        response = _FtpSocketResponse(
            data_sock,
            headers,
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
            cancel_event=cancel_event,
            max_bytes=expected_remaining,
        )
        try:
            with (
                reference_read(partial_path),
                open_staged(
                    partial_dest,
                    os.O_WRONLY | os.O_CREAT | start,
                    "wb" if whole else "ab",
                    label=PARTIAL_LABEL,
                ) as f,
            ):
                if whole:
                    write_source(url, partial_path, served)
                elif pin_authorized_resume:
                    # A pin-only append may combine bytes from a different
                    # revision; clear any recorded validator before appending
                    # so a later unpinned attempt can never trust stale metadata.
                    write_source(url, partial_path, segmented.Revision(size=total_size))
                copy_response_to_file(
                    response,
                    f,
                    initial_size=initial_size,
                    resource_size=total_size,
                    progress_callback=progress_callback,
                    progress_label=Path(dest).name,
                    cancel_event=cancel_event,
                )
        finally:
            ftp.set_watched_socket("data", None)
            with suppress(OSError):
                data_sock.close()
            data_sock = None

        _ftp_check_cancel(cancel_event)
        completion = ftp.voidresp()
        if completion[:3] not in {"226", "250"}:
            raise ftplib.error_reply(completion)

        if total_size is not None:
            staged_size = partial_path.stat().st_size
            if staged_size < total_size:
                raise DownloadIncomplete(
                    f"{Path(dest).name}: FTP transfer ended after "
                    f"{staged_size} of {total_size} bytes"
                )
            if staged_size > total_size:
                partial_path.unlink(missing_ok=True)
                Path(partial_dest + ".source").unlink(missing_ok=True)
                raise WGSExtractError(
                    f"{Path(dest).name}: FTP transfer exceeded reported size "
                    f"({staged_size} > {total_size} bytes)"
                )

        with suppress(ftplib.Error, OSError, EOFError):
            ftp.quit()
        return _finish_download(
            url, dest, partial_dest, commit, checksum_hint, use_cache
        )
    except DownloadCancelled as e:
        logging.info(redact_urls(str(e), sources=(url,)))
    except DownloadChecksumError:
        Path(partial_dest + ".source").unlink(missing_ok=True)
        raise
    except (OnlineOnlyError, NetworkRestricted):
        raise
    except _RESUMABLE:
        if cancel_event and cancel_event.is_set():
            return False
        raise
    except (ftplib.error_temp, EOFError) as e:
        if cancel_event and cancel_event.is_set():
            return False
        raise ConnectionError(str(e)) from e
    except WGSExtractError as e:
        partial_path.unlink(missing_ok=True)
        Path(partial_dest + ".source").unlink(missing_ok=True)
        if cancel_event and cancel_event.is_set():
            return False
        logging.error("Download error: %s", redact_urls(str(e), sources=(url,)))
    except (ftplib.Error, OSError) as e:
        if cancel_event and cancel_event.is_set():
            return False
        logging.error("Download error: %s", redact_urls(str(e), sources=(url,)))
    finally:
        if data_sock is not None:
            with suppress(OSError):
                data_sock.close()
        with suppress(OSError):
            ftp.close()
    return False


def _urllib_download(
    url: str,
    dest: str,
    partial_dest: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
    expected_sha256: str | None,
    commit: _CommitStaged,
    checksum_hint: str | None,
    use_cache: bool = True,
) -> bool:
    """One attempt; an interrupted transfer raises one of _RESUMABLE and leaves
    the partial for the next attempt to resume."""
    partial_path = Path(partial_dest)
    headers = {"User-Agent": segmented.user_agent(url)}
    initial_size = 0
    source = read_source(partial_path)
    known = source[1] if source is not None else segmented.Revision()

    if partial_path.exists() and partial_path.stat().st_size > 0:
        # Resume only the version that wrote the partial (#1225): If-Range
        # makes a server whose file changed send the whole new file. With
        # no validator, only a pinned checksum can catch a mix.
        if known.validator or expected_sha256:
            initial_size = partial_path.stat().st_size
            headers["Range"] = f"bytes={initial_size}-"
            if known.validator:
                headers["If-Range"] = known.validator
        else:
            logging.info(
                "%s: the server gave no ETag or Last-Modified to resume the "
                "partial download by; starting over.",
                Path(dest).name,
            )

    try:
        req = Request(url, headers=headers)
        with ExitStack() as stack:
            try:
                response = stack.enter_context(
                    cancellable_http(req, DOWNLOAD_TIMEOUT_SECONDS, cancel_event)
                    if cancel_event is not None
                    else urlopen(req, timeout=DOWNLOAD_TIMEOUT_SECONDS)
                )
            except HTTPError as e:
                if e.code != 416 or initial_size == 0:
                    raise
                e.close()
                if not _partial_is_complete(
                    url, e.headers, initial_size, known, cancel_event
                ):
                    # The partial file does not fit the remote file; start over.
                    partial_path.unlink()
                    return _urllib_download(
                        url,
                        dest,
                        partial_dest,
                        progress_callback,
                        cancel_event,
                        expected_sha256,
                        commit,
                        checksum_hint,
                        use_cache,
                    )
                logging.info("%s is already fully downloaded.", Path(dest).name)
                return _finish_download(
                    url,
                    dest,
                    partial_dest,
                    commit,
                    checksum_hint,
                    use_cache,
                )
            code = response.getcode()
            served = segmented.Revision.from_headers(response.info())
            changed = code == 206 and (
                range_start(response.info().get("Content-Range")) != initial_size
                or known.conflicts(served)
            )
            if not changed:
                # The whole file (200): it changed, or the server ignores ranges.
                whole = code != 206 or initial_size == 0
                if whole and initial_size > 0:
                    logging.info(
                        "Server sent the whole file instead of the rest; "
                        "starting from scratch."
                    )
                    initial_size = 0
                start = os.O_TRUNC if whole else os.O_APPEND
                with (
                    reference_read(partial_path),
                    open_staged(
                        partial_dest,
                        os.O_WRONLY | os.O_CREAT | start,
                        "wb" if whole else "ab",
                        label=PARTIAL_LABEL,
                    ) as f,
                ):
                    # Only once the old version's bytes are gone (#1225).
                    if whole:
                        write_source(url, partial_path, served)
                    copy_response_to_file(
                        response,
                        f,
                        initial_size=initial_size,
                        resource_size=served.size,
                        progress_callback=progress_callback,
                        progress_label=Path(dest).name,
                        cancel_event=cancel_event,
                    )

        if changed:
            logging.info(
                "%s changed on the server since the partial download; starting over.",
                Path(dest).name,
            )
            partial_path.unlink()
            return _urllib_download(
                url,
                dest,
                partial_dest,
                progress_callback,
                cancel_event,
                expected_sha256,
                commit,
                checksum_hint,
                use_cache,
            )
        return _finish_download(
            url, dest, partial_dest, commit, checksum_hint, use_cache
        )
    except DownloadCancelled as e:
        logging.info(redact_urls(str(e), sources=(url,)))
    except DownloadChecksumError:
        Path(partial_dest + ".source").unlink(missing_ok=True)
        raise
    except _RESUMABLE:
        raise
    except URLError as e:
        if isinstance(e, HTTPError):
            e.close()
            permanent = not retryable_http_status(e.code)
        else:
            permanent = isinstance(e, RedirectRefused)
        if not permanent:
            raise ConnectionError(str(e)) from e
        logging.error("Download error: %s", redact_urls(str(e), sources=(url,)))
    except OnlineOnlyError:
        raise
    except (OSError, HTTPException, WGSExtractError) as e:
        logging.error("Download error: %s", redact_urls(str(e), sources=(url,)))
    return False


def _partial_is_complete(
    url: str,
    reply: Message,
    partial_size: int,
    known: segmented.Revision,
    cancel_event: CancelEvent | None,
) -> bool:
    """A 416 reply to `Range: bytes=N-` means done when N is the size of both
    the version that wrote the partial and the file served now (#1225).

    The size is in the reply's Content-Range; servers that leave it out (such
    as Ensembl's) are asked with a HEAD request.
    """
    if known.size != partial_size:
        return False
    match = re.fullmatch(r"bytes \*/(\d+)", (reply.get("Content-Range") or "").strip())
    if match:
        served = dataclasses.replace(
            segmented.Revision.from_headers(reply), size=int(match.group(1))
        )
    else:
        try:
            request = Request(
                url, method="HEAD", headers={"User-Agent": segmented.user_agent(url)}
            )
            response_cm = (
                cancellable_http(request, DOWNLOAD_TIMEOUT_SECONDS, cancel_event)
                if cancel_event is not None
                else urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS)
            )
            with response_cm as response:
                served = segmented.Revision.from_headers(response.headers)
        except (OSError, HTTPException):
            return False
    return served.size == partial_size and not known.conflicts(served)


def _finish_download(
    url: str,
    dest: str,
    partial_dest: str,
    commit: _CommitStaged,
    checksum_hint: str | None,
    use_cache: bool = True,
) -> bool:
    source = read_source(Path(partial_dest))
    revision = source[1] if source is not None else segmented.Revision()
    if not commit(partial_dest, revision):
        Path(partial_dest).unlink(missing_ok=True)
        Path(partial_dest + ".source").unlink(missing_ok=True)
        return False
    Path(partial_dest + ".source").unlink(missing_ok=True)
    if use_cache:
        store_download_in_dev_cache(url, Path(dest), checksum_hint=checksum_hint)
    return True
