"""Read-only pin catalog for prebuilt FASTA sidecars and dbSNP SQLite indexes.

Loads local SHA-256 pins from ``assets/prebuilt_indexes.json`` and optionally
merges compatible entries from a locally cached ``data-catalog.json`` (#3020).
Inspecting this catalog is strictly offline and never contacts the network.
"""

from __future__ import annotations

import json
import logging
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from wgsextract_cli import __version__
from wgsextract_cli.core import online_only
from wgsextract_cli.core.dataless_io import OnlineOnlyError

MANIFEST = Path(__file__).parents[1] / "assets" / "prebuilt_indexes.json"
DATA_CATALOG_FILENAME = ".data-catalog.json"
_MAX_CATALOG_BYTES = 4 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")


@dataclass(frozen=True, slots=True)
class SidecarBundlePin:
    """Pinned prebuilt FASTA sidecar archive (``.fai``, ``.gzi``, ``.dict``)."""

    url: str
    sha256: str
    fasta_sha256: str
    final: str = ""
    fasta_url: str = ""
    size: int | None = None


@dataclass(frozen=True, slots=True)
class DbsnpSqlitePin:
    """Pinned prebuilt compressed dbSNP rsID SQLite lookup index."""

    build: str
    release: str
    vcf_sha256: str
    url: str
    sha256: str
    format: str = "zst"
    size: int | None = None
    uncompressed_sha256: str | None = None
    uncompressed_size: int | None = None


