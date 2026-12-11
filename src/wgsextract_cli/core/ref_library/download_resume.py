"""Source binding for single-connection download partials."""

import hashlib
import json
import logging
import os
from pathlib import Path, PurePath

from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.pinned_folder import open_staged

from .segmented import PARTIAL_LABEL, Revision


def partial_paths(destination: PurePath) -> tuple[Path, ...]:
    """Files a resumable transfer can write beside its target."""
    return tuple(
        Path(f"{destination}{suffix}")
        for suffix in (
            ".partial",
            ".partial.source",
            ".partial.segments",
            ".partial.segments.tmp",
        )
    )


def read_source(partial: Path) -> tuple[str, Revision] | None:
    """The URL digest and version recorded beside a single-connection partial."""
    path = Path(f"{partial}.source")
    try:
        with reference_read(path):
            record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    revision = Revision.from_json(record)
    if revision is None or not isinstance(record.get("url_sha256"), str):
        return None
    return record["url_sha256"], revision


def write_source(url: str, partial: Path, revision: Revision) -> None:
    record = {"url_sha256": hashlib.sha256(url.encode()).hexdigest()}
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    with open_staged(f"{partial}.source", flags, "wb", label=PARTIAL_LABEL) as f:
        f.write((json.dumps({**record, **revision.to_json()}) + "\n").encode())


def bind_single_partial(url: str, partial: Path) -> None:
    """Drop a partial from another URL or of unknown source; keep a match."""
    source = read_source(partial)
    digest = hashlib.sha256(url.encode()).hexdigest()
    if source is None or source[0] != digest:
        if partial.exists():
            logging.info(
                "Partial download has a different or unknown source; restarting."
            )
            partial.unlink()
        source = (digest, Revision())
    write_source(url, partial, source[1])
