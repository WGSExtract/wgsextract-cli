"""Remote ``data-catalog.json`` schema validation, caching, and opt-in refresh (#3020).

Offline-by-default: inspecting the catalog only reads a previously validated
local cache file and never contacts the network. Fetching requires explicit
opt-in (``allow_update_checks=True``) and an allowed ``network_mode``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeGuard
from urllib.parse import urlsplit
from urllib.request import Request

from wgsextract_cli import __version__
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.network_policy import NetworkRestricted, require_network
from wgsextract_cli.core.online_only import local_reads_only, reference_read
from wgsextract_cli.core.paths import is_reparse_link
from wgsextract_cli.core.runtime import app_data_root

DATA_CATALOG_SCHEMA_VERSION = 1
DATA_CATALOG_URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    "data-catalog/data-catalog.json"
)
DATA_CATALOG_FALLBACK_URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/latest/download/"
    "data-catalog.json"
)
CACHE_FILENAME = ".data-catalog.json"
STATE_CACHE_FILENAME = "data-catalog.json"
MAX_CATALOG_BYTES = 4 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 8.0

_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BOOTSTRAP_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_APP_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")
_APP_VERSION_PREFIX_RE = re.compile(r"^v?(\d+(?:\.\d+)*)")
_PATCH_VERSION_RE = re.compile(r"^v?(\d+)\.p(\d+)$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_SAFE_FILENAME_RE = re.compile(r'^[^/\\:<>"|?*\x00-\x1f.\s][^/\\:<>"|?*\x00-\x1f]*$')
_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_TOP_LEVEL_KEYS = frozenset(
    {
        "$schema",
        "schema_version",
        "catalog_version",
        "generated_at",
        "data_packs",
        "genomes",
    }
)
_PACK_KEYS = frozenset(
    {
        "version",
        "min_app_version",
        "max_app_version",
        "url",
        "sha256",
        "size",
        "build",
        "notes",
        "redistributable",
        "licence",
        "licence_url",
        "attribution",
        "reason",
        "parts",
        "fasta_sha256",
        "vcf_sha256",
        "format",
        "uncompressed_sha256",
        "uncompressed_size",
    }
)
_PREBUILT_PACK_FORMATS = frozenset({"zst", "gz"})
_PART_KEYS = frozenset({"url", "size", "sha256"})
_GENOME_KEYS = frozenset(
    {
        "code",
        "tag",
        "source",
        "final",
        "url",
        "label",
        "description",
        "sn_count",
        "md5",
        "sha256",
        "size",
        "y_par_masked",
        "min_app_version",
        "max_app_version",
        "revision",
        "terms",
    }
)
_TERMS_KEYS = frozenset(
    {
        "source_url",
        "license",
        "license_url",
        "attribution",
        "restrictions",
        "reason",
    }
)

RefreshStatus = Literal[
    "disabled", "offline", "updated", "unchanged", "invalid", "error"
]


@dataclass(frozen=True)
class CatalogRefreshResult:
    """Outcome of an opt-in ``data-catalog.json`` refresh attempt."""

    status: RefreshStatus
    catalog: dict[str, Any] | None
    path: Path | None = None
    error: str | None = None


_CACHE_LOCK = threading.Lock()
_PARSED_CACHE: dict[tuple[str, int, int, int, int], dict[str, Any]] = {}


def clear_catalog_caches() -> None:
    """Clear parsed remote catalog caches (and merged genome catalog if loaded)."""
    import sys

    with _CACHE_LOCK:
        _PARSED_CACHE.clear()
    catalog_mod = sys.modules.get("wgsextract_cli.core.ref_library.catalog")
    if catalog_mod is not None:
        loader = getattr(catalog_mod, "get_available_genomes", None)
        clear = getattr(loader, "cache_clear", None)
        if callable(clear):
            clear()


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_nonempty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string.")
    return value.strip()


def _require_url(value: object, label: str, *, schemes: tuple[str, ...]) -> str:
    text = _require_nonempty_str(value, label)
    if any(ch.isspace() for ch in text):
        raise ValueError(f"{label} must not contain whitespace.")
    parsed = urlsplit(text)
    if parsed.scheme not in schemes or not parsed.netloc:
        allowed = ", ".join(schemes)
        raise ValueError(f"{label} must use scheme {allowed}.")
    return text


def _require_sha256(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256.")
    return value


def parse_version(text: str) -> tuple[int, ...] | None:
    """Parse a strict numeric version (e.g. ``0.17.2`` or ``v1.0.3``)."""
    match = _APP_VERSION_RE.fullmatch(text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _parse_app_version_prefix(text: str) -> tuple[int, ...] | None:
    match = _APP_VERSION_PREFIX_RE.match(text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _pad_pair(
    left: tuple[int, ...], right: tuple[int, ...]
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    width = max(len(left), len(right))
    return (
        left + (0,) * (width - len(left)),
        right + (0,) * (width - len(right)),
    )


def compare_versions(left: str, right: str) -> int | None:
    """Compare two compatible version strings; return -1, 0, 1, or None."""
    a, b = left.strip(), right.strip()
    if not a or not b:
        return None
    left_date = _ISO_DATE_RE.fullmatch(a)
    right_date = _ISO_DATE_RE.fullmatch(b)
    if left_date and right_date:
        la = tuple(int(x) for x in left_date.groups())
        rb = tuple(int(x) for x in right_date.groups())
        return (la > rb) - (la < rb)
    left_patch = _PATCH_VERSION_RE.fullmatch(a)
    right_patch = _PATCH_VERSION_RE.fullmatch(b)
    if left_patch and right_patch:
        la_p = (int(left_patch.group(1)), int(left_patch.group(2)))
        rb_p = (int(right_patch.group(1)), int(right_patch.group(2)))
        return (la_p > rb_p) - (la_p < rb_p)
    left_num = parse_version(a)
    right_num = parse_version(b)
    if left_num is not None and right_num is not None:
        lp, rp = _pad_pair(left_num, right_num)
        return (lp > rp) - (lp < rp)
    return None


def is_newer_version(installed: str | None, available: str | None) -> bool:
    """Return True only when both versions are comparable and ``available`` is newer."""
    if not installed or not available:
        return False
    cmp = compare_versions(installed, available)
    return cmp is not None and cmp < 0


def is_app_compatible(
    entry: Mapping[str, Any], *, app_version: str = __version__
) -> bool:
    """Whether ``app_version`` satisfies an entry's min/max app version bounds."""
    current = _parse_app_version_prefix(app_version)
    if current is None:
        return False
    min_raw = entry.get("min_app_version")
    min_ver = parse_version(min_raw) if isinstance(min_raw, str) else None
    if min_ver is None:
        return False
    cur_padded, min_padded = _pad_pair(current, min_ver)
    if cur_padded < min_padded:
        return False
    max_raw = entry.get("max_app_version")
    if max_raw is None:
        return True
    max_ver = parse_version(max_raw) if isinstance(max_raw, str) else None
    if max_ver is None:
        return False
    cur_padded, max_padded = _pad_pair(current, max_ver)
    return cur_padded <= max_padded