def _valid_sha256(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if _SHA256_RE.fullmatch(normalized) else None


def _safe_urlsplit(url: str) -> Any:
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _valid_https_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    parsed = _safe_urlsplit(url)
    if (
        parsed is None
        or parsed.scheme != "https"
        or not parsed.netloc
        or any(c.isspace() for c in url)
    ):
        return None
    return url


def _valid_download_url(value: object) -> str | None:
    """Accept https:// URLs in production and http://127.0.0.1/localhost in tests."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    parsed = _safe_urlsplit(url)
    if parsed is None or not parsed.netloc or any(c.isspace() for c in url):
        return None
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return url
    return None


def _valid_positive_int(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    return None


def _infer_compression_format(url: str, declared: object) -> str | None:
    if isinstance(declared, str) and declared.strip():
        fmt = declared.strip().lower().lstrip(".")
        return fmt if fmt in {"zst", "gz"} else None
    parsed = _safe_urlsplit(url)
    if parsed is None:
        return None
    lowered = parsed.path.lower()
    if lowered.endswith(".zst") or lowered.endswith(".zstd"):
        return "zst"
    if lowered.endswith(".gz"):
        return "gz"
    return None


def _parse_app_version(raw: object) -> tuple[int, ...] | None:
    if not isinstance(raw, str):
        return None
    match = _VERSION_RE.fullmatch(raw.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _app_version_compatible(
    entry: Mapping[str, Any], *, app_version: str = __version__
) -> bool:
    current = _parse_app_version(app_version)
    if current is None:
        return True
    min_ver = entry.get("min_app_version")
    if min_ver is not None:
        parsed_min = _parse_app_version(min_ver)
        if parsed_min is None or current < parsed_min:
            return False
    max_ver = entry.get("max_app_version")
    if max_ver is not None:
        parsed_max = _parse_app_version(max_ver)
        if parsed_max is None or current > parsed_max:
            return False
    return True


def _parse_sidecar_pin(
    raw: Mapping[str, Any],
    *,
    fasta_sha256: str,
    final: str = "",
    fasta_url: str = "",
    allow_loopback: bool = True,
) -> SidecarBundlePin | None:
    url = (
        _valid_download_url(raw.get("url"))
        if allow_loopback
        else _valid_https_url(raw.get("url"))
    )
    sha256 = _valid_sha256(raw.get("sha256"))
    if url is None or sha256 is None:
        return None
    raw_fasta_sha = raw.get("fasta_sha256")
    if raw_fasta_sha is not None:
        parsed_fasta_sha = _valid_sha256(raw_fasta_sha)
        if parsed_fasta_sha is None or parsed_fasta_sha != fasta_sha256:
            return None
    return SidecarBundlePin(
        url=url,
        sha256=sha256,
        fasta_sha256=fasta_sha256,
        final=str(raw.get("final") or final),
        fasta_url=str(raw.get("fasta_url") or fasta_url),
        size=_valid_positive_int(raw.get("size")),
    )


def _parse_dbsnp_pin(
    build: str,
    raw: Mapping[str, Any],
    *,
    expected_vcf_sha256: str | None = None,
    expected_release: str | None = None,
    allow_loopback: bool = True,
) -> DbsnpSqlitePin | None:
    url = (
        _valid_download_url(raw.get("url"))
        if allow_loopback
        else _valid_https_url(raw.get("url"))
    )
    sha256 = _valid_sha256(raw.get("sha256"))
    vcf_sha256 = _valid_sha256(raw.get("vcf_sha256"))
    release = str(raw.get("release") or raw.get("version") or "").strip()
    fmt = _infer_compression_format(url, raw.get("format")) if url else None
    if not (url and sha256 and vcf_sha256 and release and fmt):
        return None
    if expected_vcf_sha256 is not None and vcf_sha256 != expected_vcf_sha256.lower():
        return None
    if expected_release is not None and release != expected_release:
        return None
    raw_uncompressed = raw.get("uncompressed_sha256")
    uncompressed_sha256: str | None = None
    if raw_uncompressed is not None:
        uncompressed_sha256 = _valid_sha256(raw_uncompressed)
        if uncompressed_sha256 is None:
            return None
    return DbsnpSqlitePin(
        build=build,
        release=release,
        vcf_sha256=vcf_sha256,
        url=url,
        sha256=sha256,
        format=fmt,
        size=_valid_positive_int(raw.get("size")),
        uncompressed_sha256=uncompressed_sha256,
        uncompressed_size=_valid_positive_int(raw.get("uncompressed_size")),
    )


@cache
def _load_manifest(manifest: Path) -> dict[str, Any]:
    """Load bundled prebuilt-index pins from ``manifest``; never contacts the network."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logging.warning("Could not read prebuilt index catalog %s: %s", manifest, exc)
        return {"schema_version": 1, "genome_sidecars": {}, "dbsnp_sqlite": {}}
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        logging.warning("Ignoring unsupported prebuilt index catalog %s", manifest)
        return {"schema_version": 1, "genome_sidecars": {}, "dbsnp_sqlite": {}}
    return data


def _read_cached_data_catalog(reflib_dir: str | Path | None) -> dict[str, Any] | None:
    """Read a locally cached ``data-catalog.json`` (#3020) if valid and regular."""
    if not reflib_dir:
        return None
    candidate = Path(reflib_dir) / DATA_CATALOG_FILENAME
    try:
        with online_only.local_reads_only():
            if not online_only.may_read(candidate):
                return None
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CATALOG_BYTES:
                return None
            with online_only.reference_read(candidate):
                data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError, OnlineOnlyError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    return data


def clear_cache() -> None:
    """Clear the cached local prebuilt-index manifest."""
    _load_manifest.cache_clear()


def pinned_sidecar_sizes() -> dict[str, int]:
    """Known exact byte sizes for pinned prebuilt sidecar archives."""
    data = _load_manifest(MANIFEST)
    sizes: dict[str, int] = {}
    raw_sidecars = data.get("genome_sidecars")
    if isinstance(raw_sidecars, Mapping):
        for entry in raw_sidecars.values():
            if not isinstance(entry, Mapping):
                continue
            url = _valid_download_url(entry.get("url"))
            size = _valid_positive_int(entry.get("size"))
            if url and size is not None:
                sizes[url] = size
    return sizes


def pinned_dbsnp_sqlite_sizes() -> dict[str, int]:
    """Known exact byte sizes for pinned prebuilt dbSNP SQLite archives."""
    data = _load_manifest(MANIFEST)
    sizes: dict[str, int] = {}
    raw_dbsnp = data.get("dbsnp_sqlite")
    if isinstance(raw_dbsnp, Mapping):
        for entry in raw_dbsnp.values():
            if not isinstance(entry, Mapping):
                continue
            url = _valid_download_url(entry.get("url"))
            size = _valid_positive_int(entry.get("size"))
            if url and size is not None:
                sizes[url] = size
    return sizes


def lookup_genome_sidecars(
    *,
    source: str | None,
    fasta_sha256: str | None,
    final: str = "",
    fasta_url: str = "",
    genome_data: Mapping[str, Any] | None = None,
    reflib_dir: str | Path | None = None,
) -> SidecarBundlePin | None:
    """Return the pinned sidecar bundle for a GitHub-hosted BGZF genome, or None.

    Only ``source == "GitHub"`` entries with a valid 64-hex ``fasta_sha256`` are
    eligible; ``-Alt`` mirrors, custom URLs, and unpinned genomes return None so
    ``ref get`` generates sidecars locally.
    """
    if source != "GitHub":
        return None
    normalized_sha = _valid_sha256(fasta_sha256)
    if normalized_sha is None:
        return None

    # 1. Explicit sidecars field on genome_data (e.g. merged from data-catalog.json).
    if genome_data is not None:
        inline = genome_data.get("sidecars")
        if isinstance(inline, Mapping):
            pin = _parse_sidecar_pin(
                inline,
                fasta_sha256=normalized_sha,
                final=final,
                fasta_url=fasta_url,
            )
            if pin is not None:
                return pin

    # 2. Cached remote data-catalog.json (#3020) when present and compatible.
    remote = _read_cached_data_catalog(reflib_dir)
    if remote is not None:
        genomes = remote.get("genomes")
        if isinstance(genomes, list):
            for row in genomes:
                if (
                    isinstance(row, Mapping)
                    and row.get("source") == "GitHub"
                    and _valid_sha256(row.get("sha256")) == normalized_sha
                    and _app_version_compatible(row)
                    and isinstance(row.get("sidecars"), Mapping)
                ):
                    pin = _parse_sidecar_pin(
                        row["sidecars"],
                        fasta_sha256=normalized_sha,
                        final=final or str(row.get("final") or ""),
                        fasta_url=fasta_url or str(row.get("url") or ""),
                        allow_loopback=False,
                    )
                    if pin is not None:
                        return pin
        packs = remote.get("data_packs")
        if isinstance(packs, Mapping) and final:
            pack = packs.get(f"genome-sidecars-{final}")
            if isinstance(pack, Mapping) and _app_version_compatible(pack):
                pin = _parse_sidecar_pin(
                    pack,
                    fasta_sha256=normalized_sha,
                    final=final,
                    fasta_url=fasta_url,
                    allow_loopback=False,
                )
                if pin is not None:
                    return pin

    # 3. Bundled local pin catalog (assets/prebuilt_indexes.json).
    manifest_data = _load_manifest(MANIFEST)
    raw_sidecars = manifest_data.get("genome_sidecars")
    if isinstance(raw_sidecars, Mapping):
        entry = raw_sidecars.get(normalized_sha)
        if isinstance(entry, Mapping):
            return _parse_sidecar_pin(
                entry,
                fasta_sha256=normalized_sha,
                final=final,
                fasta_url=fasta_url,
            )
    return None


def lookup_dbsnp_sqlite(
    build: str,
    *,
    vcf_sha256: str | None = None,
    release: str | None = None,
    reflib_dir: str | Path | None = None,
) -> DbsnpSqlitePin | None:
    """Return a pinned prebuilt dbSNP SQLite index matching ``build`` and VCF pin."""
    normalized_vcf = _valid_sha256(vcf_sha256) if vcf_sha256 is not None else None
    if vcf_sha256 is not None and normalized_vcf is None:
        return None

    # 1. Cached remote data-catalog.json (#3020) pack `dbsnp-sqlite-<build>`.
    remote = _read_cached_data_catalog(reflib_dir)
    if remote is not None:
        packs = remote.get("data_packs")
        if isinstance(packs, Mapping):
            pack = packs.get(f"dbsnp-sqlite-{build}")
            if isinstance(pack, Mapping) and _app_version_compatible(pack):
                pin = _parse_dbsnp_pin(
                    build,
                    pack,
                    expected_vcf_sha256=normalized_vcf,
                    expected_release=release,
                    allow_loopback=False,
                )
                if pin is not None:
                    return pin

    # 2. Bundled local pin catalog (assets/prebuilt_indexes.json).
    manifest_data = _load_manifest(MANIFEST)
    raw_dbsnp = manifest_data.get("dbsnp_sqlite")
    if isinstance(raw_dbsnp, Mapping):
        entry = raw_dbsnp.get(build)
        if isinstance(entry, Mapping):
            return _parse_dbsnp_pin(
                build,
                entry,
                expected_vcf_sha256=normalized_vcf,
                expected_release=release,
            )
    return None
