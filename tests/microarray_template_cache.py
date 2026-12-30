"""Cross-worker atomic caches for packaged microarray templates and assets."""

from __future__ import annotations

import contextlib
import hashlib
import mmap
import os
import shutil
from collections.abc import Callable, Iterator, Set
from contextvars import Context
from functools import cache
from pathlib import Path
from typing import Any, cast

import pytest

from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray import chm13, revisions, site_map, site_map_cache
from wgsextract_cli.core.microarray.templates import (
    _PACKAGED_TEMPLATES,
    delta_bases,
    template_rows,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CACHE_ROOT = _REPO_ROOT / "out" / "test-fixtures"
_PACKAGED_ROOT = _PACKAGED_TEMPLATES.resolve()

_FileStamp = tuple[str, int, int]
_TemplateIdKey = tuple[str, tuple[_FileStamp, ...]]


def _contains_sorted_line(buf: bytes | mmap.mmap, item: str) -> bool:
    """Binary search a sorted, newline-delimited UTF-8 byte buffer."""
    if not buf or "\n" in item:
        return False
    needle = item.encode("utf-8")
    lo = 0
    hi = len(buf) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        start = buf.rfind(b"\n", lo, mid + 1) + 1
        end = buf.find(b"\n", start, hi + 1)
        if end == -1:
            break
        line = buf[start:end]
        if line == needle:
            return True
        if line < needle:
            lo = end
        else:
            hi = start - 1
    return False


class _UnionView(Set[str]):
    """Lazy union of a small set with a large cached template ID set."""

    __slots__ = ("_small", "_large")

    def __init__(self, small: frozenset[str], large: _FastIdSet) -> None:
        self._small = small
        self._large = large

    def __contains__(self, item: object) -> bool:
        return item in self._small or item in self._large

    def __iter__(self) -> Iterator[str]:
        yield from self._large
        for item in self._small:
            if item not in self._large:
                yield item

    def __len__(self) -> int:
        large = self._large
        if len(self._small) > 1024:
            items = large._materialize()
            return len(items) + sum(1 for item in self._small if item not in items)
        return len(large) + sum(1 for item in self._small if item not in large)


class _FastIdSet(Set[str]):
    """Read-only marker-ID set backed by sorted UTF-8 bytes with lazy materialization."""

    __slots__ = ("_buf", "_count", "_items")

    def __init__(self, buf: bytes | mmap.mmap, count: int) -> None:
        self._buf = buf
        self._count = count
        self._items: frozenset[str] | None = None

    def _materialize(self) -> frozenset[str]:
        if self._items is None:
            raw = self._buf[1:-1].decode("utf-8") if len(self._buf) > 2 else ""
            self._items = frozenset(raw.splitlines()) if raw else frozenset()
        return self._items

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str):
            return False
        if self._items is not None:
            return item in self._items
        return _contains_sorted_line(self._buf, item)

    def __iter__(self) -> Iterator[str]:
        return iter(self._materialize())

    def __len__(self) -> int:
        return self._count

    def _intersect(self, other: set[str] | frozenset[str]) -> frozenset[str]:
        if self._items is not None or len(other) > 1024:
            return frozenset(other.intersection(self._materialize()))
        return frozenset(
            item for item in other if _contains_sorted_line(self._buf, item)
        )

    def __and__(self, other: Any) -> frozenset[str]:
        if isinstance(other, (set, frozenset)):
            return self._intersect(other)
        return NotImplemented

    def __rand__(self, other: Any) -> frozenset[str]:
        if isinstance(other, (set, frozenset)):
            return self._intersect(other)
        return NotImplemented

    def __or__(self, other: Any) -> _UnionView:
        if isinstance(other, frozenset):
            return _UnionView(other, self)
        return NotImplemented

    def __ror__(self, other: Any) -> _UnionView:
        if isinstance(other, frozenset):
            return _UnionView(other, self)
        return NotImplemented


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _complete(root: Path, names: tuple[str, ...]) -> bool:
    return (root / "complete").is_file() and all(
        (root / name).is_file() for name in names
    )


def _atomic_cache_dir(
    namespace: str,
    digest: str,
    names: tuple[str, ...],
    build: Callable[[Path], None],
    *,
    timeout: float = 1800,
) -> Path:
    """Build a versioned cache entry atomically, recovering from interrupted runs."""
    cache_dir = _CACHE_ROOT / namespace
    root = cache_dir / digest
    if _complete(root, names):
        return root
    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"{digest}.staging"
    with build_lock(str(root) + ".lock", timeout=timeout):
        if not _complete(root, names):
            _clear_path(root)
            _clear_path(staging)
            staging.mkdir(parents=True)
            try:
                build(staging)
                missing = [name for name in names if not (staging / name).is_file()]
                if missing:
                    raise FileNotFoundError(
                        f"Microarray cache builder did not produce: {', '.join(missing)}"
                    )
                (staging / "complete").touch()
                staging.rename(root)
            except BaseException:
                _clear_path(staging)
                raise
    return root