def _validate_version_bounds(
    entry: Mapping[str, Any], label: str
) -> tuple[str, str | None]:
    min_ver = _require_nonempty_str(
        entry.get("min_app_version"), f"{label}.min_app_version"
    )
    parsed_min = parse_version(min_ver)
    if parsed_min is None:
        raise ValueError(
            f"{label}.min_app_version is not a valid version: {min_ver!r}."
        )
    max_raw = entry.get("max_app_version")
    max_ver: str | None = None
    if max_raw is not None:
        max_ver = _require_nonempty_str(max_raw, f"{label}.max_app_version")
        parsed_max = parse_version(max_ver)
        if parsed_max is None:
            raise ValueError(
                f"{label}.max_app_version is not a valid version: {max_ver!r}."
            )
        lo, hi = _pad_pair(parsed_min, parsed_max)
        if hi < lo:
            raise ValueError(
                f"{label}.max_app_version ({max_ver}) precedes min_app_version ({min_ver})."
            )
    return min_ver, max_ver


def _reject_unknown_keys(
    mapping: Mapping[str, Any], allowed: frozenset[str], label: str
) -> None:
    extra = set(mapping) - allowed
    if extra:
        names = ", ".join(sorted(str(k) for k in extra))
        raise ValueError(f"{label} contains unknown field(s): {names}.")


_MIRROR_FALLBACK_VERSIONS: dict[str, str] = {
    "spliceai-hg38": "1.4",
    "spliceai-hg38.tbi": "1.4",
    "revel-hg38": "1.3",
    "revel-hg19": "1.3",
    "gerp-hg19": "1.0",
    "pharmgkb-clinical": "1.0",
    "pharmgkb-variants": "1.0",
}


