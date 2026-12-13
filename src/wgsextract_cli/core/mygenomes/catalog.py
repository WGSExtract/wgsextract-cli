"""My Genomes library entries: one folder per tester (or per sample) in the
library, holding the entry's catalog and the outputs made from its files.

An entry's catalog is its ``genome-config.toml``, which ``--genome`` already
reads. Besides the selected ``alignment``, ``vcf``, ``fastq_r1`` and
``fastq_r2`` it records the entry (``[entry]``: name, the lab's sample ID,
kind, first test date) and the files catalogued for it (``[[files]]``), which
stay where the lab delivered them. Older releases keep these tables untouched.
Files in the entry folder itself belong to it without being listed; removing
one from the entry lists it under ``[entry] excluded``."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.config import mygenomes_library
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_KEYS,
    GENOME_CONFIG_NAME,
    GenomeConfigStamp,
    genome_config_stamp,
    genome_folder,
    read_genome_config,
    write_genome_config,
)
from wgsextract_cli.core.mygenomes.files import ROLES, Origin, Role
from wgsextract_cli.core.paths import is_cloud_offline_path, online_only_message
from wgsextract_cli.core.utils import UsageError, WGSExtractError

Kind = Literal["genome", "microarray"]
KINDS: tuple[Kind, ...] = ("genome", "microarray")
# Testers known only by a microarray file or two, each an entry in this folder.
SINGLETS_FOLDER = "Microarray Singlets"
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def library_root() -> Path:
    return Path(mygenomes_library()).expanduser().absolute()


def path_key(path: Path) -> str:
    """How two spellings of one path compare equal on this platform."""
    return os.path.normcase(os.path.normpath(str(path.expanduser().absolute())))


@dataclass
class CatalogFile:
    """A file catalogued for an entry, with what was learnt about it."""

    path: Path
    role: Role
    origin: Origin
    size: int | None = None
    mtime: int | None = None
    added: str = ""
    user: bool = False
    archive: bool = False
    hidden: bool = False
    stats: dict[str, Any] = field(default_factory=dict)

    def to_toml(self, folder: Path) -> dict[str, Any]:
        try:
            shown = self.path.relative_to(folder).as_posix()
        except ValueError:
            shown = self.path.as_posix()
        table: dict[str, Any] = {
            "path": shown,
            "role": self.role,
            "origin": self.origin,
        }
        for key in ("size", "mtime"):
            if getattr(self, key) is not None:
                table[key] = getattr(self, key)
        if self.added:
            table["added"] = self.added
        for key in ("user", "archive", "hidden"):
            if getattr(self, key):
                table[key] = True
        if self.stats:
            table["stats"] = self.stats
        return table

    @classmethod
    def from_toml(cls, table: dict[str, Any], folder: Path) -> CatalogFile | None:
        raw = table.get("path")
        role = table.get("role")
        if not isinstance(raw, str) or not raw or role not in ROLES:
            return None
        path = Path(raw).expanduser()
        stats = table.get("stats")
        return cls(
            path=path if path.is_absolute() else folder / path,
            role=role,
            origin="generated" if table.get("origin") == "generated" else "lab",
            size=table["size"] if isinstance(table.get("size"), int) else None,
            mtime=table["mtime"] if isinstance(table.get("mtime"), int) else None,
            added=str(table.get("added", "")),
            user=table.get("user") is True,
            archive=table.get("archive") is True,
            hidden=table.get("hidden") is True,
            stats=dict(stats) if isinstance(stats, dict) else {},
        )


@dataclass
class Entry:
    """One library entry: a tester or sample, and its catalogued files."""

    id: str
    folder: Path
    name: str
    kind: Kind = "genome"
    sample_id: str = ""
    first_tested: str = ""
    created: str = ""
    note: str = ""
    relationship: str = ""
    removed: bool = False
    files: list[CatalogFile] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    config_online_only: bool = False
    # The catalog as read: saving refuses to overwrite a later edit.
    config_stamp: GenomeConfigStamp | None = None

    @property
    def config_path(self) -> Path:
        return self.folder / GENOME_CONFIG_NAME

    @property
    def primary(self) -> dict[str, Path]:
        """The files ``--genome`` uses: alignment, vcf, fastq_r1, fastq_r2."""
        chosen = {}
        for key in GENOME_CONFIG_KEYS:
            value = self.raw.get(key)
            if isinstance(value, str) and value:
                path = Path(value).expanduser()
                chosen[key] = path if path.is_absolute() else self.folder / path
        return chosen

    def set_primary(self, key: str, path: Path | None) -> None:
        if path is None:
            self.raw.pop(key, None)
            return
        try:
            self.raw[key] = path.relative_to(self.folder).as_posix()
        except ValueError:
            self.raw[key] = path.as_posix()

    def find(self, path: Path) -> CatalogFile | None:
        key = path_key(path)
        return next((f for f in self.files if path_key(f.path) == key), None)

    def is_excluded(self, path: Path) -> bool:
        return path_key(path) in {path_key(self.folder / p) for p in self.excluded}

    def to_document(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"name": self.name, "kind": self.kind}
        for key in ("sample_id", "first_tested", "created", "note", "relationship"):
            if getattr(self, key):
                entry[key] = getattr(self, key)
        if self.removed:
            entry["removed"] = True
        if self.excluded:
            entry["excluded"] = sorted(set(self.excluded))
        document = {k: v for k, v in self.raw.items() if k not in ("entry", "files")}
        document["entry"] = entry
        if self.files:
            document["files"] = [f.to_toml(self.folder) for f in self.files]
        return document

    def save(self) -> None:
        if not read_scope.may_follow(self.folder) or not read_scope.may_follow(
            self.config_path
        ):
            raise WGSExtractError(
                f"Refusing to write {self.config_path} outside allowed folders."
            )
        if (
            self.config_online_only
            or is_cloud_offline_path(self.config_path, follow_symlinks=False)
            or is_cloud_offline_path(self.config_path)
        ):
            raise UsageError(online_only_message(self.config_path))
        # Saving rewrites [entry] and [[files]] from what was parsed, which
        # would silently drop a record the parser couldn't represent.
        if is_malformed_catalog(self.raw, self.folder):
            raise WGSExtractError(
                f"This person's {GENOME_CONFIG_NAME} is unreadable; "
                "fix it before updating it."
            )
        document = self.to_document()
        self.folder.mkdir(parents=True, exist_ok=True)
        # The stamp of this save, not of whatever is on disk by now: another
        # program may save in between, and this entry's next save must refuse
        # to overwrite that.
        self.config_stamp = write_genome_config(
            self.config_path,
            document,
            expected_stamp=self.config_stamp,
            check_stamp=True,
        )
        self.raw = document

    def require_readable_catalog(self, action: str) -> None:
        """Fail closed before destructive or output-eligibility checks when
        the entry's catalog is online-only or unreadable."""
        if not read_scope.may_follow(self.folder) or not read_scope.may_follow(
            self.config_path
        ):
            raise WGSExtractError(
                f"Refusing to read {self.config_path} outside allowed folders."
            )
        if (
            self.config_online_only
            or is_cloud_offline_path(self.config_path, follow_symlinks=False)
            or is_cloud_offline_path(self.config_path)
        ):
            raise WGSExtractError(
                f"This person's {GENOME_CONFIG_NAME} is online-only; "
                f"make it available offline before {action}."
            )
        if not self.config_path.exists() and not self.config_path.is_symlink():
            return
        if is_malformed_catalog(read_genome_config(self.config_path), self.folder):
            raise WGSExtractError(
                f"This person's {GENOME_CONFIG_NAME} is unreadable; "
                f"fix it before {action}."
            )


