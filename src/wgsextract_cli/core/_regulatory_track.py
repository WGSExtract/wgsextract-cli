"""Read-only SCREEN cCRE BED track path and provenance verification."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
from pathlib import Path

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.ref_library.assets import resolve_reference_library

LABEL = "ENCODE SCREEN cCRE Registry v4"
BUILD = "hg38"
URL = "https://downloads.wenglab.org/Registry-V4/GRCh38-cCREs.bed"
SHA256 = "a292aea64edea7efbef275140b78116efdef1bea5b729dc9e5513421dc868dda"
SIZE = 129_083_055
TERMS = "https://www.genome.ucsc.edu/ENCODE/terms.html"
_TABLE = "screen-v4-hg38.bed.gz"


def path(reflib: str | None) -> Path:
    return Path(resolve_reference_library(reflib), "downloads", _TABLE)


def install_command(table: Path) -> str:
    return shlex.join(
        [
            "wgsextract",
            "ref",
            "regulatory",
            "--source",
            "screen",
            "--build",
            BUILD,
            "--ref",
            str(table.parent.parent),
            "--download",
        ]
    )


def missing(table: Path) -> str:
    return (
        f"{LABEL} (GRCh38) is missing or damaged. "
        f"To fix this, run: {install_command(table)}"
    )


def index(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".tbi")


def marker(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".json")


def _allowed(table: Path) -> bool:
    return all(
        read_scope.may_follow(file)
        for file in (table.parent, table, index(table), marker(table))
    )


def _sha256(file: Path) -> str:
    digest = hashlib.sha256()
    with reference_read(file), file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _live_source_pins() -> tuple[str, str]:
    """Read live URL/SHA256 from ``regulatory_data`` if already loaded, without importing it."""
    loaded = sys.modules.get(f"{__package__}.regulatory_data")
    if loaded is None:
        return URL, SHA256
    return getattr(loaded, "URL", URL), getattr(loaded, "SHA256", SHA256)


def _is_source(data: dict[str, str]) -> bool:
    url, sha256 = _live_source_pins()
    return (
        data["origin"] == "upstream"
        and data["source_sha256"] == sha256
        and data["source_url"] == url
    ) or (
        data["origin"] == "local-import"
        and bool(re.fullmatch(r"[a-f0-9]{64}", data["source_sha256"]))
    )


def provenance(table: Path, *, verify: bool = False) -> dict[str, str] | None:
    """Return provenance only for a complete (and optionally verified) install."""
    if not _allowed(table):
        return None
    try:
        receipt = marker(table)
        with reference_read(receipt):
            raw = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        data = {
            k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)
        }
        if not (
            data["release"] == LABEL
            and data["build"] == BUILD
            and _is_source(data)
            and table.is_file()
            and index(table).is_file()
        ):
            return None
        if verify and (
            data["bed_sha256"] != _sha256(table)
            or data["index_sha256"] != _sha256(index(table))
        ):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return data