def mirror_pack_version(entry: Mapping[str, Any]) -> str | None:
    """Return a stable comparable version for a bundled ``resource_mirrors.json`` entry."""
    retrieved = entry.get("retrieved_at")
    if isinstance(retrieved, str) and len(retrieved) >= 10:
        candidate = retrieved[:10]
        if compare_versions(candidate, candidate) is not None:
            return candidate
    version = entry.get("version")
    if isinstance(version, str) and version.strip():
        cleaned = version.strip()
        if compare_versions(cleaned, cleaned) is not None:
            return cleaned
    pack_id = entry.get("id")
    if isinstance(pack_id, str) and pack_id in _MIRROR_FALLBACK_VERSIONS:
        return _MIRROR_FALLBACK_VERSIONS[pack_id]
    return None


def _validate_parts(
    raw_parts: object, label: str, total_size: int | None
) -> list[dict[str, Any]]:
    if not isinstance(raw_parts, list):
        raise ValueError(f"{label}.parts must be a list.")
    parts: list[dict[str, Any]] = []
    part_sum = 0
    for idx, item in enumerate(raw_parts):
        item_label = f"{label}.parts[{idx}]"
        if not isinstance(item, dict):
            raise ValueError(f"{item_label} must be an object.")
        _reject_unknown_keys(item, _PART_KEYS, item_label)
        url = _require_url(item.get("url"), f"{item_label}.url", schemes=("https",))
        size = item.get("size")
        if not _is_int(size) or size < 1:
            raise ValueError(f"{item_label}.size must be a positive integer.")
        sha256 = _require_sha256(item.get("sha256"), f"{item_label}.sha256")
        parts.append({"url": url, "size": size, "sha256": sha256})
        part_sum += size
    if parts and total_size is not None and part_sum != total_size:
        raise ValueError(
            f"{label}.parts total size ({part_sum}) does not equal size ({total_size})."
        )
    return parts


def _validate_data_pack(pack_id: object, raw: object) -> tuple[str, dict[str, Any]]:
    if not isinstance(pack_id, str) or not _PACK_ID_RE.fullmatch(pack_id):
        raise ValueError(f"Invalid data pack id: {pack_id!r}.")
    label = f"data_packs.{pack_id}"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object.")
    _reject_unknown_keys(raw, _PACK_KEYS, label)
    version = _require_nonempty_str(raw.get("version"), f"{label}.version")
    if pack_id == "bootstrap" and not _BOOTSTRAP_VERSION_RE.fullmatch(version):
        raise ValueError(
            f"{label}.version must use unprefixed major.minor.patch format, got {version!r}."
        )
    min_ver, max_ver = _validate_version_bounds(raw, label)
    url = _require_url(raw.get("url"), f"{label}.url", schemes=("https",))
    sha256 = _require_sha256(raw.get("sha256"), f"{label}.sha256")
    entry: dict[str, Any] = {
        "version": version,
        "min_app_version": min_ver,
        "max_app_version": max_ver,
        "url": url,
        "sha256": sha256,
    }
    size_raw = raw.get("size")
    size: int | None = None
    if size_raw is not None:
        if not _is_int(size_raw) or size_raw < 0:
            raise ValueError(f"{label}.size must be a non-negative integer.")
        size = size_raw
        entry["size"] = size
    for field in ("build", "licence", "attribution", "reason"):
        if field in raw:
            entry[field] = _require_nonempty_str(raw[field], f"{label}.{field}")
    if "notes" in raw:
        if not isinstance(raw["notes"], str):
            raise ValueError(f"{label}.notes must be a string.")
        entry["notes"] = raw["notes"]
    if "redistributable" in raw:
        if not isinstance(raw["redistributable"], bool):
            raise ValueError(f"{label}.redistributable must be a boolean.")
        entry["redistributable"] = raw["redistributable"]
    if "licence_url" in raw:
        entry["licence_url"] = _require_url(
            raw["licence_url"], f"{label}.licence_url", schemes=("https",)
        )
    if "parts" in raw:
        entry["parts"] = _validate_parts(raw["parts"], label, size)
    for sha_field in ("fasta_sha256", "vcf_sha256", "uncompressed_sha256"):
        if sha_field in raw:
            entry[sha_field] = _require_sha256(raw[sha_field], f"{label}.{sha_field}")
    if "format" in raw:
        fmt = _require_nonempty_str(raw["format"], f"{label}.format")
        if fmt not in _PREBUILT_PACK_FORMATS:
            allowed = ", ".join(sorted(_PREBUILT_PACK_FORMATS))
            raise ValueError(f"{label}.format must be one of {allowed}.")
        entry["format"] = fmt
    if "uncompressed_size" in raw:
        uncompressed_size = raw["uncompressed_size"]
        if not _is_int(uncompressed_size) or uncompressed_size < 1:
            raise ValueError(f"{label}.uncompressed_size must be a positive integer.")
        entry["uncompressed_size"] = uncompressed_size
    return pack_id, entry


