"""Pinned downloads keep their cache and offline contracts across script entry points."""

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.build_panel_annotations import fetch as fetch_panel
from scripts.build_report_exons import fetch as fetch_exons

CI_POLICY = True


@pytest.mark.parametrize("fetch", [fetch_panel, fetch_exons])
def test_1778_pinned_download_checks_new_and_cached_bytes(
    tmp_path: Path, fetch: Callable[[str, str, Path], Path]
) -> None:
    source = tmp_path / "source.gz"
    payload = b"A" * (1 << 20) + b"last block"
    source.write_bytes(payload)
    pin = hashlib.sha256(payload).hexdigest()
    cache = tmp_path / "cache"
    cache.mkdir()

    cached = fetch(source.as_uri(), pin, cache)
    assert cached.read_bytes() == payload
    cached.write_bytes(b"corrupt")
    with pytest.raises(SystemExit, match=f"expected {pin}"):
        fetch(source.as_uri(), pin, cache)
    assert cached.read_bytes() == b"corrupt"


@pytest.mark.parametrize("fetch", [fetch_panel, fetch_exons])
def test_1778_pinned_download_rejects_bad_new_bytes(
    tmp_path: Path, fetch: Callable[[str, str, Path], Path]
) -> None:
    source = tmp_path / "source.gz"
    source.write_bytes(b"not the pinned file")
    cache = tmp_path / "cache"
    cache.mkdir()
    pin = hashlib.sha256(b"pinned file").hexdigest()

    with pytest.raises(SystemExit, match=f"expected {pin}"):
        fetch(source.as_uri(), pin, cache)


def test_1778_report_exons_download_requires_opt_in_on_cache_miss(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.gz"
    payload = b"pinned file"
    source.write_bytes(payload)
    cache = tmp_path / "cache"
    cache.mkdir()
    pin = hashlib.sha256(payload).hexdigest()

    with pytest.raises(SystemExit, match="--download"):
        fetch_exons(source.as_uri(), pin, cache, download=False)
    assert not list(cache.iterdir())
    cached = fetch_exons(source.as_uri(), pin, cache, download=True)
    source.unlink()
    assert fetch_exons(source.as_uri(), pin, cache, download=False) == cached


def test_3155_bad_download_does_not_poison_cache(tmp_path):
    from scripts.maintainer_files import fetch_pinned

    source = tmp_path / "source"
    source.write_bytes(b"bad")
    cache = tmp_path / "cache"
    cache.mkdir()
    pin = hashlib.sha256(b"good").hexdigest()
    with pytest.raises(SystemExit, match="sha256"):
        fetch_pinned(source.as_uri(), pin, cache)
    assert not (cache / source.name).exists()
    source.write_bytes(b"good")
    assert fetch_pinned(source.as_uri(), pin, cache).read_bytes() == b"good"


def test_3155_download_has_explicit_timeout(tmp_path, monkeypatch):
    from scripts import maintainer_files

    source = tmp_path / "source"
    source.write_bytes(b"good")
    cache = tmp_path / "cache"
    cache.mkdir()
    original = maintainer_files.urllib.request.urlopen
    timeouts = []

    def open_url(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return original(*args, **kwargs)

    monkeypatch.setattr(maintainer_files.urllib.request, "urlopen", open_url)
    maintainer_files.fetch_pinned(
        source.as_uri(), hashlib.sha256(b"good").hexdigest(), cache
    )
    assert timeouts and all(
        isinstance(t, (int, float)) and 0 < t < 3600 for t in timeouts
    )
