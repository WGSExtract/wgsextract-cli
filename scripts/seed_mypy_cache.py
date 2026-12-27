"""Start a worktree's first type check from another worktree's mypy cache (#3112).

mypy re-checks every cached module's options, version and source before using
it, with one shortcut: it skips hashing a file whose path, size and
modification second match the cached ones. Two checkouts can match by chance,
so the copy forgets the times and mypy hashes each source once.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import tomllib
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from scripts.maintainer_git import git_bytes, git_text

CACHE = ".mypy_cache"
# Newest caches compared by commit, then copied from until one works.
_COMPARED = 8
_TRIED = 3


class Unusable(Exception):
    """This worktree's cache can't be reused here."""


def _databases(root: Path, platform: str) -> list[Path]:
    return sorted((root / CACHE / platform).glob("*/*.db"))


def _mypy_settings(root: Path) -> object:
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        return tomllib.loads(text)["tool"]["mypy"]
    except (OSError, ValueError, KeyError):
        return None


def _worktree_heads(root: Path) -> dict[Path, str]:
    """Every other worktree of this clone, with the commit it has checked out."""
    listing = git_bytes("worktree", "list", "--porcelain", "-z", cwd=root)
    heads: dict[Path, str] = {}
    for record in listing.decode("utf-8", "surrogateescape").split("\0\0"):
        fields = dict(line.partition(" ")[::2] for line in record.split("\0"))
        if "worktree" in fields and "HEAD" in fields:
            heads[Path(fields["worktree"]).resolve()] = fields["HEAD"]
    heads.pop(root.resolve(), None)
    return heads


def _sources(root: Path, platforms: Sequence[str]) -> list[Path]:
    """Worktrees whose caches fit, fewest changed Python files first."""
    settings = _mypy_settings(root)
    heads = _worktree_heads(root)
    written: dict[Path, float] = {}
    for tree in heads:
        databases = [_databases(tree, platform) for platform in platforms]
        if all(databases) and _mypy_settings(tree) == settings:
            written[tree] = max(
                path.stat().st_mtime for group in databases for path in group
            )
    recent = sorted(written, key=lambda tree: -written[tree])[:_COMPARED]

    def changed(tree: Path) -> int:
        paths = git_text(
            "diff", "--name-only", "HEAD", heads[tree], "--", "*.py", cwd=root
        )
        return len(paths.splitlines())

    return sorted(recent, key=changed)


def _forget_times(database: sqlite3.Connection) -> None:
    """Make mypy compare file contents with every entry, not modification times."""
    from librt import internal
    from mypy.cache import CACHE_VERSION, CacheMeta, ReadBuffer, WriteBuffer
    from mypy.version import __version__

    header = bytes([internal.cache_version(), CACHE_VERSION])
    rows = database.execute(
        "SELECT path, data FROM files2 WHERE path LIKE '%.meta.ff'"
    ).fetchall()
    updated: list[tuple[bytes, str]] = []
    for path, data in rows:
        meta = (
            CacheMeta.read(ReadBuffer(data[len(header) :]), "")
            if data.startswith(header)
            else None
        )
        if meta is None or meta.version_id != __version__:
            raise Unusable("written by another mypy version")
        meta.mtime = -1
        buffer = WriteBuffer()
        meta.write(buffer)
        updated.append((header + buffer.getvalue(), path))
    # Records written with --no-fixed-format-cache; "@" names are not modules.
    rows = database.execute(
        "SELECT path, data FROM files2"
        " WHERE path LIKE '%.meta.json' AND path NOT LIKE '@%'"
    ).fetchall()
    for path, data in rows:
        record = json.loads(data)
        if not isinstance(record, dict) or record.get("version_id") != __version__:
            raise Unusable("written by another mypy version")
        record["mtime"] = -1
        updated.append((json.dumps(record).encode(), path))
    database.executemany("UPDATE files2 SET data = ? WHERE path = ?", updated)
    database.commit()


def _copy_database(source: Path, target: Path) -> None:
    """Copy one database whole, even while a type check there is writing to it."""
    uri = f"{source.resolve().as_uri()}?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True, timeout=2)) as original,
        closing(sqlite3.connect(target)) as copy,
    ):
        original.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
        copy.execute("PRAGMA synchronous=OFF")
        _forget_times(copy)


def _copy(source: Path, root: Path, platforms: Sequence[str]) -> None:
    cache = root / CACHE
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="seed-", dir=cache) as scratch:
        for platform in platforms:
            for database in _databases(source, platform):
                relative = database.relative_to(source / CACHE)
                target = Path(scratch) / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                _copy_database(database, target)
            tag = source / CACHE / platform / "CACHEDIR.TAG"
            if tag.is_file():
                shutil.copyfile(tag, Path(scratch) / platform / tag.name)
        for platform in platforms:
            # A check that started here meanwhile keeps the cache it created.
            if not (cache / platform).exists():
                (Path(scratch) / platform).rename(cache / platform)


def seed(root: Path, platforms: Sequence[str]) -> Path | None:
    """Fill missing platform caches; return the worktree they came from.

    Seeding only saves time: any failure leaves the usual cold check.
    """
    missing = [name for name in platforms if not (root / CACHE / name).exists()]
    if not missing:
        return None
    try:
        sources = _sources(root, missing)[:_TRIED]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    for source in sources:
        try:
            _copy(source, root, missing)
        except (Unusable, ImportError, OSError, ValueError, sqlite3.Error):
            continue
        return source
    return None