def _validate_terms(raw: object, label: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object.")
    _reject_unknown_keys(raw, _TERMS_KEYS, label)
    terms: dict[str, str] = {
        "license": _require_nonempty_str(raw.get("license"), f"{label}.license")
    }
    for url_field in ("source_url", "license_url"):
        if url_field in raw:
            terms[url_field] = _require_url(
                raw[url_field], f"{label}.{url_field}", schemes=("https",)
            )
    for text_field in ("attribution", "restrictions", "reason"):
        if text_field in raw:
            if not isinstance(raw[text_field], str):
                raise ValueError(f"{label}.{text_field} must be a string.")
            terms[text_field] = raw[text_field]
    return terms


def _is_safe_plain_filename(name: str) -> bool:
    if not _SAFE_FILENAME_RE.fullmatch(name) or ".." in name:
        return False
    if name[-1] in {".", " "}:
        return False
    stem = name.split(".", 1)[0].upper()
    return stem not in _WINDOWS_RESERVED_STEMS


def _validate_genome(index: int, raw: object) -> dict[str, Any]:
    label = f"genomes[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object.")
    _reject_unknown_keys(raw, _GENOME_KEYS, label)
    code = _require_nonempty_str(raw.get("code"), f"{label}.code")
    source = _require_nonempty_str(raw.get("source"), f"{label}.source")
    final = _require_nonempty_str(raw.get("final"), f"{label}.final")
    if not _is_safe_plain_filename(final):
        raise ValueError(f"{label}.final must be a plain filename: {final!r}.")
    url = _require_url(raw.get("url"), f"{label}.url", schemes=("https", "ftp"))
    menu_label = _require_nonempty_str(raw.get("label"), f"{label}.label")
    sha256 = _require_sha256(raw.get("sha256"), f"{label}.sha256")
    min_ver, max_ver = _validate_version_bounds(raw, label)
    entry: dict[str, Any] = {
        "code": code,
        "source": source,
        "final": final,
        "url": url,
        "label": menu_label,
        "sha256": sha256,
        "min_app_version": min_ver,
        "max_app_version": max_ver,
    }
    if "md5" in raw:
        md5_raw = raw["md5"]
        if not isinstance(md5_raw, str) or (md5_raw and not _MD5_RE.fullmatch(md5_raw)):
            raise ValueError(
                f"{label}.md5 must be empty or a 32-character lowercase hex MD5."
            )
        entry["md5"] = md5_raw
    if "sn_count" in raw:
        sn_raw = raw["sn_count"]
        if sn_raw is not None and (not _is_int(sn_raw) or sn_raw < 1):
            raise ValueError(f"{label}.sn_count must be a positive integer or null.")
        entry["sn_count"] = sn_raw
    if "size" in raw:
        size_raw = raw["size"]
        if size_raw is not None and (not _is_int(size_raw) or size_raw < 1):
            raise ValueError(f"{label}.size must be a positive integer or null.")
        entry["size"] = size_raw
    if "y_par_masked" in raw:
        y_par_raw = raw["y_par_masked"]
        if y_par_raw is not None and not isinstance(y_par_raw, bool):
            raise ValueError(f"{label}.y_par_masked must be a boolean or null.")
        entry["y_par_masked"] = y_par_raw
    for str_field in ("tag", "description"):
        if str_field in raw:
            if not isinstance(raw[str_field], str):
                raise ValueError(f"{label}.{str_field} must be a string.")
            entry[str_field] = raw[str_field]
    if "revision" in raw:
        rev = raw["revision"]
        if not _is_int(rev) or rev < 1:
            raise ValueError(f"{label}.revision must be a positive integer.")
        entry["revision"] = rev
    if "terms" in raw:
        entry["terms"] = _validate_terms(raw["terms"], f"{label}.terms")
    return entry


