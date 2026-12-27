"""Read-only GTEx v10 eQTL track path and receipt verification."""

from __future__ import annotations

__lazy_modules__ = ["sqlite3"]

import hashlib
import json
import re
import shlex
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PurePath

from wgsextract_cli.core import gtex_pairs, read_scope, resource_releases
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.download_progress import CancelEvent
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import sqlite_readonly_uri
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.utils import WGSExtractError

LABEL = "GTEx v10 SuSiE eQTL"
BUILD = "hg38"
_DATABASE = "gtex-v10-susie-eqtl-hg38.sqlite"
_SCHEMA = 1


def resource(pairs: str | None) -> str:
    return "gtex-pairs" if pairs is not None else "gtex"


def _database(pairs: str | None) -> str:
    if pairs is None:
        return _DATABASE
    gtex_pairs.validate_tissue(pairs)
    return f"gtex-v10-pairs-{pairs}-hg38.sqlite"


def path(reflib: str | None, pairs: str | None = None) -> Path:
    return Path(resolve_reference_library(reflib), "downloads", _database(pairs))


def receipt_path(table: PurePath) -> Path:
    return Path(str(table) + ".json")


def _track_paths(table: PurePath) -> tuple[Path, ...]:
    return (Path(str(table.parent)), Path(str(table)), receipt_path(table))


def install_flags(pairs: str | None) -> list[str]:
    return [] if pairs is None else ["--pairs", pairs]


def label(pairs: str | None) -> str:
    return LABEL if pairs is None else f"{gtex_pairs.LABEL} ({pairs})"


def missing(table: Path, pairs: str | None = None) -> str:
    install = shlex.join(
        ["wgsextract", "data", "get", "gtex", "--ref", str(table.parent.parent), *install_flags(pairs)]
    )  # fmt: skip
    return f"{label(pairs)} (GRCh38) is missing or damaged. To fix this, run: {install}"


def _allowed(table: Path) -> bool:
    return all(read_scope.may_follow(item) for item in _track_paths(table))


class GtexPathError(WGSExtractError):
    """The track is outside the folders this run may read."""


def require_allowed(table: Path) -> None:
    if not _allowed(table):
        raise GtexPathError(f"GTEx track is outside allowed reference folders: {table}")


def _source(pairs: str | None) -> dict[str, str]:
    release = resource_releases.pinned_resource(resource(pairs), BUILD)
    source = {
        "release": release["version"],
        "build": BUILD,
        "source_url": release["upstream_url"],
        "source_sha256": release["sha256"],
        "terms": release["licence_url"],
        "credit": release["attribution"],
    }
    if pairs is not None:
        source["tissue"] = pairs
        source["retrieved_at"] = release["retrieved_at"]
    return source


def _generation(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"{path} is not a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sha256(path: Path, cancel: CancelEvent | None = None) -> str:
    digest = hashlib.sha256()
    with reference_read(path), path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 << 20), b""):
            if cancel and cancel.is_set():
                raise WGSExtractError("Cancelled.")
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def open_track(
    table: Path,
    *,
    pairs: str | None = None,
    verify: bool = False,
    cancel: CancelEvent | None = None,
) -> Iterator[tuple[sqlite3.Connection, dict[str, str]]]:
    """Read one immutable generation; the installer replaces, never edits it."""
    require_allowed(table)
    receipt = receipt_path(table)
    error = missing(table, pairs)

    def generations() -> tuple[tuple[int, int, int, int, int], ...]:
        try:
            return _generation(table), _generation(receipt)
        except OSError as exc:
            raise WGSExtractError(error) from exc

    with ExitStack() as connection:
        try:
            generation = generations()
            source = _source(pairs)
            with reference_read(receipt):
                document = json.loads(receipt.read_text(encoding="utf-8"))
            digest = (
                document.get("database_sha256") if isinstance(document, dict) else None
            )
            if (
                not isinstance(digest, str)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or any(document.get(key) != value for key, value in source.items())
                or verify
                and digest != _sha256(table, cancel)
            ):
                raise WGSExtractError(error)
            uri = sqlite_readonly_uri(table.absolute(), immutable=True)
            with reference_read(table):
                db = connection.enter_context(closing(sqlite3.connect(uri, uri=True)))
            db.execute("PRAGMA trusted_schema=OFF")
            fields = (
                "cs, pip, afc" if pairs is None else ", ".join(gtex_pairs.TSV_COLUMNS)
            )
            sample = db.execute(
                f"SELECT chrom, pos, ref, alt, ordinal, tissue, gene, gene_name, "
                f"{fields} FROM association LIMIT 1"
            ).fetchone()
            if (
                db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA
                or not sample
                or generation != generations()
            ):
                raise WGSExtractError(error)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise WGSExtractError(error) from exc
        try:
            yield db, {**source, "database_sha256": digest}
        except sqlite3.Error as exc:
            raise WGSExtractError(error) from exc
        if generation != generations():
            raise WGSExtractError(error)


def installed(table: Path, *, pairs: str | None = None, verify: bool = False) -> bool:
    try:
        with open_track(table, pairs=pairs, verify=verify):
            return True
    except OnlineOnlyError:
        raise
    except WGSExtractError:
        return False
