"""Host and cgroup-v2 memory probes and memory-string parsing shared across core."""

from __future__ import annotations

__lazy_modules__ = ["psutil"]

import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import psutil

# A read file decodes to at most this many bytes of records: even
# reference-compressed CRAM with binned qualities holds fewer than 16 bases per
# byte, and a record takes about 5.4 bytes per base.
DECODED_BYTES_PER_INPUT_BYTE = 96


def parse_memory(memory: str) -> tuple[float, str]:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([GgMm])(?:[Bb])?\s*", memory)
    if not match:
        raise ValueError(f"Invalid memory value: {memory}")
    return float(match.group(1)), match.group(2).upper()


def _memory_attr(name: str, default: Any) -> Any:
    """Read live monkeypatches on ``alignment.memory`` if already loaded."""
    loaded = sys.modules.get(f"{__package__}.memory")
    if loaded is None:
        return default
    return getattr(loaded, name, default)


def available_memory() -> int:
    """Reclaimable physical memory, using psutil's native API on Windows too."""
    psutil_mod = _memory_attr("psutil", psutil)
    cgroup_avail = _memory_attr("_cgroup_available_memory", _cgroup_available_memory)
    available = max(0, int(psutil_mod.virtual_memory().available))
    capped = cgroup_avail()
    return min(available, capped) if capped is not None else available


def total_memory() -> int:
    """All the memory a run here could ever have: the computer's RAM, or a
    Linux cgroup's lower limit, and never less than is available now."""
    psutil_mod = _memory_attr("psutil", psutil)
    cgroup_limits = _memory_attr("_cgroup_limits", _cgroup_limits)
    avail_fn = _memory_attr("available_memory", available_memory)
    total = int(psutil_mod.virtual_memory().total)
    limits = [limit for _, limit in cgroup_limits()]
    # A cgroup's limit binds whatever is free; without one, free memory
    # measured elsewhere (a container's) can exceed the host's total.
    return min([total, *limits]) if limits else max(total, int(avail_fn()))


def current_available_memory() -> int:
    """Honor live ``alignment.memory.available_memory`` monkeypatches when loaded."""
    available_fn = _memory_attr("available_memory", available_memory)
    return int(available_fn())


def current_total_memory() -> int:
    """Honor live ``alignment.memory.total_memory`` monkeypatches when loaded."""
    total_fn = _memory_attr("total_memory", total_memory)
    return int(total_fn())


def _cgroup_limits(
    membership: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
    mountinfo: Path = Path("/proc/self/mountinfo"),
) -> list[tuple[Path, int]]:
    """This process's cgroup-v2 group and its ancestors that cap memory, with
    their memory.max."""
    try:
        relative = next(
            line[3:]
            for line in membership.read_text(encoding="utf-8").splitlines()
            if line.startswith("0::")
        )
    except (OSError, StopIteration):
        return []
    path = PurePosixPath(relative)
    if ".." in path.parts:
        group = root
    else:
        mounted = _cgroup_mount_root(root, mountinfo)
        try:
            path = path.relative_to(mounted)
        except ValueError:
            # Membership may already be relative to a cgroup namespace.
            path = PurePosixPath(relative.lstrip("/"))
        group = root / str(path)
    # A container can expose only the namespace root rather than the
    # host-relative membership path.
    if not group.is_dir():
        group = root
    limits = []
    while True:
        try:
            limit = (group / "memory.max").read_text(encoding="utf-8").strip()
            if limit != "max":
                limits.append((group, int(limit)))
        except (OSError, ValueError):
            pass
        if group == root:
            return limits
        group = group.parent


def _cgroup_available_memory(
    membership: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
    mountinfo: Path = Path("/proc/self/mountinfo"),
) -> int | None:
    """Honor Linux cgroup-v2 ancestor caps, not just the host's free RAM."""
    budgets = []
    for group, limit in _cgroup_limits(membership, root, mountinfo):
        try:
            current = int((group / "memory.current").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        reclaimable = 0
        try:
            for line in (
                (group / "memory.stat").read_text(encoding="utf-8").splitlines()
            ):
                name, value = line.split()
                if name == "inactive_file":
                    reclaimable = int(value)
        except (OSError, ValueError):
            pass
        budgets.append(min(limit, max(0, limit - current + reclaimable)))
    return min(budgets) if budgets else None


def _cgroup_mount_root(root: Path, mountinfo: Path) -> PurePosixPath:
    """Translate the visible cgroup2 mount's filesystem-root offset."""

    def decoded(value: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)

    try:
        for line in mountinfo.read_text(encoding="utf-8").splitlines():
            fields = line.split()
            try:
                separator = fields.index("-")
                if (
                    fields[separator + 1] == "cgroup2"
                    and Path(decoded(fields[4])) == root
                ):
                    return PurePosixPath(decoded(fields[3]))
            except (ValueError, IndexError):
                continue
    except OSError:
        pass
    return PurePosixPath("/")