def validate_catalog_document(data: object) -> dict[str, Any]:
    """Validate a decoded ``data-catalog.json`` v1 document."""
    if not isinstance(data, dict):
        raise ValueError("Catalog root must be a JSON object.")
    schema_version = data.get("schema_version")
    if not _is_int(schema_version) or schema_version != DATA_CATALOG_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported data catalog schema_version: {schema_version!r} "
            f"(expected {DATA_CATALOG_SCHEMA_VERSION})."
        )
    _reject_unknown_keys(data, _TOP_LEVEL_KEYS, "data catalog")
    raw_packs = data.get("data_packs")
    raw_genomes = data.get("genomes")
    if not isinstance(raw_packs, dict):
        raise ValueError("data_packs must be an object.")
    if not isinstance(raw_genomes, list):
        raise ValueError("genomes must be a list.")
    packs: dict[str, dict[str, Any]] = {}
    for pack_id, raw_pack in raw_packs.items():
        clean_id, clean_pack = _validate_data_pack(pack_id, raw_pack)
        packs[clean_id] = clean_pack
    genomes = [
        _validate_genome(index, raw_genome)
        for index, raw_genome in enumerate(raw_genomes)
    ]
    document: dict[str, Any] = {
        "schema_version": DATA_CATALOG_SCHEMA_VERSION,
        "data_packs": packs,
        "genomes": genomes,
    }
    for meta_key in ("$schema", "catalog_version", "generated_at"):
        if meta_key in data:
            document[meta_key] = _require_nonempty_str(data[meta_key], meta_key)
    return document


def parse_catalog_bytes(raw: bytes) -> dict[str, Any]:
    """Decode and validate raw ``data-catalog.json`` bytes within size limits."""
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError(
            f"Data catalog exceeds maximum allowed size ({MAX_CATALOG_BYTES} bytes)."
        )
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Data catalog is not valid UTF-8 JSON: {exc}") from exc
    return validate_catalog_document(decoded)


def compatible_data_packs(
    catalog: Mapping[str, Any] | None, *, app_version: str = __version__
) -> dict[str, dict[str, Any]]:
    """Return validated data pack entries compatible with ``app_version``."""
    if not catalog:
        return {}
    raw_packs = catalog.get("data_packs")
    if not isinstance(raw_packs, Mapping):
        return {}
    return {
        pack_id: dict(entry)
        for pack_id, entry in raw_packs.items()
        if isinstance(entry, Mapping)
        and is_app_compatible(entry, app_version=app_version)
    }


def compatible_genomes(
    catalog: Mapping[str, Any] | None, *, app_version: str = __version__
) -> list[dict[str, Any]]:
    """Return validated genome entries compatible with ``app_version``."""
    if not catalog:
        return []
    raw_genomes = catalog.get("genomes")
    if not isinstance(raw_genomes, list):
        return []
    return [
        {**entry, **({"terms": dict(entry["terms"])} if "terms" in entry else {})}
        for entry in raw_genomes
        if isinstance(entry, Mapping)
        and is_app_compatible(entry, app_version=app_version)
    ]


def catalog_cache_path(reflib_dir: str | Path | None = None) -> Path:
    """Preferred local cache path for the last validated ``data-catalog.json``."""
    if reflib_dir is not None and str(reflib_dir).strip():
        return Path(reflib_dir) / CACHE_FILENAME
    return app_data_root() / "state" / STATE_CACHE_FILENAME


def _candidate_cache_paths(
    reflib_dir: str | Path | None = None, *, cache_file: Path | None = None
) -> tuple[Path, ...]:
    if cache_file is not None:
        return (cache_file,)
    state_path = app_data_root() / "state" / STATE_CACHE_FILENAME
    if reflib_dir is not None and str(reflib_dir).strip():
        lib_path = Path(reflib_dir) / CACHE_FILENAME
        return (lib_path, state_path) if lib_path != state_path else (state_path,)
    return (state_path,)


def active_cache_path(reflib_dir: str | Path | None = None) -> Path | None:
    """First valid cache file path (library cache before app state), or None."""
    for candidate in _candidate_cache_paths(reflib_dir):
        if _load_one_cache_file(candidate) is not None:
            return candidate
    return None


