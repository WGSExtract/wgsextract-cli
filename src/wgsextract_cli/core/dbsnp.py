"""dbSNP 157 common human rsIDs (~42-44M variants) and offline SQLite lookup index."""

from __future__ import annotations

__lazy_modules__ = ["sqlite3"]

import contextlib
import gzip
import hashlib
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid
import zlib
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.annotation_resources import _check_indexed
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dbsnp_paths import (
    DBSNP_BUILDS as DBSNP_BUILDS,
)
from wgsextract_cli.core.dbsnp_paths import (
    DBSNP_INDEX_SHA256 as DBSNP_INDEX_SHA256,
)
from wgsextract_cli.core.dbsnp_paths import (
    DBSNP_RELEASE as DBSNP_RELEASE,
)
from wgsextract_cli.core.dbsnp_paths import (
    DBSNP_SIZES as DBSNP_SIZES,
)
from wgsextract_cli.core.dbsnp_paths import (
    DBSNP_SOURCES as DBSNP_SOURCES,
)
from wgsextract_cli.core.dbsnp_paths import (
    _require_build as _require_build,
)
from wgsextract_cli.core.dbsnp_paths import (
    _search_dirs as _search_dirs,
)
from wgsextract_cli.core.dbsnp_paths import (
    dbsnp_sqlite_copies as dbsnp_sqlite_copies,
)
from wgsextract_cli.core.dbsnp_paths import (
    dbsnp_sqlite_path as dbsnp_sqlite_path,
)
from wgsextract_cli.core.dbsnp_paths import (
    dbsnp_sqlite_pin as dbsnp_sqlite_pin,
)
from wgsextract_cli.core.dbsnp_paths import (
    dbsnp_vcf_path as dbsnp_vcf_path,
)
from wgsextract_cli.core.dbsnp_paths import (
    find_dbsnp_sqlite as find_dbsnp_sqlite,
)
from wgsextract_cli.core.dbsnp_paths import (
    find_dbsnp_vcf as find_dbsnp_vcf,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.download_progress import (
    CancelEvent,
    DownloadCancelled,
    ProgressCallback,
)
from wgsextract_cli.core.errors import NetworkRestricted
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.prebuilt_indexes import DbsnpSqlitePin
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    verify_indexed_download,
)
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.ref_library.layout import (
    download_dirs as download_dirs,
)
from wgsextract_cli.core.ref_library.layout import (
    download_path as download_path,
)
from wgsextract_cli.core.ref_library.layout import (
    downloads_dir,
)
from wgsextract_cli.core.utils import (
    WGSExtractError,
    get_resource_threads,
    popen,
    run_command,
)

if TYPE_CHECKING:
    import numpy as np

DBSNP_TERMS = (
    "NCBI dbSNP data are public domain "
    "(https://www.ncbi.nlm.nih.gov/home/about/policies/)."
)

DBSNP_SCHEMA_VERSION = "1"
_RSID_BYTES_RE = re.compile(rb"^[rR][sS]([0-9]+)$")
_RSID_STR_RE = re.compile(r"^rs([0-9]+)$", re.IGNORECASE)
_BGZF_EOF = bytes.fromhex("1f8b08040000000000ff0600424302001b0003000000000000000000")
_BATCH_SIZE = 500_000
# rsIDs are sorted in ranges of 2**26, so memory stays bounded.
_RANGE_BITS = 26
_SOURCE_RE = re.compile(r"^dbSNP_b([0-9]+)_common$")
_VCF_RELEASE_RE = re.compile(rb"^##dbSNP_BUILD_ID=([0-9]+)\s*$", re.MULTILINE)
_MAX_DBSNP_SQLITE_BYTES = 4 * 1024 * 1024 * 1024
_DECOMPRESS_CHUNK = 1 << 20


def _load_zstd() -> Any:
    if sys.version_info >= (3, 14):
        return import_module("compression.zstd")
    return import_module("backports.zstd")


