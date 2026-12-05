"""Free-space pool identities and the shared index of working-copy cache roots."""

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from uuid import UUID

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.drive_speed import existing_ancestor
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.storage_placement import linux_mounts


def _btrfs_pool(source: str) -> str | None:
    if not Path(source).is_absolute():
        return None
    try:
        device = Path(source).resolve()
    except (OSError, RuntimeError):
        return None
    try:
        for filesystem in Path("/sys/fs/btrfs").iterdir():
            if (filesystem / "devices" / device.name).exists():
                return f"btrfs-{UUID(filesystem.name)}"
    except (OSError, ValueError):
        pass
    return f"btrfs-source-{hashlib.sha256(os.fsencode(device)).hexdigest()}"


class SpacePools:
    """Resolve paths against one snapshot of Linux mountinfo per admission."""

    def __init__(self) -> None:
        self._mounts = linux_mounts() if sys.platform == "linux" else {}
        self._btrfs: dict[str, str | None] = {}

    def key(self, path: Path, info: os.stat_result | None = None) -> str:
        if info is None:
            path = existing_ancestor(path)
            info = path.stat()
        if self._mounts:
            try:
                location = PurePosixPath(path.resolve())
            except (OSError, RuntimeError):
                return str(info.st_dev)
            for parent in (location, *location.parents):
                mount = self._mounts.get(parent)
                if mount is None:
                    continue
                fs, source = mount
                if fs == "btrfs":
                    if source not in self._btrfs:
                        self._btrfs[source] = _btrfs_pool(source)
                    return self._btrfs[source] or str(info.st_dev)
                if fs == "zfs":
                    pool = source.partition("/")[0]
                    if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.:-]*", pool):
                        return f"zfs-{pool}"
                break
        return str(info.st_dev)  # Volume serial on Windows.


class RootRegistry:
    def __init__(self, path: Path, root: Path) -> None:
        self.path = path
        self.root = root
        try:
            self._document = json.loads(path.read_bytes())
        except FileNotFoundError:
            self._document = []
        if not isinstance(self._document, list):
            raise ValueError("Invalid working-copy reservation registry")

    def peers(
        self, pools: SpacePools, key: str, info: os.stat_result
    ) -> Iterator[Path]:
        for name in self._document:
            if not isinstance(name, str):
                raise ValueError("Invalid working-copy reservation root")
            peer = Path(name)
            if not peer.is_absolute() or peer.name != self.root.name:
                raise ValueError("Invalid working-copy reservation root")
            if peer == self.root:
                continue
            try:
                peer_info = peer.stat()
            except FileNotFoundError:
                continue
            if (info.st_ino and os.path.samestat(info, peer_info)) or pools.key(
                peer, peer_info
            ) != key:
                continue
            yield peer

    def publish(self, active: set[Path]) -> None:
        # Publish before creating a pin. Live kernel pin locks remain authoritative.
        roots = sorted(map(str, active | {self.root}))
        if roots != self._document:
            atomic_write(self.path, json.dumps(roots).encode())


@contextmanager
def locked_registry(directory: Path, key: str, root: Path) -> Iterator[RootRegistry]:
    # A pool named "tank.guard" must not collide with the guard for "tank".
    path = directory / hashlib.sha256(key.encode()).hexdigest()
    with exclusive_lock(path, checkpoint=checkpoint):
        yield RootRegistry(path, root)
