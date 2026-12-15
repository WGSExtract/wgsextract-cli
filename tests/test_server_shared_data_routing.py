"""Affected-test routing contracts for the server shared-data worker guard."""

from __future__ import annotations

import json
import os

import pytest

from scripts.ci_scan_cache import _exclusive
from scripts.ci_select_tests import select_tests

_GUARD_PATH = "tests/test_server_shared_data.py"
_CONSUMER_PATHS = (
    "tests/test_server_jobs.py",
    "tests/test_server_jobs_output_locks.py",
    "tests/test_server_lifecycle.py",
    "tests/test_server_mcp.py",
)
_ALL_PATHS = (_GUARD_PATH, *_CONSUMER_PATHS)


@pytest.fixture(scope="module")
def _routing_selections(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, list[str] | str]:
    """Compute the real routing selections once per pytest session across workers."""
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    cache_dir = root / ".wgse-server-shared-data-routing-cache"
    cache_file = cache_dir / "selections.json"
    if cache_file.is_file():
        return json.loads(cache_file.read_text(encoding="utf-8"))
    with _exclusive(cache_dir / "selections.lock"):
        if cache_file.is_file():
            return json.loads(cache_file.read_text(encoding="utf-8"))
        selections = {path: select_tests([path]) for path in _ALL_PATHS}
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f"selections.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(selections), encoding="utf-8")
        os.replace(tmp, cache_file)
        return selections


def test_826_scheduler_guard_changes_select_consumer_routing_checks(
    _routing_selections: dict[str, list[str] | str],
) -> None:
    selected = _routing_selections[_GUARD_PATH]
    assert selected == "all" or "tests/test_server_shared_data_routing.py" in selected


@pytest.mark.parametrize("path", _CONSUMER_PATHS)
def test_826_server_fixture_consumers_select_the_shared_data_scheduler_guard(
    _routing_selections: dict[str, list[str] | str],
    path: str,
) -> None:
    selected = _routing_selections[path]
    assert selected == "all" or "tests/test_server_shared_data.py" in selected
