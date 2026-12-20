"""Path contracts for the shared run-scoped fixture cache."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache


@pytest.mark.parametrize("worker", [None, "gw0", "gw1"])
def test_shared_basetemp_cache_uses_run_root(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    worker: str | None,
) -> None:
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)

    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp if worker is None else basetemp.parent
    cache = shared_basetemp_cache(tmp_path_factory, "path-contract")

    assert cache == root / ".wgse-path-contract-cache"
    assert not cache.exists()


def test_shared_basetemp_cache_separates_namespaces(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    first: Path = shared_basetemp_cache(tmp_path_factory, "first")
    second = shared_basetemp_cache(tmp_path_factory, "second")
    assert first.parent == second.parent
    assert first != second