def _load_one_cache_file(path: Path) -> dict[str, Any] | None:
    if not read_scope.may_follow(path):
        logging.debug("Skipping data catalog cache outside allowed folders: %s", path)
        return None
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        logging.warning("Could not inspect data catalog cache %s: %s", path, exc)
        return None
    if is_reparse_link(info):
        logging.warning("Ignoring symlinked data catalog cache: %s", path)
        return None
    if info.st_size > MAX_CATALOG_BYTES:
        logging.warning(
            "Ignoring oversized data catalog cache (%d bytes): %s", info.st_size, path
        )
        return None
    cache_key = (
        str(path),
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    with _CACHE_LOCK:
        cached = _PARSED_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        with local_reads_only(), reference_read(path), path.open("rb") as stream:
            raw = stream.read(MAX_CATALOG_BYTES + 1)
        document = parse_catalog_bytes(raw)
    except (OSError, ValueError, OnlineOnlyError) as exc:
        logging.warning(
            "Ignoring invalid or unavailable cached data catalog %s; falling back to bundled defaults: %s",
            path,
            exc,
        )
        return None
    with _CACHE_LOCK:
        _PARSED_CACHE[cache_key] = document
    return document


def load_cached_catalog(
    reflib_dir: str | Path | None = None, *, cache_file: Path | None = None
) -> dict[str, Any] | None:
    """Load the last validated cached catalog offline; return None to fall back."""
    for candidate in _candidate_cache_paths(reflib_dir, cache_file=cache_file):
        document = _load_one_cache_file(candidate)
        if document is not None:
            return document
    return None


def data_pack_update(
    pack_id: str,
    installed_version: str | None,
    *,
    bundled_version: str | None = None,
    bundled_bytes: int | None = None,
    packs: Mapping[str, Mapping[str, Any]] | None = None,
    reflib_dir: str | Path | None = None,
    app_version: str = __version__,
) -> dict[str, Any]:
    """Compare bundled and compatible remote metadata against an installed version."""
    active_packs = (
        packs
        if packs is not None
        else compatible_data_packs(
            load_cached_catalog(reflib_dir), app_version=app_version
        )
    )
    remote = active_packs.get(pack_id)
    available = bundled_version
    download_bytes = bundled_bytes
    source = "bundled"
    remote_version = remote.get("version") if isinstance(remote, Mapping) else None
    use_remote = False
    if isinstance(remote_version, str):
        if available is None or is_newer_version(available, remote_version):
            use_remote = True
    if use_remote and isinstance(remote, Mapping):
        available = str(remote["version"])
        remote_size = remote.get("size")
        if isinstance(remote_size, int) and not isinstance(remote_size, bool):
            download_bytes = remote_size
        source = "remote"
    update_available = bool(
        installed_version
        and available
        and is_newer_version(installed_version, available)
    )
    result: dict[str, Any] = {
        "availableVersion": available,
        "downloadBytes": download_bytes,
        "updateAvailable": update_available,
        "catalogSource": source,
    }
    if use_remote and isinstance(remote, Mapping):
        result["url"] = remote["url"]
        result["sha256"] = remote["sha256"]
        if "notes" in remote:
            result["notes"] = remote["notes"]
    return result


def _default_fetch(url: str, timeout: float) -> bytes:
    from urllib.error import HTTPError

    from wgsextract_cli.core.cancellable_http import http_response
    from wgsextract_cli.core.ref_library.segmented import user_agent

    def fetch_one(target_url: str) -> bytes:
        request = Request(
            target_url,
            headers={
                "Accept": "application/json",
                "User-Agent": user_agent(target_url),
            },
        )
        with http_response(request, timeout=timeout) as response:
            return bytes(response.read(MAX_CATALOG_BYTES + 1))

    try:
        return fetch_one(url)
    except HTTPError as exc:
        if exc.code == 404 and url == DATA_CATALOG_URL:
            logging.debug(
                "Rolling data-catalog asset returned 404; trying %s.",
                DATA_CATALOG_FALLBACK_URL,
            )
            return fetch_one(DATA_CATALOG_FALLBACK_URL)
        raise


def refresh_data_catalog(
    *,
    allow_update_checks: bool = False,
    url: str = DATA_CATALOG_URL,
    reflib_dir: str | Path | None = None,
    cache_file: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    fetcher: Callable[[str, float], bytes] | None = None,
) -> CatalogRefreshResult:
    """Fetch, validate, and atomically cache ``data-catalog.json`` when opted in.

    Never raises for disabled updates, offline mode, network failures, or
    invalid remote documents; preserves the last validated cache on failure.
    """
    target = cache_file or catalog_cache_path(reflib_dir)
    existing = load_cached_catalog(reflib_dir, cache_file=cache_file)
    if not allow_update_checks:
        return CatalogRefreshResult(status="disabled", catalog=existing, path=target)
    try:
        _require_url(url, "url", schemes=("https",))
    except ValueError as exc:
        logging.warning("Refusing invalid data catalog URL: %s", exc)
        return CatalogRefreshResult(
            status="invalid", catalog=existing, path=target, error=str(exc)
        )
    try:
        require_network("Data catalog update check", large=False)
    except NetworkRestricted as exc:
        return CatalogRefreshResult(
            status="offline", catalog=existing, path=target, error=str(exc)
        )
    fetch = fetcher or _default_fetch
    try:
        raw = fetch(url, timeout)
    except Exception as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        from wgsextract_cli.core.download_progress import redact_url, redact_urls

        detail = redact_urls(str(exc), sources=(url,))
        logging.warning(
            "Could not fetch remote data catalog %s: %s", redact_url(url), detail
        )
        return CatalogRefreshResult(
            status="error", catalog=existing, path=target, error=detail
        )
    try:
        document = parse_catalog_bytes(raw)
    except ValueError as exc:
        logging.warning(
            "Remote data catalog failed validation; keeping existing cache: %s", exc
        )
        return CatalogRefreshResult(
            status="invalid", catalog=existing, path=target, error=str(exc)
        )
    canonical = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if existing == document:
        return CatalogRefreshResult(status="unchanged", catalog=document, path=target)
    if not read_scope.may_follow(target):
        logging.warning(
            "Refusing to write data catalog cache outside allowed folders: %s", target
        )
        return CatalogRefreshResult(
            status="error",
            catalog=existing,
            path=target,
            error="Cache path is outside the allowed folders.",
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, canonical)
    except OSError as exc:
        logging.warning("Could not save validated data catalog to %s: %s", target, exc)
        return CatalogRefreshResult(
            status="error", catalog=existing, path=target, error=str(exc)
        )
    clear_catalog_caches()
    return CatalogRefreshResult(status="updated", catalog=document, path=target)


def _cli_main(argv: list[str] | None = None) -> int:
    """Internal entrypoint for opted-in startup catalog refresh."""
    import argparse

    from wgsextract_cli.core.network_policy import network_options

    parser = argparse.ArgumentParser(
        prog="python -m wgsextract_cli.core.data_catalog",
        description="Refresh the local data-catalog.json cache when opted in.",
    )
    parser.add_argument(
        "--allow-update-checks",
        action="store_true",
        help="Explicit opt-in matching Allow check for updates.",
    )
    parser.add_argument("--network", choices=("off", "low", "full"), default=None)
    parser.add_argument("--ref", default=None, help="Optional reference library path.")
    parser.add_argument("--url", default=DATA_CATALOG_URL)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args(argv)
    from wgsextract_cli.core.command_migration import (
        SavedDataError,
        refuse_newer_data,
    )
    from wgsextract_cli.core.config import ensure_settings_loaded, settings

    ensure_settings_loaded()
    try:
        refuse_newer_data()
    except SavedDataError as exc:
        print(f"data_catalog: {exc}", file=sys.stderr)
        return 1
    reflib = args.ref
    if not reflib:
        configured = settings.get("reference_library")
        if isinstance(configured, str) and configured.strip():
            candidate = Path(configured.strip())
            if candidate.is_dir() or (candidate / CACHE_FILENAME).exists():
                reflib = str(candidate)
    with network_options(args.network, False):
        result = refresh_data_catalog(
            allow_update_checks=args.allow_update_checks,
            url=args.url,
            reflib_dir=reflib,
            timeout=args.timeout,
        )
    payload = {
        "status": result.status,
        "catalogVersion": result.catalog.get("catalog_version")
        if result.catalog
        else None,
        "path": str(result.path) if result.path is not None else None,
        "error": result.error,
    }
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
