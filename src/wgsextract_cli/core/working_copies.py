"""Verified, local, disposable input bundles. Paths returned here are for readers only."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Literal

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_records import index_paths
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.drive_speed import drive_speed, existing_ancestor
from wgsextract_cli.core.file_lock import exclusive_lock, try_local_lock
from wgsextract_cli.core.operation_signals import WorkingCopyUse, checkpoint, report
from wgsextract_cli.core.paths import absolute_path, expand_path
from wgsextract_cli.core.remote_input import is_url
from wgsextract_cli.core.result_files import fingerprint
from wgsextract_cli.core.runtime import app_data_root
from wgsextract_cli.core.settings_schema import StorageSettings
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.working_copy_options import (
    WorkingCopyOverrides as WorkingCopyOverrides,
)
from wgsextract_cli.core.working_copy_options import (
    _override as _override,
)
from wgsextract_cli.core.working_copy_options import (
    working_copy_args as working_copy_args,
)
from wgsextract_cli.core.working_copy_options import (
    working_copy_options as working_copy_options,
)
from wgsextract_cli.core.working_copy_options import (
    working_copy_overrides as working_copy_overrides,
)
from wgsextract_cli.core.working_copy_space import SpacePools, locked_registry

Kind = Literal["bam", "cram", "fasta"]
AccessPattern = Literal[
    "sequential-once", "sampled", "multi-pass", "concurrent-regions"
]
DiskNeeds = Sequence[tuple[str, int | None]]
_AUTO_PATTERNS: frozenset[AccessPattern] = frozenset(
    {"concurrent-regions", "multi-pass"}
)
# The paired 10% benchmark gave opposite signs for calling-only savings.
# Without a defensible partial-scope break-even, require the full input.
_AUTO_MIN_SCOPE = 1.0
# Above this fraction of the genome, extracting a disposable slice re-encodes
# too much of the input and a reusable full working copy is preferred instead.
_SLICE_MAX_SCOPE = 0.15
_GIB = 1024**3
_MIB = 1024**2
_KEY = re.compile(r"[a-f0-9]{64}")
_PIN = re.compile(
    r"(?P<nonce>[a-f0-9]{32})(?:-(?P<job>[a-f0-9]+-[a-f0-9]+))?-(?P<reserve>\d+)"
)
_META = "bundle.json"
_OWNER = ".wgse-cache"
_OWNER_VALUE = b"WGSE working-copy cache v1\n"


def working_copy_policy() -> StorageSettings:
    """Resolve the current configuration with any run-specific overrides."""
    from wgsextract_cli.core.config import typed_settings

    policy, overrides = typed_settings().storage, _override.get()
    return replace(policy, **overrides) if overrides else policy


def _directory_candidates(policy: StorageSettings) -> list[Path]:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.last_run import state_directory

    if policy.working_copy_dir:
        return [absolute_path(expand_path(policy.working_copy_dir))]
    temporary = settings.get("temp_directory")
    return [
        *([absolute_path(str(temporary))] if temporary else []),
        state_directory() / "temp",
    ]


def _is_plain_directory(info: os.stat_result) -> bool:
    # A reconstructed Windows stat_result can expose the field as None.
    attributes = getattr(info, "st_file_attributes", None) or 0
    return stat.S_ISDIR(info.st_mode) and not (
        attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not _is_plain_directory(info):
        raise OSError("Working-copy cache is not a real directory")
    uid = _user_id()
    if uid is not None and (info.st_uid != uid or info.st_mode & 0o077):
        raise OSError("Working-copy cache must be private to the current user")


def _user_id() -> int | None:
    if sys.platform == "win32":
        return None
    return os.getuid()


def _regular_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return _is_plain_directory(info)


def _files(path: Path, kind: Kind) -> tuple[Path, ...]:
    if kind == "fasta":
        stem = (
            path.with_suffix("")
            if path.suffix.casefold() in {".gz", ".bgz", ".bgzf"}
            else path
        )
        fai = Path(f"{path}.fai")
        mandatory = (fai, Path(f"{path}.gzi")) if stem != path else (fai,)
        if not all(
            read_scope.may_follow(item) and item.is_file() for item in mandatory
        ):
            return ()
        extras = (
            Path(f"{path}.dict"),
            stem.with_suffix(".dict"),
            path.with_suffix(".dict"),
        )
        return (
            path,
            *mandatory,
            *(
                item
                for item in dict.fromkeys(extras)
                if item not in mandatory
                and read_scope.may_follow(item)
                and item.is_file()
            ),
        )
    return (path, *(Path(index) for index in index_paths(path, kind)))


@dataclass(frozen=True)
class Identity:
    name: str
    size: int
    mtime_ns: int
    fingerprint: str

    @classmethod
    def of(cls, path: Path) -> Identity:
        info = path.stat()
        digest = fingerprint(path)
        after = path.stat()
        if not digest or (
            info.st_size,
            info.st_mtime_ns,
            info.st_dev,
            info.st_ino,
            info.st_ctime_ns,
        ) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_dev,
            after.st_ino,
            after.st_ctime_ns,
        ):
            raise OSError("Input changed or is not a readable regular file")
        return cls(path.name, info.st_size, info.st_mtime_ns, digest)


@dataclass(frozen=True)
class WorkingCopy:
    id: str
    source: str
    size_bytes: int
    last_used: float
    in_use: bool


@dataclass(frozen=True)
class _Bundle:
    source: str
    files: tuple[Identity, ...]

    @property
    def size(self) -> int:
        return sum(item.size for item in self.files)

    def encoded(self) -> bytes:
        return json.dumps(asdict(self), ensure_ascii=True, sort_keys=True).encode()


@dataclass
class _Claims:
    in_flight: int = 0
    resident: int = 0
    reservations: dict[str, int] = field(default_factory=dict)

    def include(self, other: _Claims) -> None:
        self.in_flight += other.in_flight
        self.resident += other.resident
        for job, reserved in other.reservations.items():
            self.reservations[job] = max(self.reservations.get(job, 0), reserved)


@dataclass
class _Contents:
    entries: list[WorkingCopy]
    claims: _Claims


class _AdmissionRefused(Exception):
    """The cache cannot admit the bundle and its disk reservation."""


class _SliceOverflow(Exception):
    """A temporary SSD slice exceeded its admitted byte budget."""


_STAGED_PATH_LOCK = threading.Lock()
_ACTIVE_STAGED_PATHS: dict[str, tuple[str, int]] = {}
_SUPPRESS_PROVENANCE: ContextVar[bool] = ContextVar(
    "wgse_working_copy_suppress_provenance", default=False
)


def _register_staged_path(stack: ExitStack, staged: str, original: str) -> None:
    if staged == original:
        return
    aliases = {staged}
    try:
        aliases.add(str(Path(staged).resolve()))
    except OSError:
        pass
    canonical_original = str(absolute_path(original))
    with _STAGED_PATH_LOCK:
        for alias in aliases:
            prev = _ACTIVE_STAGED_PATHS.get(alias)
            _ACTIVE_STAGED_PATHS[alias] = (
                canonical_original,
                (prev[1] + 1) if prev else 1,
            )

    def _unregister() -> None:
        with _STAGED_PATH_LOCK:
            for alias in aliases:
                prev = _ACTIVE_STAGED_PATHS.get(alias)
                if prev is None:
                    continue
                if prev[1] <= 1:
                    _ACTIVE_STAGED_PATHS.pop(alias, None)
                else:
                    _ACTIVE_STAGED_PATHS[alias] = (prev[0], prev[1] - 1)

    stack.callback(_unregister)


def normalize_provenance_command(command: Sequence[str]) -> list[str] | None:
    """Normalize ephemeral SSD working-copy/slice paths in a command for provenance.

    Returns ``None`` for internal slice-extraction subprocesses (matching
    in-process working-copy byte copies, which do not enter provenance).
    """
    if _SUPPRESS_PROVENANCE.get():
        return None
    with _STAGED_PATH_LOCK:
        if not _ACTIVE_STAGED_PATHS:
            return list(command)
        mapping = {
            staged: original for staged, (original, _) in _ACTIVE_STAGED_PATHS.items()
        }
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(key) for key in keys))
    return [pattern.sub(lambda match: mapping[match.group()], part) for part in command]


class WorkingCopyCache:
    def __init__(self, base: Path, policy: StorageSettings) -> None:
        # A supplied directory is a parent, never a directory we can empty.
        uid = _user_id()
        self.root = (
            base / f".wgse-working-copies-v1-{uid if uid is not None else 'user'}"
        )
        self.policy = policy

    @contextmanager
    def _locked(self, *, create: bool = True, cancel: bool = False) -> Iterator[bool]:
        if not create and not self.root.exists():
            yield False
            return
        _private_directory(self.root)
        with exclusive_lock(
            self.root / "cache", checkpoint=checkpoint if cancel else None
        ):
            marker = self.root / _OWNER
            if not marker.exists():
                uninitialized = all(
                    item.name == "cache.guard" for item in self.root.iterdir()
                )
                if uninitialized:
                    if not create:
                        yield False
                        return
                    atomic_write(marker, _OWNER_VALUE)
            if (
                not marker.exists()
                or marker.is_symlink()
                or marker.read_bytes() != _OWNER_VALUE
            ):
                raise OSError("Working-copy directory does not belong to WGSE")
            yield True

    def _entry(self, key: str) -> Path:
        return self.root / key

    @contextmanager
    def _admission(
        self, pools: SpacePools, *, create: bool
    ) -> Iterator[_Claims | None]:
        if not create and not self.root.exists():
            yield None
            return
        _private_directory(self.root)
        info = self.root.stat()
        # Use per-user state independent of the checkout and configured state/temp.
        state = app_data_root() / "state" / "working-copy-reservations-v1"
        _private_directory(state)
        key = pools.key(self.root, info)
        with locked_registry(state, key, self.root) as registry:
            active: set[Path] = set()
            claims = _Claims()
            # Always take the volume lock first, then at most one cache lock.
            # Without the volume lock other operations can only reduce claims.
            for root in registry.peers(pools, key, info):
                if root in active:
                    continue
                peer = WorkingCopyCache(root.parent, self.policy)
                with peer._locked(create=False, cancel=True) as exists:
                    if exists:
                        peer_claims = peer._contents().claims
                        if peer_claims.reservations:
                            active.add(root)
                            claims.include(peer_claims)
            with self._locked(create=create, cancel=True) as exists:
                if not exists:
                    yield None
                    return
                registry.publish(active)
                yield claims

    def _partial(self, key: str) -> Path:
        return self.root / f"{key}.partial"

    def _pins(self, key: str) -> Path:
        return self.root / f"{key}.pins"

    def _pin_state(self, key: str) -> dict[str, int]:
        folder = self._pins(key)
        if not _regular_directory(folder):
            return {}
        reservations: dict[str, int] = {}
        for marker in folder.iterdir():
            match = _PIN.fullmatch(marker.name)
            if not match or marker.is_symlink() or not marker.is_file():
                continue
            with try_local_lock(marker) as idle:
                if not idle:
                    job = match["job"] or match["nonce"]
                    reservations[job] = max(
                        reservations.get(job, 0), int(match["reserve"])
                    )
            if idle:
                marker.unlink()
                metadata = self._entry(key) / _META
                if metadata.is_file() and not metadata.is_symlink():
                    # A dead reader's last use may have been just before recovery.
                    os.utime(metadata, None)
        return reservations

    def _pin(self, key: str, job: str, reserved: int, stack: ExitStack) -> None:
        folder = self._pins(key)
        _private_directory(folder)
        marker = folder / f"{uuid.uuid4().hex}-{job}-{reserved}"
        marker.touch(exist_ok=False)
        if not stack.enter_context(try_local_lock(marker)):
            raise OSError("Could not pin working copy")

    def _remove(self, key: str, path: Path) -> None:
        if _regular_directory(path):
            shutil.rmtree(path)
        pins = self._pins(key)
        if _regular_directory(pins) and not any(pins.iterdir()):
            pins.rmdir()

    def _contents(self) -> _Contents:
        entries = []
        claims = _Claims()
        keys = {
            entry.name.partition(".")[0]
            for entry in self.root.iterdir()
            if _KEY.fullmatch(entry.name.partition(".")[0])
        }
        for key in keys:
            pins = self._pin_state(key)
            claims.include(_Claims(reservations=pins))
            partial, entry = self._partial(key), self._entry(key)
            if _regular_directory(partial):
                if pins:
                    _, size, _, resident = self._read_metadata(partial)
                    if resident:
                        claims.resident += size
                    else:
                        claims.in_flight += size
                else:
                    self._remove(key, partial)
            if _regular_directory(entry):
                try:
                    source, size, last = self._read(entry)
                except (OSError, ValueError, KeyError, TypeError):
                    if not pins:
                        self._remove(key, entry)
                else:
                    entries.append(WorkingCopy(key, source, size, last, bool(pins)))
            elif not pins:
                self._remove(key, entry)
        return _Contents(entries, claims)

    @staticmethod
    def _read_metadata(path: Path) -> tuple[str, int, float, bool]:
        metadata = path / _META
        if metadata.is_symlink():
            raise ValueError("Invalid bundle metadata")
        document = json.loads(metadata.read_bytes())
        if not isinstance(document, dict):
            raise ValueError("Invalid bundle metadata")
        source = document.get("source")
        files = document.get("files")
        if (
            not isinstance(source, str)
            or not source
            or not isinstance(files, list)
            or not files
        ):
            raise ValueError("Invalid bundle metadata")
        state = document.get("state", "in-flight")
        if not isinstance(state, str) or state not in {"in-flight", "resident"}:
            raise ValueError("Invalid bundle metadata")
        total = 0
        for item in files:
            if not isinstance(item, dict):
                raise ValueError("Invalid bundle metadata")
            size = item.get("size")
            if type(size) is not int or size < 0:
                raise ValueError("Invalid bundle metadata")
            total += size
        return source, total, metadata.stat().st_mtime, state == "resident"

    @classmethod
    def _read(cls, path: Path) -> tuple[str, int, float]:
        source, size, mtime, _ = cls._read_metadata(path)
        return source, size, mtime

    def _sweep(
        self,
        contents: _Contents | None = None,
        *,
        keep: str = "",
        incoming: int = 0,
        reserve: int = 0,
        headroom: int = 0,
        job: str | None = None,
        volume_claims: _Claims | None = None,
        replace_source: str = "",
    ) -> tuple[list[WorkingCopy], bool]:
        contents = contents if contents is not None else self._contents()
        entries = contents.entries
        total = (
            sum(entry.size_bytes for entry in entries)
            + contents.claims.in_flight
            + contents.claims.resident
            + incoming
        )
        now = time.time()
        cap = self.policy.working_copy_max_size * _GIB
        needed = 0
        if job is not None:
            claims = volume_claims if volume_claims is not None else _Claims()
            claims.include(contents.claims)
            needed = (
                incoming
                + claims.in_flight
                + sum(claims.reservations.values())
                + max(0, reserve - claims.reservations.get(job, 0))
                + headroom
            )
        free = shutil.disk_usage(self.root).free if needed else 0
        victims: list[WorkingCopy] = []

        def obsolete(entry: WorkingCopy) -> bool:
            return entry.source == replace_source or (
                now - entry.last_used >= self.policy.working_copy_idle_hours * 3600
            )

        idle = (entry for entry in entries if not entry.in_use and entry.id != keep)
        # Reclaim stale bundles before considering still-usable LRU victims.
        for entry in sorted(
            idle, key=lambda item: (not obsolete(item), item.last_used)
        ):
            if obsolete(entry) or total > cap or free < needed:
                victims.append(entry)
                total -= entry.size_bytes
                if free < needed:
                    free += self._reclaimable_bytes(entry)
        if job is not None and (total > cap or free < needed):
            return entries, False
        for entry in victims:
            self._remove(entry.id, self._entry(entry.id))
            entries.remove(entry)
        return entries, total <= cap and (
            not needed or shutil.disk_usage(self.root).free >= needed
        )

    def _reclaimable_bytes(self, entry: WorkingCopy) -> int:
        # A compressed file may free fewer bytes than its logical size.
        allocated = 0
        try:
            for file in (self._entry(entry.id) / "data").iterdir():
                info = file.lstat()
                if stat.S_ISREG(info.st_mode):
                    blocks = getattr(info, "st_blocks", None)
                    allocated += info.st_size if blocks is None else blocks * 512
        except OSError:
            return 0
        return min(entry.size_bytes, allocated)

    def inventory(self) -> list[WorkingCopy]:
        with self._locked(create=False) as exists:
            return self._sweep()[0] if exists else []

    def remove(self, key: str) -> Literal["removed", "busy", "missing"]:
        if not _KEY.fullmatch(key):
            return "missing"
        with self._locked(create=False) as exists:
            entry = self._entry(key)
            if not exists or not _regular_directory(entry):
                return "missing"
            if self._pin_state(key):
                return "busy"
            self._read(entry)
            self._remove(key, entry)
            return "removed"

    def _release(self, key: str, pin: ExitStack, *, invalid: bool = False) -> None:
        try:
            with self._locked():
                pin.close()
                metadata = self._entry(key) / _META
                if invalid and not self._pin_state(key):
                    self._remove(key, self._entry(key))
                elif metadata.is_file() and not metadata.is_symlink():
                    os.utime(metadata, None)
                self._sweep()
        except (OSError, WGSExtractError):
            logging.debug("Could not clean up working copy", exc_info=True)
        finally:
            pin.close()

    def acquire(
        self,
        stack: ExitStack,
        files: tuple[Path, ...],
        reserve: int,
        *,
        allow_create: bool,
        pools: SpacePools | None = None,
    ) -> Path | None:
        source = str(files[0])
        # The same operation holds its alignment and reference on one stack.
        job = f"{os.getpid():x}-{id(stack):x}"
        if not allow_create:
            with self._locked(create=False, cancel=True) as exists:
                if not exists or not any(
                    entry.source == source for entry in self._contents().entries
                ):
                    return None
        bundle = _Bundle(source, tuple(Identity.of(path) for path in files))
        metadata = bundle.encoded()
        key = hashlib.sha256(metadata).hexdigest()
        entry, partial = self._entry(key), self._partial(key)
        pools = pools if pools is not None else SpacePools()
        with ExitStack() as pin:
            started = time.monotonic()
            while True:
                with self._admission(pools, create=allow_create) as volume_claims:
                    if volume_claims is None:
                        return None
                    contents = self._contents()
                    if not _regular_directory(partial):
                        existing = next(
                            (item for item in contents.entries if item.id == key), None
                        )
                        if existing and (
                            time.time() - existing.last_used
                            >= self.policy.working_copy_idle_hours * 3600
                            and not existing.in_use
                        ):
                            existing = None
                        if existing is None and not allow_create:
                            self._sweep(contents, replace_source=source)
                            return None
                        headroom = (
                            max(_GIB, (bundle.size + reserve + 9) // 10)
                            if existing is None and self.policy.working_copies == "auto"
                            else 0
                        )
                        _, fits = self._sweep(
                            contents,
                            keep=key if existing else "",
                            replace_source=source,
                            incoming=0 if existing else bundle.size,
                            reserve=reserve,
                            headroom=headroom,
                            job=job,
                            volume_claims=volume_claims,
                        )
                        if not fits:
                            raise _AdmissionRefused
                        if existing is None:
                            partial.mkdir(mode=0o700)
                            atomic_write(partial / _META, metadata)
                        self._pin(key, job, reserve, pin)
                        break
                    if not allow_create:
                        return None
                checkpoint()
                if time.monotonic() - started > 7200:
                    return None
                time.sleep(0.1)
            try:
                if existing is None:
                    report(
                        "working_copy",
                        f"Copying {files[0].name} to SSD ({bundle.size / _GIB:.3g} GiB).",
                    )
                    try:
                        data = partial / "data"
                        data.mkdir(mode=0o700)
                        for path, identity in zip(files, bundle.files, strict=True):
                            _copy(path, data / identity.name, identity)
                        if tuple(Identity.of(path) for path in files) != bundle.files:
                            raise OSError("Source changed during copy")
                        checkpoint()
                        with self._locked(cancel=True):
                            partial.rename(entry)
                    finally:
                        with self._locked():
                            if _regular_directory(partial):
                                self._remove(key, partial)
                else:
                    data = entry / "data"
                    if not _regular_directory(data) or any(
                        (data / identity.name).is_symlink()
                        or Identity.of(data / identity.name) != identity
                        for identity in bundle.files
                    ):
                        raise OSError("Cached working copy verification failed")
                    if tuple(Identity.of(path) for path in files) != bundle.files:
                        return None
            except OSError:
                self._release(key, pin.pop_all(), invalid=True)
                raise
            except BaseException:
                self._release(key, pin.pop_all())
                raise
            stack.callback(self._release, key, pin.pop_all())
            notice = "Reusing working copy" if existing else "Working copy ready"
            message = (
                f"{notice} on SSD: {files[0].name}, {bundle.size / _GIB:.3g} GiB; "
                f"removed after {self.policy.working_copy_idle_hours:g} idle hours."
            )
            logging.info("%s", message)
            report(
                "working_copy",
                message,
                working_copy=WorkingCopyUse(
                    key, bundle.size, self.policy.working_copy_idle_hours
                ),
            )
            return entry / "data" / files[0].name

    def _slice_metadata(
        self, source: str, size_bytes: int, *, resident: bool = False
    ) -> bytes:
        return json.dumps(
            {
                "source": f"slice:{source}",
                "state": "resident" if resident else "in-flight",
                "files": [
                    {
                        "name": "slice.bam",
                        "size": int(size_bytes),
                        "mtime_ns": 0,
                        "fingerprint": "slice",
                    }
                ],
            },
            ensure_ascii=True,
            sort_keys=True,
        ).encode()

    def _release_slice(self, key: str, pin: ExitStack) -> None:
        try:
            with self._locked(create=False) as exists:
                if exists:
                    partial = self._partial(key)
                    if _regular_directory(partial):
                        self._remove(key, partial)
                pin.close()
                if exists:
                    pins = self._pins(key)
                    if _regular_directory(pins) and not any(pins.iterdir()):
                        pins.rmdir()
                    self._sweep()
        except (OSError, WGSExtractError):
            logging.debug("Could not clean up temporary SSD slice", exc_info=True)
        finally:
            pin.close()

    def _mark_slice_resident(self, key: str, source: str, actual_bytes: int) -> None:
        with self._locked(create=False) as exists:
            if not exists:
                return
            partial = self._partial(key)
            if _regular_directory(partial):
                atomic_write(
                    partial / _META,
                    self._slice_metadata(source, actual_bytes, resident=True),
                )

    def reserve_slice(
        self,
        stack: ExitStack,
        source: str,
        admitted_bytes: int,
        reserve: int,
        *,
        pools: SpacePools,
    ) -> tuple[str, Path]:
        """Admit and pin a temporary slice under the volume-wide lock."""
        cap = self.policy.working_copy_max_size * _GIB
        if admitted_bytes <= 0 or admitted_bytes > cap:
            raise _AdmissionRefused
        headroom = (
            max(_GIB, (admitted_bytes + reserve + 9) // 10)
            if self.policy.working_copies == "auto"
            else 0
        )
        # Check the existing ancestor before creating a non-existent working_copy_dir.
        ancestor = existing_ancestor(self.root)
        if shutil.disk_usage(ancestor).free < admitted_bytes + reserve + headroom:
            raise _AdmissionRefused
        job = f"{os.getpid():x}-{id(stack):x}"
        slice_key = uuid.uuid4().hex + uuid.uuid4().hex
        with ExitStack() as pin:
            with self._admission(pools, create=True) as volume_claims:
                if volume_claims is None:
                    raise _AdmissionRefused
                contents = self._contents()
                _, fits = self._sweep(
                    contents,
                    incoming=admitted_bytes,
                    reserve=reserve,
                    headroom=headroom,
                    job=job,
                    volume_claims=volume_claims,
                )
                if not fits:
                    raise _AdmissionRefused
                partial = self._partial(slice_key)
                partial.mkdir(mode=0o700)
                atomic_write(
                    partial / _META, self._slice_metadata(source, admitted_bytes)
                )
                self._pin(slice_key, job, reserve, pin)
            stack.callback(self._release_slice, slice_key, pin.pop_all())
            return slice_key, partial


def _copy(source: Path, target: Path, identity: Identity) -> None:
    with source.open("rb") as reader, target.open("xb") as writer:
        remaining = identity.size
        while remaining:
            checkpoint()
            block = reader.read(min(remaining, 8 * 1024 * 1024))
            if not block:
                raise OSError("Source shrank during copy")
            writer.write(block)
            remaining -= len(block)
        if reader.read(1):
            raise OSError("Source grew during copy")
        writer.flush()
        os.fsync(writer.fileno())
    os.utime(target, ns=(identity.mtime_ns, identity.mtime_ns))
    if Identity.of(target) != identity:
        raise OSError("Working copy verification failed")


def _reserve(pools: SpacePools, key: str, needs: DiskNeeds) -> int | None:
    total = 0
    for path, size in needs:
        if pools.key(absolute_path(path)) == key:
            if size is None:
                return None
            total += size
    return total


def working_path(
    stack: ExitStack,
    source: str,
    kind: Kind,
    *,
    access: AccessPattern,
    scope_fraction: float | None = None,
    disk: DiskNeeds = (),
    indexed: bool = False,
) -> str:
    """Pin a copy or use the original. Unknown scope cannot admit an auto copy."""
    policy = working_copy_policy()
    automatic = policy.working_copies == "auto"
    if (
        policy.working_copies == "never"
        or not policy.working_copy_max_size
        or is_url(source)
        or (automatic and access not in _AUTO_PATTERNS)
    ):
        return source
    try:
        path = absolute_path(source)
        if not read_scope.may_follow(path) or not path.is_file():
            return source
        allow_create = policy.working_copies == "always" or (
            automatic
            and scope_fraction is not None
            and _AUTO_MIN_SCOPE <= scope_fraction <= 1.0
            and drive_speed(path.resolve(strict=True)) == "slow"
        )
        files = _files(path, kind)
        if not files or (indexed and len(files) < 2):
            return source
        pools = SpacePools()
        input_pools = {pools.key(file) for file in files}
        refused_pools: set[str] = set()
        for base in _directory_candidates(policy):
            base = base.resolve()
            cache = WorkingCopyCache(base, policy)
            if not allow_create and not cache.root.is_dir():
                continue
            key = pools.key(cache.root)
            if (
                key in input_pools
                or key in refused_pools
                or drive_speed(base) != "fast"
            ):
                continue
            reserve = _reserve(pools, key, disk)
            if reserve is not None:
                try:
                    acquired = cache.acquire(
                        stack, files, reserve, allow_create=allow_create, pools=pools
                    )
                except _AdmissionRefused:
                    # Preserve the volume-wide refusal rather than retrying fallback.
                    refused_pools.add(key)
                    continue
                if acquired is not None:
                    staged = str(acquired)
                    _register_staged_path(stack, staged, source)
                    return staged
    except (OSError, WGSExtractError, ValueError) as error:
        logging.debug("Working copy skipped: %s", error)
    return source


def working_alignment(
    stack: ExitStack,
    source: str,
    *,
    access: AccessPattern,
    scope_fraction: float | None = None,
    disk: DiskNeeds = (),
    indexed: bool = True,
) -> str:
    suffix = Path(source).suffix.casefold()
    if suffix not in {".bam", ".cram"}:
        return source
    return working_path(
        stack,
        source,
        "cram" if suffix == ".cram" else "bam",
        access=access,
        scope_fraction=scope_fraction,
        disk=disk,
        indexed=indexed,
    )


def working_cram_reference(
    stack: ExitStack,
    alignment: str,
    reference: str | None,
    *,
    access: AccessPattern,
    scope_fraction: float | None = None,
    disk: DiskNeeds = (),
) -> str | None:
    if reference and alignment.casefold().endswith(".cram"):
        return working_path(
            stack,
            reference,
            "fasta",
            access=access,
            scope_fraction=scope_fraction,
            disk=disk,
        )
    return reference


def working_copy_caches() -> Iterator[WorkingCopyCache]:
    """Existing caches from the configured policy, without creating new ones."""
    policy = working_copy_policy()
    for base in dict.fromkeys(_directory_candidates(policy)):
        base = base.resolve()
        cache = WorkingCopyCache(base, policy)
        if _regular_directory(cache.root) and drive_speed(base) == "fast":
            yield cache


def slow_source(source: str | Path) -> bool:
    """Whether ``source`` sits on storage classified as slow (e.g. HDD or network)."""
    text = str(source)
    if is_url(text):
        return False
    try:
        resolved = absolute_path(text).resolve(strict=True)
    except OSError:
        return False
    return drive_speed(resolved) == "slow"


def min_max_regions(
    sites: Iterable[tuple[str, int]],
    *,
    padding: int = 0,
    lengths: Mapping[str, int] | None = None,
) -> list[str]:
    """Build one 1-based inclusive ``contig:min-max`` span per contig."""
    pad = max(0, int(padding))
    bounds: dict[str, list[int]] = {}
    for contig, pos in sites:
        position = int(pos)
        if contig not in bounds:
            bounds[contig] = [position, position]
        else:
            span = bounds[contig]
            if position < span[0]:
                span[0] = position
            if position > span[1]:
                span[1] = position
    regions: list[str] = []
    for contig, (lo, hi) in bounds.items():
        start = max(1, lo - pad)
        end = hi + pad
        if lengths is not None and (length := lengths.get(contig)):
            end = min(length, end)
            start = min(start, end)
        regions.append(f"{contig}:{start}-{end}")
    return regions


def _parse_region_span(
    region: str, lengths: Mapping[str, int]
) -> tuple[str, int, int] | None:
    if region in lengths:
        length = lengths[region]
        return (region, 0, length) if length > 0 else None
    contig, sep, coords = region.rpartition(":")
    if not sep or contig not in lengths:
        return None
    length = lengths[contig]
    if length <= 0:
        return None
    start_text, dash, end_text = coords.partition("-")
    if not start_text.isdigit():
        return None
    start = max(0, int(start_text) - 1)
    if not dash:
        end = min(length, start + 1)
    elif not end_text:
        end = length
    elif end_text.isdigit():
        end = min(length, int(end_text))
    else:
        return None
    return (contig, start, end) if end > start else None


def regions_scope_fraction(
    regions: Sequence[str], lengths: Mapping[str, int]
) -> float | None:
    """Fraction of the alignment's total contig length spanned by ``regions``."""
    total = sum(length for length in lengths.values() if length > 0)
    if total <= 0 or not regions:
        return None
    by_contig: dict[str, list[tuple[int, int]]] = {}
    for region in regions:
        parsed = _parse_region_span(region, lengths)
        if parsed is None:
            return None
        contig, start, end = parsed
        by_contig.setdefault(contig, []).append((start, end))
    covered = 0
    for intervals in by_contig.values():
        intervals.sort()
        cur_start, cur_end = intervals[0]
        for start, end in intervals[1:]:
            if start <= cur_end:
                cur_end = max(cur_end, end)
            else:
                covered += cur_end - cur_start
                cur_start, cur_end = start, end
        covered += cur_end - cur_start
    return min(1.0, covered / total)


