"""Metadata-only identity validation for explicit read-consumer inputs."""

from __future__ import annotations

import os
from pathlib import Path

from wgsextract_cli.core.read_set import (
    ReadCandidate,
    ReadChoice,
    ReadSetRequest,
    resolve_read_set,
)
from wgsextract_cli.core.utils import UsageError

SAME_READ_FILE_MESSAGE = "--r1 and --r2 must name two distinct read files."


def validate_read_pair_inputs(command: str, r1: Path | None, r2: Path | None) -> None:
    """Reject aliases without opening reads or changing their path spellings.

    Missing/unreadable inputs remain the consumer's responsibility. Stat accepts
    streams as well as regular files; neither stdin nor a FIFO is opened here.
    Filename classification and discovery are not part of this boundary check.
    """
    if (
        command not in {"reads align", "reads realign", "qc fastp"}
        or r1 is None
        or r2 is None
    ):
        return
    first, second = Path(r1).expanduser(), Path(r2).expanduser()
    try:
        first_stat, second_stat = first.stat(), second.stat()
    except (OSError, ValueError):
        return
    first_inode = getattr(first_stat, "st_ino", 0)
    second_inode = getattr(second_stat, "st_ino", 0)
    same_file = bool(first_inode and second_inode) and os.path.samestat(
        first_stat, second_stat
    )
    try:
        same_file = same_file or first.resolve() == second.resolve()
    except (OSError, RuntimeError, ValueError):
        # A failed canonical-path lookup does not invalidate observed identity.
        pass
    first_identity = f"{first_stat.st_dev}:{first_inode}" if first_inode else None
    second_identity = f"{second_stat.st_dev}:{second_inode}" if second_inode else None
    if same_file:
        # Canonical path equality still proves an alias when file IDs are absent.
        first_identity = second_identity = (
            first_identity or second_identity or "resolved_path"
        )
    # Roles are the explicit input slots, not inferred filename mate labels.
    # Only the resolver's identity result is used; other validation stays with
    # its existing consumer, and these observations are never persisted.
    choice = ReadChoice(
        ReadCandidate(str(r1), "r1", "", "", "", identity=first_identity),
        ReadCandidate(str(r2), "r2", "", "", "", identity=second_identity),
        "explicit_run",
    )
    resolution = resolve_read_set(ReadSetRequest(explicit=choice))
    if resolution.reason == "same_file":
        raise UsageError(SAME_READ_FILE_MESSAGE)
