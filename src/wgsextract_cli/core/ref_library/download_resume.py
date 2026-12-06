"""Source binding for single-connection download partials."""

import hashlib
import json
import logging
from pathlib import Path, PurePath

from .segmented import Revision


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
    try:
        record = json.loads(Path(f"{partial}.source").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    revision = Revision.from_json(record)
    if revision is None or not isinstance(record.get("url_sha256"), str):
        return None
    return record["url_sha256"], revision


def write_source(url: str, partial: Path, revision: Revision) -> None:
    record = {"url_sha256": hashlib.sha256(url.encode()).hexdigest()}
    Path(f"{partial}.source").write_text(
        json.dumps({**record, **revision.to_json()}) + "\n",
        encoding="utf-8",
        newline="\n",
    )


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