def _reuse_existing_working_path(
    stack: ExitStack,
    files: tuple[Path, ...],
    policy: StorageSettings,
    *,
    disk: DiskNeeds,
    pools: SpacePools,
    input_pools: set[str],
) -> str | None:
    for base in _directory_candidates(policy):
        base = base.resolve()
        cache = WorkingCopyCache(base, policy)
        if not cache.root.is_dir():
            continue
        key = pools.key(cache.root)
        if key in input_pools or drive_speed(base) != "fast":
            continue
        reserve = _reserve(pools, key, disk)
        if reserve is None:
            continue
        try:
            acquired = cache.acquire(
                stack, files, reserve, allow_create=False, pools=pools
            )
        except _AdmissionRefused:
            continue
        if acquired is not None:
            staged = str(acquired)
            _register_staged_path(stack, staged, str(files[0]))
            return staged
    return None


def _slice_budget_estimate(source_size: int, scope_fraction: float | None) -> int:
    # A BAM slice can be ~1.5-2x larger than CRAM or hit a denser contig (e.g. chrM).
    floor = min(16 * _MIB, max(64 * 1024, source_size // 4))
    if scope_fraction is not None:
        scaled = int(source_size * min(1.0, max(0.0, scope_fraction) * 2.0))
        return max(floor, scaled)
    return max(floor, min(source_size, max(64 * _MIB, source_size // 10)))


def _terminate_process(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _stream_capped_output(
    cmd: Sequence[str],
    target: Path,
    *,
    remaining_bytes: int,
    label: str,
) -> int:
    """Stream a subprocess's stdout into ``target`` without exceeding ``remaining_bytes``."""
    from wgsextract_cli.core.utils import popen

    if remaining_bytes <= 0:
        raise _SliceOverflow(f"{label} left no remaining admitted budget")
    proc: subprocess.Popen[bytes] | None = None
    streamed = 0
    try:
        with target.open("wb") as writer:
            proc = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert proc.stdout is not None
            try:
                while chunk := proc.stdout.read(64 * 1024):
                    checkpoint()
                    if streamed + len(chunk) > remaining_bytes:
                        _terminate_process(proc)
                        raise _SliceOverflow(f"{label} exceeded admitted budget")
                    writer.write(chunk)
                    streamed += len(chunk)
            finally:
                proc.stdout.close()
            status = proc.wait()
            proc = None
            if status != 0:
                raise OSError(f"{label} exited with status {status}")
    except BaseException:
        _terminate_process(proc)
        raise
    return streamed


def _extract_slice_to_ssd(
    stack: ExitStack,
    source_path: Path,
    kind: Literal["bam", "cram"],
    regions: Sequence[str],
    *,
    cache: WorkingCopyCache,
    admitted_bytes: int,
    reserve: int,
    pools: SpacePools,
    reference: str | None,
    indexed: bool,
    threads: int,
    lengths: Mapping[str, int] | None,
) -> str | None:
    checkpoint()
    slice_stack = ExitStack()
    try:
        slice_key, slice_dir = cache.reserve_slice(
            slice_stack,
            str(source_path),
            admitted_bytes,
            reserve,
            pools=pools,
        )
        data_dir = slice_dir / "data"
        data_dir.mkdir(mode=0o700)
        out_bam = data_dir / f"{source_path.stem}.slice.bam"
        out_bai = Path(f"{out_bam}.bai")
        cmd = ["samtools", "view", "-M", "-O", "bam,level=1"]
        if threads > 1:
            cmd += ["-@", str(threads)]
        if kind == "cram" and reference:
            cmd += ["-T", str(reference)]
        bed_rows: list[tuple[str, int, int]] | None = None
        if len(regions) > 16 and lengths:
            parsed = [_parse_region_span(region, lengths) for region in regions]
            if all(item is not None for item in parsed):
                bed_rows = [item for item in parsed if item is not None]
        written = 0
        if bed_rows is not None:
            bed_bytes = "".join(f"{c}\t{s}\t{e}\n" for c, s, e in bed_rows).encode(
                "utf-8"
            )
            if len(bed_bytes) > admitted_bytes:
                raise _SliceOverflow("Slice BED exceeded admitted budget")
            bed = slice_dir / "slice.bed"
            bed.write_bytes(bed_bytes)
            written += len(bed_bytes)
            cmd += ["-L", str(bed), str(source_path)]
        else:
            cmd += [str(source_path), *regions]
        report(
            "working_copy",
            f"Extracting temporary SSD slice of {source_path.name} "
            f"({len(regions)} region{'s' if len(regions) != 1 else ''}).",
        )
        token = _SUPPRESS_PROVENANCE.set(True)
        try:
            written += _stream_capped_output(
                cmd,
                out_bam,
                remaining_bytes=admitted_bytes - written,
                label="samtools view",
            )
            checkpoint()
            if indexed:
                index_cmd = ["samtools", "index", "-b"]
                if threads > 1:
                    index_cmd += ["-@", str(threads)]
                index_cmd += ["-o", "-", str(out_bam)]
                bai_bytes = _stream_capped_output(
                    index_cmd,
                    out_bai,
                    remaining_bytes=admitted_bytes - written,
                    label="samtools index",
                )
                if bai_bytes <= 0:
                    raise OSError("samtools index produced an empty index")
                written += bai_bytes
        finally:
            _SUPPRESS_PROVENANCE.reset(token)
        cache._mark_slice_resident(slice_key, str(source_path), written)
        message = (
            f"Temporary SSD slice ready: {source_path.name} "
            f"({written / _MIB:.3g} MiB across {len(regions)} "
            f"region{'s' if len(regions) != 1 else ''}); removed when this job ends."
        )
        logging.info("%s", message)
        report("working_copy", message)
    except (
        _AdmissionRefused,
        _SliceOverflow,
        OSError,
        subprocess.SubprocessError,
        WGSExtractError,
        ValueError,
    ) as error:
        slice_stack.close()
        logging.debug("Temporary SSD slice skipped: %s", error)
        return None
    except BaseException:
        slice_stack.close()
        raise
    staged = str(out_bam)
    _register_staged_path(slice_stack, staged, str(source_path))
    stack.push(slice_stack)
    return staged


def working_alignment_slice(
    stack: ExitStack,
    source: str,
    regions: Sequence[str],
    *,
    reference: str | None = None,
    access: AccessPattern = "sampled",
    scope_fraction: float | None = None,
    disk: DiskNeeds = (),
    indexed: bool = True,
    threads: int = 1,
    lengths: Mapping[str, int] | None = None,
) -> str:
    """Stage targeted alignment regions on fast SSD using a 3-tier strategy:

    1. Reuse an already-cached full working copy on SSD if present (0 copy cost).
    2. For narrow regional scopes (<= 15% of genome, e.g. ``chrY``, ``chrM``, or
       bounded ``min..max`` marker intervals) from a slow source, admit a
       volume-locked claim and stream a disposable indexed BAM slice onto SSD,
       enforcing the admitted byte cap during extraction and indexing and
       deleting the slice when ``stack`` closes.
    3. For wider scopes (> 15%), delegate to ``working_alignment`` (which
       reuses an existing full copy if present, creates a new full copy in
       ``auto`` mode only at full scope 1.0 or in ``always`` mode, and
       otherwise reads the original directly).
    """
    suffix = Path(source).suffix.casefold()
    if suffix not in {".bam", ".cram"}:
        return source
    policy = working_copy_policy()
    if (
        policy.working_copies == "never"
        or not policy.working_copy_max_size
        or is_url(source)
    ):
        return source
    kind: Literal["bam", "cram"] = "cram" if suffix == ".cram" else "bam"
    try:
        path = absolute_path(source)
        if not read_scope.may_follow(path) or not path.is_file():
            return source
        files = _files(path, kind)
        if not files or (indexed and len(files) < 2):
            return source
        pools = SpacePools()
        input_pools = {pools.key(file) for file in files}
        reused = _reuse_existing_working_path(
            stack,
            files,
            policy,
            disk=disk,
            pools=pools,
            input_pools=input_pools,
        )
        if reused is not None:
            return reused
        effective_scope = (
            scope_fraction
            if scope_fraction is not None
            else (regions_scope_fraction(regions, lengths) if lengths else None)
        )
        if not regions or (
            effective_scope is not None and effective_scope > _SLICE_MAX_SCOPE
        ):
            return working_alignment(
                stack,
                source,
                access=access,
                scope_fraction=effective_scope,
                disk=disk,
                indexed=indexed,
            )
        if kind == "cram" and not reference:
            return source
        if (
            policy.working_copies == "auto"
            and drive_speed(path.resolve(strict=True)) != "slow"
        ):
            return source
        estimated = _slice_budget_estimate(path.stat().st_size, effective_scope)
        checked_pools: set[str] = set()
        for base in _directory_candidates(policy):
            base = absolute_path(base)
            ancestor = existing_ancestor(base)
            key = pools.key(ancestor)
            if (
                key in input_pools
                or key in checked_pools
                or drive_speed(ancestor) != "fast"
            ):
                continue
            reserve = _reserve(pools, key, disk)
            if reserve is None:
                continue
            cache = WorkingCopyCache(base, policy)
            extracted = _extract_slice_to_ssd(
                stack,
                path,
                kind,
                regions,
                cache=cache,
                admitted_bytes=estimated,
                reserve=reserve,
                pools=pools,
                reference=reference,
                indexed=indexed,
                threads=max(1, int(threads)),
                lengths=lengths,
            )
            if extracted is not None:
                return extracted
            checked_pools.add(key)
    except (OSError, WGSExtractError, ValueError) as error:
        logging.debug("Working alignment slice skipped: %s", error)
    return source