@cache
def _file_sha256_by_stamp(path: str, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size
    return hashlib.sha256(Path(path).read_bytes()).digest()


def _file_sha256(path: Path) -> bytes:
    stat = path.stat()
    return _file_sha256_by_stamp(str(path.resolve()), stat.st_mtime_ns, stat.st_size)


@cache
def _static_template_code_identity() -> bytes:
    from wgsextract_cli.core import chromosomes
    from wgsextract_cli.core.microarray import formats, templates

    paths = (
        Path(__file__),
        _REPO_ROOT / "pixi.lock",
        Path(templates.__file__),
        Path(formats.__file__),
        Path(revisions.__file__),
        Path(chromosomes.__file__),
    )
    hasher = hashlib.sha256()
    for path in paths:
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.digest()


def _corrections_path(packaged_root: Path | None = None) -> Path:
    root = _PACKAGED_ROOT if packaged_root is None else packaged_root
    return Path(root).resolve() / "corrections.tsv"


def _template_code_identity() -> bytes:
    hasher = hashlib.sha256()
    hasher.update(_static_template_code_identity())
    hasher.update(_corrections_path().read_bytes())
    hasher.update(b"\0")
    return hasher.digest()


def _is_packaged_body(path: str) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(_PACKAGED_ROOT).resolve())
    except OSError:
        return False


@cache
def _detectable_packaged_templates() -> tuple[str, ...]:
    from wgsextract_cli.core.microarray.templates import (
        _resolve_templates_for_format,
        get_template_format,
    )
    from wgsextract_cli.core.utils import WGSExtractError

    packaged_root = str(Path(_PACKAGED_ROOT).resolve())
    names: list[str] = []
    seen: set[str] = set()
    for rev in revisions.load_catalogue():
        if (
            rev.detectable
            and rev.template
            and rev.template_relation in {"exact", "same-markers"}
            and rev.template not in seen
        ):
            info = get_template_format(rev.template)
            if info is None:
                continue
            try:
                _resolve_templates_for_format([packaged_root], rev.template, info)
            except WGSExtractError:
                continue
            seen.add(rev.template)
            names.append(rev.template)
    return tuple(names)


def _template_id_cache_spec(format_name: str) -> tuple[str, list[str]]:
    from wgsextract_cli.core.microarray.templates import (
        _resolve_templates_for_format,
        get_template_format,
    )

    packaged_root = Path(_PACKAGED_ROOT).resolve()
    info = get_template_format(format_name)
    assert info is not None
    _, bodies = _resolve_templates_for_format([str(packaged_root)], format_name, info)
    corrections = _corrections_path(packaged_root)
    tracked_files = [
        *bodies,
        *(str(base) for body in bodies for base in delta_bases(body)),
        str(corrections),
    ]
    hasher = hashlib.sha256()
    hasher.update(_template_code_identity())
    hasher.update(format_name.encode("utf-8"))
    hasher.update(b"\0")
    for path in tracked_files:
        resolved = Path(path).resolve()
        hasher.update(str(resolved.relative_to(packaged_root)).encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(
            resolved.read_bytes() if resolved == corrections else _file_sha256(resolved)
        )
    return hasher.hexdigest(), list(bodies)


def _build_template_ids_cache(
    format_name: str, digest: str, bodies: list[str], *, timeout: float = 1800
) -> Path:
    def build(staging: Path) -> None:
        ids = sorted(
            {
                marker.encode("utf-8")
                for body in bodies
                for marker, _, _ in template_rows(format_name, body)
            }
        )
        payload = (b"\n" + b"\n".join(ids) + b"\n") if ids else b""
        (staging / "ids.sorted.txt").write_bytes(payload)
        (staging / "count.txt").write_text(str(len(ids)), encoding="utf-8")

    return _atomic_cache_dir(
        "microarray-template-ids",
        digest,
        ("ids.sorted.txt", "count.txt"),
        build,
        timeout=timeout,
    )


def _load_packaged_template_ids(format_name: str) -> _FastIdSet:
    """Load a packaged template's marker-ID set from the cross-worker disk cache."""
    from wgsextract_cli.core.utils import WGSExtractError

    digest, bodies = _template_id_cache_spec(format_name)
    names = ("ids.sorted.txt", "count.txt")
    root = _CACHE_ROOT / "microarray-template-ids" / digest
    if not _complete(root, names):
        try:
            root = _build_template_ids_cache(format_name, digest, bodies, timeout=0)
        except WGSExtractError:
            # Another xdist worker is building this template; steal unlocked
            # peer template builds so parallel workers finish the set together
            # instead of waiting on locks in lockstep.
            peers = _detectable_packaged_templates()
            if peers:
                start = os.getpid() % len(peers)
                rotated = (*peers[start:], *peers[:start])
                for peer in rotated:
                    if _complete(root, names):
                        break
                    if peer == format_name:
                        continue
                    peer_digest, peer_bodies = _template_id_cache_spec(peer)
                    peer_root = _CACHE_ROOT / "microarray-template-ids" / peer_digest
                    if _complete(peer_root, names):
                        continue
                    try:
                        _build_template_ids_cache(
                            peer, peer_digest, peer_bodies, timeout=0
                        )
                    except WGSExtractError:
                        continue
            root = _build_template_ids_cache(format_name, digest, bodies)
    count = int((root / "count.txt").read_text(encoding="utf-8").strip())
    # These content-keyed files are immutable. Map them read-only so workers
    # share/reclaim their pages instead of retaining ~90 MiB of Python bytes
    # per session. The map closes when the context's ID set is released.
    with (root / "ids.sorted.txt").open("rb") as handle:
        buf = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) if count else b""
    return _FastIdSet(buf, count)