def _decompress_prebuilt_sqlite(
    archive_path: Path,
    dest_path: Path,
    fmt: str,
    *,
    cancel_event: CancelEvent | None = None,
    max_bytes: int = _MAX_DBSNP_SQLITE_BYTES,
) -> tuple[str, int]:
    """Stream-decompress a ``.zst`` or ``.gz`` SQLite archive, returning ``(sha256, size)``."""
    digest = hashlib.sha256()
    total = 0
    if fmt == "zst":
        zstd = _load_zstd()
        zstd_error: type[BaseException] = zstd.ZstdError
        opener = partial(zstd.open, archive_path, "rb")
    elif fmt == "gz":
        zstd_error = zlib.error
        opener = partial(gzip.open, archive_path, "rb")
    else:
        raise WGSExtractError(f"Unsupported prebuilt dbSNP SQLite format: {fmt!r}")
    try:
        with opener() as reader, dest_path.open("wb") as writer:
            while True:
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelled("dbSNP installation cancelled.")
                chunk = reader.read(_DECOMPRESS_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise WGSExtractError(
                        f"Decompressed dbSNP SQLite index exceeds {max_bytes} byte limit."
                    )
                digest.update(chunk)
                writer.write(chunk)
    except zstd_error as exc:
        raise WGSExtractError(
            f"Corrupt {fmt} stream in {archive_path.name}: {exc}"
        ) from exc
    if total == 0:
        raise WGSExtractError(f"Decompressed {archive_path.name} is empty.")
    return digest.hexdigest(), total


def _vcf_matches_prebuilt_pin(
    vcf_path: Path,
    pin: DbsnpSqlitePin,
    *,
    vcf_verified_this_run: bool,
) -> bool:
    """Return True when ``vcf_path`` is confirmed to be the exact pinned VCF."""
    if vcf_verified_this_run:
        return True
    expected_size = DBSNP_SIZES.get(DBSNP_SOURCES[pin.build][0])
    try:
        if expected_size is not None and vcf_path.stat().st_size != expected_size:
            return False
        _verify_sha256(vcf_path, pin.vcf_sha256, vcf_path.name)
    except OnlineOnlyError:
        raise
    except (OSError, WGSExtractError):
        return False
    return True


def install_prebuilt_rsid_sqlite(
    sqlite_path: Path,
    build: str,
    pin: DbsnpSqlitePin,
    *,
    expected_release: str = DBSNP_RELEASE,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> bool:
    """Download, verify, decompress, and atomically publish a prebuilt rsID SQLite DB.

    Returns True on success. Returns False on network, checksum, decompression,
    or validation failure so ``install_dbsnp`` can fall back to local building.
    Propagates cancellation and ``OnlineOnlyError``.
    """
    build = _require_build(build)
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    logging.info("Downloading prebuilt offline rsID search index (%s)...", build)
    try:
        with tempfile.TemporaryDirectory(
            dir=sqlite_path.parent, prefix=".dbsnp-prebuilt-"
        ) as work:
            work_dir = Path(work)
            archive_path = work_dir / f"{sqlite_path.name}.{pin.format}"
            if not download_file(
                pin.url,
                str(archive_path),
                progress_callback,
                cancel_event,
                expected_sha256=pin.sha256,
                large=True,
            ):
                if cancel_event and cancel_event.is_set():
                    raise WGSExtractError("dbSNP installation cancelled.")
                logging.warning(
                    "Prebuilt rsID index for %s could not be downloaded; building locally.",
                    build,
                )
                return False
            if cancel_event and cancel_event.is_set():
                raise WGSExtractError("dbSNP installation cancelled.")
            _verify_sha256(archive_path, pin.sha256, archive_path.name)
            staged_sqlite = work_dir / f".{sqlite_path.name}.staged"
            uncompressed_sha256, uncompressed_size = _decompress_prebuilt_sqlite(
                archive_path,
                staged_sqlite,
                pin.format,
                cancel_event=cancel_event,
            )
            if (
                pin.uncompressed_sha256 is not None
                and uncompressed_sha256 != pin.uncompressed_sha256
            ):
                raise WGSExtractError(
                    f"Decompressed SHA-256 mismatch for {sqlite_path.name}: "
                    f"expected {pin.uncompressed_sha256}, got {uncompressed_sha256}."
                )
            if (
                pin.uncompressed_size is not None
                and uncompressed_size != pin.uncompressed_size
            ):
                raise WGSExtractError(
                    f"Decompressed size mismatch for {sqlite_path.name}: "
                    f"expected {pin.uncompressed_size}, got {uncompressed_size}."
                )
            if not validate_rsid_sqlite(staged_sqlite, build):
                raise WGSExtractError(
                    f"Prebuilt rsID index for {build} failed SQLite schema validation."
                )
            actual_release = rsid_sqlite_release(staged_sqlite)
            if actual_release != expected_release:
                raise WGSExtractError(
                    f"Prebuilt rsID index for {build} has release {actual_release!r}, "
                    f"expected {expected_release!r}."
                )
            if cancel_event and cancel_event.is_set():
                raise WGSExtractError("dbSNP installation cancelled.")
            os.replace(staged_sqlite, sqlite_path)
            logging.info(
                "Installed prebuilt offline rsID search index for %s: %s",
                build,
                sqlite_path,
            )
            return True
    except OnlineOnlyError:
        raise
    except DownloadCancelled as exc:
        raise WGSExtractError("dbSNP installation cancelled.") from exc
    except (
        NetworkRestricted,
        OSError,
        EOFError,
        zlib.error,
        sqlite3.Error,
        ImportError,
        WGSExtractError,
    ) as exc:
        if cancel_event and cancel_event.is_set():
            raise WGSExtractError("dbSNP installation cancelled.") from exc
        logging.warning(
            "Prebuilt rsID index for %s unavailable or invalid (%s); building locally.",
            build,
            exc,
        )
        return False


def dbsnp_status(reflib: str | Path) -> dict[str, dict[str, object]]:
    """Each build's dbSNP common VCF and rsID index, with the installed release."""
    result: dict[str, dict[str, object]] = {}
    for build in ("hg19", "hg38", "t2t"):
        vcf = find_dbsnp_vcf(reflib, build)
        indexed = bool(
            vcf and any(Path(f"{vcf}{ext}").is_file() for ext in (".tbi", ".csi"))
        )
        sqlite_file = find_dbsnp_sqlite(reflib, build)
        sqlite_ok = bool(
            sqlite_file
            and read_scope.may_follow(sqlite_file)
            and validate_rsid_sqlite(sqlite_file, build, guard_reads=True)
        )
        installed = indexed and sqlite_ok
        release = (
            rsid_sqlite_release(sqlite_file, guard_reads=True)
            if installed and sqlite_file
            else None
        )
        result[build] = {
            "vcf": str(vcf) if vcf else "",
            "indexed": indexed,
            "rsidIndex": str(sqlite_file) if sqlite_file else "",
            "rsidIndexValid": sqlite_ok,
            "installed": installed,
            "installedRelease": release or "",
            "availableRelease": DBSNP_RELEASE,
            "updateAvailable": update_available(release, vcf, build),
        }
    return result


def is_older_release(release: str | None) -> bool:
    """Whether a known installed release predates the one WGS Extract installs."""
    return release is not None and int(release) < int(DBSNP_RELEASE)


def is_superseded_file(vcf_path: Path, build: str) -> bool:
    """Whether a VCF of the current release isn't the file now pinned for it.

    A corrected file keeps its dbSNP release number. Its size tells the two apart
    without hashing hundreds of megabytes each time.
    """
    expected = DBSNP_SIZES.get(DBSNP_SOURCES[build][0])
    try:
        return expected is not None and vcf_path.stat().st_size != expected
    except OSError:
        return False


def update_available(release: str | None, vcf_path: Path | None, build: str) -> bool:
    """Whether an installed build is an older release or a superseded file."""
    return is_older_release(release) or (
        release == DBSNP_RELEASE
        and vcf_path is not None
        and is_superseded_file(vcf_path, build)
    )


def rsid_sqlite_release(sqlite_path: Path, *, guard_reads: bool = False) -> str | None:
    """The dbSNP release an rsID index was built from, or None if it names none."""
    try:
        uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
        guard = reference_read(sqlite_path) if guard_reads else contextlib.nullcontext()
        with guard, contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'source'").fetchone()
    except (OSError, sqlite3.Error):
        return None
    match = _SOURCE_RE.match(str(row[0])) if row else None
    return match.group(1) if match else None


def vcf_release(vcf_path: Path) -> str | None:
    """The dbSNP release named in a VCF header, or None if it names none."""
    try:
        with reference_read(vcf_path), gzip.open(vcf_path, "rb") as handle:
            match = _VCF_RELEASE_RE.search(handle.read(1 << 16))
    except (OSError, EOFError, zlib.error):
        return None
    return match.group(1).decode("ascii") if match else None


def validate_rsid_sqlite(
    sqlite_path: Path, build: str | None = None, *, guard_reads: bool = False
) -> bool:
    """Return True if ``sqlite_path`` is a complete, readable rsID lookup DB."""
    if not sqlite_path.is_file():
        return False
    try:
        uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
        guard = reference_read(sqlite_path) if guard_reads else contextlib.nullcontext()
        with guard, contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            if meta.get("schema_version") != DBSNP_SCHEMA_VERSION:
                return False
            if build is not None and meta.get("build") != build:
                return False
            count = int(meta.get("count", "0"))
            if count < 1:
                return False
            row = conn.execute(
                "SELECT c.name, r.pos FROM rsids r JOIN chroms c ON c.cid = r.cid LIMIT 1"
            ).fetchone()
            return row is not None
    except (OSError, ValueError, sqlite3.Error):
        return False


def lookup_rsid(sqlite_path: Path, rsid: str) -> tuple[str, int] | None:
    """Look up ``rs<digits>`` in ``sqlite_path``, returning ``(chrom, 1-based pos)``."""
    match = _RSID_STR_RE.fullmatch(rsid.strip())
    if not match:
        return None
    numeric_id = int(match.group(1))
    uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute(
            "SELECT c.name, r.pos FROM rsids r JOIN chroms c ON c.cid = r.cid WHERE r.rsid = ?",
            (numeric_id,),
        ).fetchone()
    if row is None:
        return None
    return str(row[0]), int(row[1])


@contextlib.contextmanager
def _stream_vcf_lines(vcf_path: Path) -> Iterator[Iterator[bytes]]:
    """Yield an iterator of raw lines from a BGZF/gzip VCF."""
    bgzip = get_tool_path("bgzip")
    if bgzip:
        threads = max(1, min(4, int(get_resource_threads(None))))
        proc = popen(
            ["bgzip", "-dc", "-@", str(threads), str(vcf_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None and proc.stderr is not None
        try:
            yield iter(proc.stdout)
            error = proc.stderr.read().decode("utf-8", errors="replace").strip()
            rc = proc.wait()
            if rc != 0:
                raise WGSExtractError(
                    f"bgzip failed while reading {vcf_path.name}: {error}"
                )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()
    else:
        with gzip.open(vcf_path, "rb") as handle:
            yield iter(handle)


def _merged_rsids(line: bytes) -> list[bytes]:
    """rsIDs that dbSNP has merged into this record, from its OLDRS field."""
    at = line.find(b"OLDRS=")
    if at < 1 or line[at - 1 : at] not in (b";", b"\t"):
        return []
    return line[at + 6 :].split(b";", 1)[0].strip().split(b",")


class _RsidSpill:
    """rsID rows held on disk by rsID range, then read back in rsID order.

    Inserting in key order keeps the SQLite build sequential; dbSNP files are in
    position order, which would touch a random page for every row.
    """

    def __init__(self, folder: Path) -> None:
        import numpy as np

        self._np = np
        self._folder = folder
        self._row = np.dtype(
            [("rsid", "<i8"), ("merged", "?"), ("cid", "<i4"), ("pos", "<i8")]
        )
        self._handles: dict[int, BinaryIO] = {}

    def add(self, rows: list[tuple[int, bool, int, int]]) -> None:
        if not rows:
            return
        block = self._np.array(rows, dtype=self._row)
        ranges = block["rsid"] >> _RANGE_BITS
        for number in self._np.unique(ranges).tolist():
            handle = self._handles.get(number)
            if handle is None:
                handle = (self._folder / f"{number}.rows").open("w+b")
                self._handles[number] = handle
            handle.write(block[ranges == number].tobytes())

    def ordered(self) -> Iterator[np.ndarray]:
        """Unique rows by rsID; a current rsID wins over a merged one, then file order."""
        np = self._np
        for number in sorted(self._handles):
            handle = self._handles[number]
            handle.seek(0)
            block = np.frombuffer(handle.read(), dtype=self._row)
            key = block["rsid"] * 2 + block["merged"]
            block = block[np.argsort(key, kind="stable")]
            first = np.ones(len(block), dtype=bool)
            first[1:] = block["rsid"][1:] != block["rsid"][:-1]
            yield block[first]

    def close(self) -> None:
        for handle in self._handles.values():
            handle.close()


def build_rsid_sqlite(
    vcf_path: Path,
    sqlite_path: Path,
    build: str,
    *,
    cancel_event: CancelEvent | None = None,
) -> int:
    """Build an offline rsID -> (chrom, pos) SQLite lookup index atomically."""
    build = _require_build(build)
    release = vcf_release(vcf_path)
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = sqlite_path.parent / f".{sqlite_path.name}.{uuid.uuid4().hex}.tmp"

    def checkpoint() -> None:
        if cancel_event and cancel_event.is_set():
            raise WGSExtractError("dbSNP index build cancelled.")

    logging.info("Building offline rsID search index for %s...", build)
    try:
        with (
            tempfile.TemporaryDirectory(
                dir=sqlite_path.parent, prefix=".dbsnp-index-"
            ) as work,
            contextlib.closing(_RsidSpill(Path(work))) as spill,
            contextlib.closing(sqlite3.connect(tmp_path)) as conn,
        ):
            chrom_ids = _spill_vcf_rsids(vcf_path, spill, build, checkpoint)
            conn.execute("PRAGMA page_size = 4096")
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute(
                "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID"
            )
            conn.execute(
                "CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)"
            )
            conn.execute(
                "CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER NOT NULL, pos INTEGER NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO chroms (name, cid) VALUES (?, ?)", chrom_ids.items()
            )
            actual_count = 0
            for block in spill.ordered():
                for start in range(0, len(block), _BATCH_SIZE):
                    checkpoint()
                    rows = block[start : start + _BATCH_SIZE]
                    conn.executemany(
                        "INSERT INTO rsids (rsid, cid, pos) VALUES (?, ?, ?)",
                        zip(
                            rows["rsid"].tolist(),
                            rows["cid"].tolist(),
                            rows["pos"].tolist(),
                            strict=True,
                        ),
                    )
                actual_count += len(block)
            checkpoint()
            if actual_count < 1:
                raise WGSExtractError(
                    f"No valid rsID records found in {vcf_path.name}."
                )
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", DBSNP_SCHEMA_VERSION),
                    ("build", build),
                    ("source", f"dbSNP_b{release}_common" if release else "dbSNP"),
                    ("count", str(actual_count)),
                ],
            )
            conn.commit()
        os.replace(tmp_path, sqlite_path)
        logging.info(
            "Built offline rsID search index for %s (%s rsIDs): %s",
            build,
            f"{actual_count:,}",
            sqlite_path,
        )
        return actual_count
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _spill_vcf_rsids(
    vcf_path: Path, spill: _RsidSpill, build: str, checkpoint: Callable[[], None]
) -> dict[str, int]:
    """Spill a VCF's current and merged rsIDs; return its chromosome IDs."""
    chrom_ids: dict[str, int] = {}
    batch: list[tuple[int, bool, int, int]] = []
    read = 0
    with _stream_vcf_lines(vcf_path) as lines:
        for raw_line in lines:
            if not raw_line or raw_line[0] == 35:  # '#'
                continue
            parts = raw_line.split(b"\t", 3)
            if len(parts) < 3:
                continue
            try:
                pos = int(parts[1])
            except ValueError:
                continue
            chrom = parts[0].decode("ascii", errors="ignore")
            if pos < 1 or not chrom:
                continue
            for merged, tokens in (
                (False, parts[2].split(b";")),
                (True, _merged_rsids(raw_line)),
            ):
                for token in tokens:
                    match = _RSID_BYTES_RE.match(token)
                    if match:
                        cid = chrom_ids.setdefault(chrom, len(chrom_ids) + 1)
                        batch.append((int(match.group(1)), merged, cid, pos))
            if len(batch) >= _BATCH_SIZE:
                checkpoint()
                spill.add(batch)
                before, read = read, read + len(batch)
                batch.clear()
                if read // 5_000_000 > before // 5_000_000:
                    logging.info("Read %s rsIDs for %s...", f"{read:,}", build)
    checkpoint()
    spill.add(batch)
    return chrom_ids


def _verify_sha256(path: Path, expected_sha256: str, filename: str) -> None:
    logging.info("Verifying SHA-256 of %s...", filename)
    digest = hashlib.sha256()
    with reference_read(path), path.open("rb") as handle:
        while chunk := handle.read(8 << 20):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected_sha256.lower():
        raise WGSExtractError(
            f"SHA-256 mismatch for {filename}: expected {expected_sha256}, got {actual}."
        )


def _verify_new_vcf(
    path: Path, expected_sha256: str, vcf_path: Path, rsid_indexes: Sequence[Path]
) -> None:
    """Check a staged VCF, then drop the indexes of the file it replaces.

    Runs just before the VCF is replaced, so an interrupted update leaves the old
    VCF without its indexes, never the new VCF with the old file's indexes. They
    go even at the same release, because a corrected file keeps its number.
    """
    _verify_sha256(path, expected_sha256, vcf_path.name)
    # First, because Windows refuses to delete an rsID index that is in use.
    for index in rsid_indexes:
        index.unlink(missing_ok=True)
    tbi_path = Path(f"{vcf_path}.tbi")
    for stale in (
        tbi_path,
        manifest_path(tbi_path),
        manifest_path(vcf_path),
        Path(f"{vcf_path}.csi"),
    ):
        stale.unlink(missing_ok=True)


def _check_vcf_complete(vcf_path: Path) -> None:
    """Verify BGZF EOF and, when tabix is installed, index readability."""
    size = vcf_path.stat().st_size
    if size < len(_BGZF_EOF):
        raise WGSExtractError(f"{vcf_path.name} is truncated (too small for BGZF).")
    with reference_read(vcf_path), vcf_path.open("rb") as handle:
        handle.seek(-len(_BGZF_EOF), 2)
        if handle.read() != _BGZF_EOF:
            raise WGSExtractError(
                f"{vcf_path.name} is truncated (no BGZF end-of-file block)."
            )
    if get_tool_path("tabix"):
        _check_indexed(str(vcf_path))


def _vcf_ready(vcf_path: Path, build: str) -> bool:
    tbi_path = Path(f"{vcf_path}.tbi")
    if not (vcf_path.is_file() and tbi_path.is_file()):
        return False
    if vcf_release(vcf_path) != DBSNP_RELEASE or is_superseded_file(vcf_path, build):
        return False
    from wgsextract_cli.core.ref_library.download_manifest import ManifestMismatch

    try:
        verify_indexed_download(vcf_path)
    except ManifestMismatch:
        return False
    try:
        _check_vcf_complete(vcf_path)
        return True
    except OnlineOnlyError:
        raise
    except (OSError, subprocess.SubprocessError, WGSExtractError):
        return False


def _require_in_library(reflib: str | Path, paths: Sequence[Path]) -> None:
    """Refuse to change files that a linked folder places in another library."""
    root = Path(reflib).resolve()
    for path in paths:
        if not path.parent.resolve().is_relative_to(root):
            raise WGSExtractError(
                f"{path} is in a linked folder outside the reference library. "
                "Update that library instead, or remove the link."
            )


def install_dbsnp(
    reflib: str | Path,
    builds: Sequence[str] = DBSNP_BUILDS,
    *,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
) -> list[Path]:
    """Download dbSNP common SNPs VCF + .tbi and build the offline rsID SQLite index."""
    if cancel_event is None:
        cancel_event = current().cancel
    builds = [_require_build(build) for build in builds]
    logging.info(DBSNP_TERMS)
    target_dir = downloads_dir(reflib)
    target_dir.mkdir(parents=True, exist_ok=True)
    if not target_dir.resolve().is_relative_to(Path(reflib).resolve()):
        raise WGSExtractError("dbSNP resource folder escapes the reference library.")

    installed: list[Path] = []
    for build in builds:
        if cancel_event and cancel_event.is_set():
            raise WGSExtractError("dbSNP installation cancelled.")
        vcf_path = dbsnp_vcf_path(reflib, build)
        tbi_path = Path(f"{vcf_path}.tbi")
        sqlite_path = dbsnp_sqlite_path(reflib, build)
        url, expected_sha256 = DBSNP_SOURCES[build]

        with build_lock(f"{vcf_path}.lock"):
            vcf_downloaded_this_run = False
            if not _vcf_ready(vcf_path, build):
                rsid_indexes = dbsnp_sqlite_copies(reflib, build)
                _require_in_library(reflib, [vcf_path, sqlite_path, *rsid_indexes])
                logging.info("Downloading dbSNP common rsIDs (%s)...", build)
                if not download_file(
                    url,
                    str(vcf_path),
                    progress_callback,
                    cancel_event,
                    verify_checksum=partial(
                        _verify_new_vcf,
                        expected_sha256=expected_sha256,
                        vcf_path=vcf_path,
                        rsid_indexes=rsid_indexes,
                    ),
                ):
                    raise WGSExtractError(
                        f"Failed to download dbSNP common rsIDs ({build}); rerun to resume."
                    )
                vcf_downloaded_this_run = True
                if cancel_event and cancel_event.is_set():
                    raise WGSExtractError("dbSNP installation cancelled.")
                logging.info("Downloading dbSNP common rsIDs index (%s)...", build)
                tbi_ok = download_file(
                    f"{url}.tbi",
                    str(tbi_path),
                    progress_callback,
                    cancel_event,
                    expected_sha256=DBSNP_INDEX_SHA256.get(f"{url}.tbi"),
                )
                if not tbi_ok and get_tool_path("tabix"):
                    if cancel_event and cancel_event.is_set():
                        raise WGSExtractError("dbSNP installation cancelled.")
                    logging.info("Building tabix index for %s...", vcf_path.name)
                    run_command(
                        ["tabix", "-f", "-p", "vcf", str(vcf_path)],
                        capture_output=True,
                    )
                    manifest_path(tbi_path).unlink(missing_ok=True)
                elif not tbi_ok:
                    raise WGSExtractError(
                        f"Failed to download tabix index for {vcf_path.name}."
                    )
                try:
                    _check_vcf_complete(vcf_path)
                except OnlineOnlyError:
                    raise
                except (OSError, subprocess.SubprocessError, WGSExtractError) as exc:
                    for path in (vcf_path, tbi_path):
                        path.unlink(missing_ok=True)
                        manifest_path(path).unlink(missing_ok=True)
                    raise WGSExtractError(
                        f"dbSNP common rsIDs ({build}) failed verification: {exc}"
                    ) from exc

            if (
                not validate_rsid_sqlite(sqlite_path, build)
                or rsid_sqlite_release(sqlite_path) != DBSNP_RELEASE
            ):
                _require_in_library(reflib, [sqlite_path])
                installed_prebuilt = False
                pin = dbsnp_sqlite_pin(build, reflib=reflib)
                if pin is not None and _vcf_matches_prebuilt_pin(
                    vcf_path, pin, vcf_verified_this_run=vcf_downloaded_this_run
                ):
                    installed_prebuilt = install_prebuilt_rsid_sqlite(
                        sqlite_path,
                        build,
                        pin,
                        expected_release=DBSNP_RELEASE,
                        cancel_event=cancel_event,
                        progress_callback=progress_callback,
                    )
                if not installed_prebuilt:
                    build_rsid_sqlite(
                        vcf_path, sqlite_path, build, cancel_event=cancel_event
                    )

        installed.extend([vcf_path, tbi_path, sqlite_path])
    return installed