def is_malformed_catalog(raw: dict[str, Any], folder: Path) -> bool:
    """Whether a parsed ``genome-config.toml`` holds anything ``entry_from_raw``
    would silently drop: a non-table ``[entry]``, a non-list ``excluded``, or
    ``files`` that isn't a list of ``[[files]]`` records each with a path and
    a known role. Listing tolerates such a catalog; destructive and
    output-eligibility decisions treat it as unreadable."""
    raw_entry = raw.get("entry")
    if raw_entry is not None and not isinstance(raw_entry, dict):
        return True
    if isinstance(raw_entry, dict) and not isinstance(
        raw_entry.get("excluded", []), list
    ):
        return True
    raw_files = raw.get("files")
    if raw_files is None:
        return False
    if not isinstance(raw_files, list):
        return True
    try:
        return any(
            not isinstance(item, dict) or CatalogFile.from_toml(item, folder) is None
            for item in raw_files
        )
    except (RuntimeError, ValueError):
        return True


def entry_from_raw(
    folder: Path,
    entry_id: str,
    raw: dict[str, Any],
    *,
    config_online_only: bool = False,
    config_stamp: GenomeConfigStamp | None = None,
) -> Entry:
    """Build an ``Entry`` from an already-parsed ``genome-config.toml`` mapping."""
    found = raw.get("entry")
    table: dict[str, Any] = found if isinstance(found, dict) else {}
    raw_files = raw.get("files")
    files = (
        [
            parsed
            for item in raw_files
            if isinstance(item, dict)
            and (parsed := CatalogFile.from_toml(item, folder))
        ]
        if isinstance(raw_files, list)
        else []
    )
    kind = table.get("kind")
    excluded = table.get("excluded", [])
    return Entry(
        id=entry_id,
        folder=folder,
        name=str(table.get("name") or folder.name),
        kind=kind if kind in KINDS else _default_kind(entry_id),
        sample_id=str(table.get("sample_id", "")),
        first_tested=str(table.get("first_tested", "")),
        created=str(table.get("created", "")),
        note=str(table.get("note", "")),
        relationship=str(table.get("relationship", "")),
        removed=table.get("removed") is True,
        files=files,
        excluded=[str(p) for p in excluded] if isinstance(excluded, list) else [],
        raw=raw,
        config_online_only=config_online_only,
        config_stamp=config_stamp,
    )


