"""Resolve catalog hints without decoding a genome or following header URIs."""

import hashlib
import re
import stat
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import unquote, urlsplit

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    reference_dict_path,
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.catalog import (
    get_available_genomes,
    get_genome_status,
)

from .library import WatchedFiles, watch_file
from .path_guard import PathGuard
from .repair_hints import fasta_index_hint, reference_download_hint
from .transport import LibraryReadiness, RepairHint

_DICT_LIMIT = 2 << 20
_M5 = re.compile(r"[0-9a-f]{32}")
ReferenceStatus = Literal["installed", "unindexed", "incomplete", "missing"]
_STATES: tuple[ReferenceStatus, ...] = (
    "installed",
    "unindexed",
    "incomplete",
    "missing",
)


class CatalogGenome(NamedTuple):
    code: str
    final: str
    urls: tuple[str, ...]


class CatalogMatch(NamedTuple):
    candidates: tuple[CatalogGenome, ...]
    named: CatalogGenome | None
    checksums: str | None = None


@lru_cache(maxsize=256)
def _catalog_models(signature: str) -> tuple[CatalogGenome, ...]:
    models: dict[str, CatalogGenome] = {}
    for row in get_available_genomes():
        if row["md5"] != signature or not row["code"] or not row["final"]:
            continue
        final = str(row["final"])
        model = models.get(final, CatalogGenome(str(row["code"]), final, ()))
        if url := row["url"]:
            model = CatalogGenome(model.code, final, (*model.urls, str(url)))
        models[final] = model
    return tuple(models.values())


def _basename(uri: str) -> str:
    try:
        return (
            unquote(urlsplit(uri).path).replace("\\", "/").rsplit("/", 1)[-1].casefold()
        )
    except ValueError:
        return ""


def _from_uri(
    uris: set[str], models: tuple[CatalogGenome, ...]
) -> CatalogGenome | None:
    named: set[CatalogGenome] = set()
    for uri in uris:
        name = _basename(uri)
        matches = (
            [model for model in models if uri in model.urls]
            or [model for model in models if model.final.casefold() == name]
            or [
                model
                for model in models
                if name and any(_basename(url) == name for url in model.urls)
            ]
        )
        named.update(matches)
    if len(named) == 1:
        return next(iter(named))
    return None


def _checksum_digest(rows: list[dict[str, str]]) -> str | None:
    fields = [
        (row.get("SN", ""), row.get("LN", ""), row.get("M5", "").lower())
        for row in rows
    ]
    if not fields or any(
        not name or not length or not _M5.fullmatch(m5) for name, length, m5 in fields
    ):
        return None
    if len({name for name, _, _ in fields}) != len(fields):
        return None
    return hashlib.sha256(repr(sorted(fields)).encode()).hexdigest()


def match_catalog(signature: str, header: str) -> CatalogMatch | None:
    """Keep distinct FASTAs with the same SN/LN signature; mirrors are one copy."""
    models = _catalog_models(signature)
    if not models:
        return None
    rows = header_sequences(header)
    checksums = _checksum_digest(rows)
    if len(models) == 1:
        return CatalogMatch(models, models[0], checksums)
    if signature == "ed9f80c8e04c461cba35dd1b85a2e2e8":
        from wgsextract_cli.core.ref_library.models import identify_reference

        identified = identify_reference(header, signature)
        named = (
            next((m for m in models if m.final == identified.fasta), None)
            if identified and identified.fasta
            else None
        )
    else:
        named = _from_uri({uri for row in rows if (uri := row.get("UR"))}, models)
    return CatalogMatch(models, named, checksums)


@lru_cache(maxsize=4)
def _read_checksums(raw: bytes) -> str | None:
    return _checksum_digest(header_sequences(raw.decode("utf-8")))


def _dictionary_checksums(path: Path) -> str | None:
    if not read_scope.may_follow(path):
        return None
    try:
        info = path.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and not is_cloud_offline(info)
            and info.st_size <= _DICT_LIMIT
        ):
            # A same-size edit within one filesystem tick can leave the stamp
            # unchanged. Reuse parsing only for identical dictionary bytes.
            with path.open("rb") as stream:
                raw = stream.read(_DICT_LIMIT + 1)
            if len(raw) <= _DICT_LIMIT:
                return _read_checksums(raw)
    except (OSError, UnicodeError):
        pass
    return None


def catalog_readiness(
    match: CatalogMatch,
    root: str,
    sizes: Mapping[str, int] | None,
    *,
    watched_files: WatchedFiles | None = None,
) -> tuple[str | None, LibraryReadiness]:
    model = match.named
    eligible = match.candidates
    genomes = Path(reference_genomes_dir(root))
    if match.checksums:
        checksums: dict[CatalogGenome, str | None] = {}
        for entry in match.candidates:
            dict_path = Path(reference_dict_path(genomes / entry.final))
            if watched_files is not None and read_scope.may_follow(dict_path):
                watch_file(watched_files, dict_path)
            checksums[entry] = _dictionary_checksums(dict_path)
        eligible = tuple(
            entry
            for entry in match.candidates
            if checksums[entry] in {None, match.checksums}
        )
        if model and checksums[model] not in {None, match.checksums}:
            model = None
        elif not model and all(checksums.values()):
            matches = [
                entry
                for entry, digest in checksums.items()
                if digest == match.checksums
            ]
            if len(matches) == 1:
                model = matches[0]
    if watched_files is not None:
        for entry in eligible:
            fasta = genomes / entry.final
            candidates = [fasta, Path(f"{fasta}.fai"), Path(f"{fasta}.partial")]
            if fasta.suffix.lower() in {".gz", ".bgz"}:
                candidates.append(Path(f"{fasta}.gzi"))
            for candidate in candidates:
                if read_scope.may_follow(candidate):
                    watch_file(watched_files, candidate)
    statuses = {
        entry: get_genome_status(entry.final, root, require_gzi=True)
        for entry in eligible
    }
    readiness = LibraryReadiness()
    status = (
        statuses[model]
        if model
        else "installed"
        if "installed" in statuses.values()
        else None
    )
    for state in _STATES:
        if state == status:
            readiness["catalog_reference"] = state
            break
    if (
        model
        and model.urls
        and sizes
        and (size := sizes.get(model.urls[0]))
        and size <= 2**53 - 1
    ):
        readiness["reference_download_bytes"] = size
    return model.code if model else None, readiness


def catalog_repair(
    path: Path,
    match: CatalogMatch,
    root: str | Path,
    guard: PathGuard,
    code: str | None,
    facts: LibraryReadiness,
) -> RepairHint | None:
    models = [genome for genome in match.candidates if genome.code == code]
    genomes = Path(reference_genomes_dir(root))
    if len(models) != 1 or not guard.allows(genomes):
        return None
    [genome] = models
    fasta = genomes / genome.final
    if not guard.allows(fasta):
        return None
    status = facts.get("catalog_reference")
    if status == "unindexed":
        return fasta_index_hint(fasta, guard)
    if (
        status in {"missing", "incomplete"}
        and genomes == Path(reference_genomes_dir(resolve_reference_library()))
        and any(urlsplit(url).scheme in {"http", "https", "ftp"} for url in genome.urls)
    ):
        return reference_download_hint(path, genome.code)
    return None
