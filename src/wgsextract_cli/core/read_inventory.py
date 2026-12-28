"""Observe library read paths without reading contents; preserve saved choices."""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.read_names import read_name
from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs
from wgsextract_cli.core.read_set import (
    Availability,
    ReadCandidate,
    ReadChoice,
    ReadSetRequest,
    ReadSetResolution,
    resolve_read_set,
)
from wgsextract_cli.core.utils import UsageError

READ_SLOTS = ("fastq_r1", "fastq_r2")


def observe_read(
    path: Path, origin: Literal["lab", "generated"] = "lab"
) -> ReadCandidate:
    role, family, extension = read_name(path)
    identity = None
    size = 0
    availability: Availability = "available"
    folder = str(path.parent.absolute())
    try:
        if is_cloud_offline_path(path):
            availability = "online_only"
        else:
            info = path.stat()
            size = info.st_size
            if stat.S_ISDIR(info.st_mode):
                availability = "unknown"
            inode = getattr(info, "st_ino", 0)
            if inode and availability == "available":
                identity = f"{info.st_dev}:{inode}"
            folder = str(path.parent.resolve())
    except FileNotFoundError:
        availability = "missing"
    except (OSError, ValueError, RuntimeError):
        availability = "unknown"
    return ReadCandidate(
        str(path),
        role,
        family,
        os.path.normcase(folder),
        extension,
        origin,
        availability,
        identity,
        size,
    )


def saved_read_choice(existing: dict[str, Path]) -> ReadChoice | None:
    r1, r2 = (existing.get(slot) for slot in READ_SLOTS)
    if r1 is None and r2 is None:
        return None
    return ReadChoice(
        observe_read(r1) if r1 else None, observe_read(r2) if r2 else None
    )


def legacy_ranked_read_default(
    result: ReadSetResolution, ranked_paths: Sequence[Path]
) -> ReadSetResolution:
    """Keep current automatic ranking for independent usable sets in one tier.

    Requiring a choice among multi-lane sets is an owner-held policy change.
    Never rank away an orphan, an unavailable input, or competing mates of one
    file. Size and path provide a shared, registration-order-independent ranking.
    """
    if result.status != "ambiguous" or result.reason != "multiple_sets":
        return result
    choices = result.candidates
    checked = [
        _check_selected_identity(resolve_read_set(ReadSetRequest(explicit=choice)))
        for choice in choices
    ]
    if not choices or any(
        item.status not in {"complete_pair", "single_end"} for item in checked
    ):
        return result
    for mate in ("r1", "r2"):
        keys = [
            file.identity or file.path
            for choice in choices
            if (file := getattr(choice, mate)) is not None
        ]
        if len(keys) != len(set(keys)):
            return result
    del ranked_paths  # Input/registration order is not a selection criterion.

    def rank(index: int) -> tuple[bool, bool, int, str]:
        r1 = choices[index].r1
        assert r1 is not None
        return r1.origin != "lab", r1.role != "r1", -r1.size, r1.path

    return checked[min(range(len(choices)), key=rank)]


def resolve_library_reads(
    candidates: tuple[ReadCandidate, ...], existing: dict[str, Path]
) -> ReadSetResolution:
    saved = saved_read_choice(existing)
    return _check_selected_identity(
        resolve_read_set(ReadSetRequest(candidates, saved=saved))
    )


def _check_selected_identity(result: ReadSetResolution) -> ReadSetResolution:
    if result.status == "complete_pair" and result.selected is not None:
        assert result.selected.r1 is not None and result.selected.r2 is not None
        try:
            validate_read_pair_inputs(
                "reads align",
                Path(result.selected.r1.path),
                Path(result.selected.r2.path),
            )
        except UsageError:
            return replace(result, status="invalid", reason="same_file", warnings=())
    return result