def load_entry(folder: Path, entry_id: str) -> Entry:
    """The entry in ``folder``; a folder without a catalog yet (an older
    --genome folder) is an entry named after the folder."""
    config_path = folder / GENOME_CONFIG_NAME
    if not read_scope.may_follow(folder) or not read_scope.may_follow(config_path):
        raise WGSExtractError(
            f"Refusing to read {config_path} outside allowed folders."
        )
    config_online_only = is_cloud_offline_path(
        config_path, follow_symlinks=False
    ) or is_cloud_offline_path(config_path)
    # Stamped before reading, so an edit in between fails the save instead
    # of being overwritten.
    stamp = genome_config_stamp(config_path)
    raw = {} if config_online_only else read_genome_config(config_path)
    return entry_from_raw(
        folder,
        entry_id,
        raw,
        config_online_only=config_online_only,
        config_stamp=stamp,
    )


def _default_kind(entry_id: str) -> Kind:
    return "microarray" if entry_id.split("/", 1)[0] == SINGLETS_FOLDER else "genome"


def entry(entry_id: str, root: Path | None = None) -> Entry:
    """The entry with this ID (its folder in the library, '/'-separated)."""
    root = root or library_root()
    folder = genome_folder(root, entry_id.rstrip("/"))
    if not folder.is_dir():
        raise WGSExtractError(f"No My Genomes entry '{entry_id}' in {root}.")
    return load_entry(folder, entry_id.rstrip("/"))


def folder_name(name: str) -> str:
    """A folder name for an entry called ``name``: safe on every platform."""
    cleaned = _UNSAFE.sub(" ", name).strip(" .")
    return re.sub(r"\s+", " ", cleaned)[:80].rstrip(" .") or "Genome"


def create_entry(
    name: str, kind: Kind = "genome", root: Path | None = None, *, sample_id: str = ""
) -> Entry:
    """A new, empty entry in a folder named after ``name`` (made unique)."""
    root = root or library_root()
    parent = root / SINGLETS_FOLDER if kind == "microarray" else root
    base = folder_name(name)
    if kind == "genome" and base == SINGLETS_FOLDER:
        base += " (genome)"
    folder = parent / base
    number = 2
    while folder.exists():
        folder = parent / f"{base} {number}"
        number += 1
    entry_id = folder.relative_to(root).as_posix()
    new = Entry(
        id=entry_id,
        folder=folder,
        name=name.strip() or base,
        kind=kind,
        sample_id=sample_id,
        created=now(),
    )
    new.save()
    return new
