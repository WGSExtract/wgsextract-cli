"""Disk volume identification and reservation totals (no job-path or spec imports)."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.folder_scope import is_network_path

VolumeKey = tuple[str, str | int]


@dataclass(frozen=True)
class DiskAmount:
    known: int = 0
    unknown_jobs: int = 0

    @property
    def total(self) -> int | None:
        return None if self.unknown_jobs else self.known

    def __add__(self, other: DiskAmount) -> DiskAmount:
        return DiskAmount(
            self.known + other.known, self.unknown_jobs + other.unknown_jobs
        )


@dataclass(frozen=True)
class DiskPlan:
    amounts: dict[VolumeKey, DiskAmount]
    unknown_device: bool = False


class VolumeLookup:
    def __init__(self) -> None:
        self.mounts: list[tuple[Path, str | None]] = []
        if sys.platform == "linux":
            import psutil

            try:
                self.mounts = sorted(
                    (
                        (
                            Path(part.mountpoint),
                            part.device if part.fstype == "btrfs" else None,
                        )
                        for part in psutil.disk_partitions(all=True)
                    ),
                    key=lambda mount: len(mount[0].parts),
                    reverse=True,
                )
            except (OSError, psutil.Error):
                pass

    def of(self, path: str | Path) -> VolumeKey | None:
        """Resolve not-yet-created output directories against their first ancestor."""
        if not path or is_network_path(str(path)):
            return None
        try:
            current = Path(path).resolve()
            if is_network_path(str(current)):
                return None
            while True:
                try:
                    device = current.stat().st_dev
                    break
                except FileNotFoundError:
                    if current.parent == current:
                        return None
                    current = current.parent
        except (OSError, RuntimeError, ValueError):
            return None
        # Btrfs's st_dev and statfs FSID are per subvolume, not capacity pool.
        source = next(
            (name for mount, name in self.mounts if current.is_relative_to(mount)), None
        )
        return ("btrfs", source) if source else ("device", device)