class _PackagedTemplateIdDict(dict[_TemplateIdKey, Any]):
    """Lazily populate packaged template IDs from the cross-worker disk cache."""

    def get(self, key: _TemplateIdKey, default: Any = None) -> Any:
        cached = super().get(key)
        if cached is not None:
            return cached
        format_name, stamps = key
        paths = [path for path, _, _ in stamps]
        if not paths or not all(_is_packaged_body(path) for path in paths):
            return default
        ids = _load_packaged_template_ids(format_name)
        self[key] = ids
        return ids


@contextlib.contextmanager
def packaged_template_context() -> Iterator[Context]:
    """Context with packaged template IDs served from the cross-worker disk cache."""
    context = Context()
    with_cache = revisions.template_id_cache()
    context.run(with_cache.__enter__)
    cache_map = cast(dict[_TemplateIdKey, frozenset[str]], _PackagedTemplateIdDict())
    token = context.run(revisions._TEMPLATE_ID_CACHE.set, cache_map)
    try:
        yield context
    finally:
        context.run(revisions._TEMPLATE_ID_CACHE.reset, token)
        context.run(with_cache.__exit__, None, None, None)


@cache
def chm13_site_map_cache_dir() -> Path:
    """Versioned directory for production's atomic CHM13 site-map binary cache."""
    manifest_sha = (
        Path(chm13.__file__).resolve().parents[2]
        / "assets/microarray/chm13/v2/manifest.json.sha256"
    )
    paths = (
        Path(__file__),
        _REPO_ROOT / "pixi.lock",
        Path(chm13.__file__),
        Path(site_map.__file__),
        Path(site_map_cache.__file__),
        manifest_sha,
    )
    hasher = hashlib.sha256()
    for path in paths:
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return _CACHE_ROOT / "chm13-site-map" / hasher.hexdigest()


def cached_packaged_raw_export(
    template: str,
    header: tuple[str, ...],
    *,
    shift: int = 0,
    ancestry_alleles: bool = False,
    filename: str = "export.txt",
) -> Path:
    """Build and cache a synthetic raw export generated from a packaged template."""
    packaged_root = Path(_PACKAGED_ROOT).resolve()
    body = next((packaged_root / "body").glob(f"{template}.*.gz"))
    corrections = _corrections_path(packaged_root)
    tracked = [body, *delta_bases(str(body)), corrections]
    hasher = hashlib.sha256()
    hasher.update(_template_code_identity())
    hasher.update(
        repr((template, header, shift, ancestry_alleles, filename)).encode("utf-8")
    )
    hasher.update(b"\0")
    for path in tracked:
        resolved = Path(path).resolve()
        hasher.update(str(resolved.relative_to(packaged_root)).encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(
            resolved.read_bytes() if resolved == corrections else _file_sha256(resolved)
        )
    digest = hasher.hexdigest()

    def build(staging: Path) -> None:
        rows = template_rows(template, str(body))
        if ancestry_alleles:
            text = "".join(f"{line}\n" for line in header) + "".join(
                f"{m}\t{c}\t{int(p.strip()) + shift}\t0\t0\n" for m, c, p in rows
            )
        else:
            lines = [*header, "# rsid\tchromosome\tposition\tgenotype"]
            lines.extend(f"{m}\t{c}\t{int(p.strip()) + shift}\tAG" for m, c, p in rows)
            text = "\n".join(lines) + "\n"
        (staging / filename).write_text(text, encoding="utf-8")

    root = _atomic_cache_dir("microarray-raw-exports", digest, (filename,), build)
    return root / filename


_PACKAGED_TEMPLATES_KEY = pytest.StashKey[Context]()


def release_packaged_template_materializations(session: pytest.Session) -> None:
    """Drop finished modules' Python ID sets, retaining session-owned mapped IDs."""
    context = session.stash.get(_PACKAGED_TEMPLATES_KEY, None)
    if context is None:
        return
    cache_map = context.get(revisions._TEMPLATE_ID_CACHE)
    if cache_map is not None:
        for ids in cache_map.values():
            if isinstance(ids, _FastIdSet):
                ids._items = None


@pytest.fixture(scope="session")
def packaged_templates(request: pytest.FixtureRequest) -> Context:
    """Reuse one packaged microarray template ID context across modules per worker."""
    session = request.session
    context = session.stash.get(_PACKAGED_TEMPLATES_KEY, None)
    if context is None:
        stack = contextlib.ExitStack()
        context = stack.enter_context(packaged_template_context())
        session.stash[_PACKAGED_TEMPLATES_KEY] = context
        session.addfinalizer(stack.close)
    return context
