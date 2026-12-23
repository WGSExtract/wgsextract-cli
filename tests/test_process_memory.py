"""Finished test modules must not fill a long-lived pytest worker (#2977)."""

from __future__ import annotations

import functools
from types import ModuleType

import pytest

pytest_plugins = ("pytester",)


def test_a_finished_module_gives_back_its_own_caches_only() -> None:
    from tests.process_memory import release_module_caches

    @functools.cache
    def own(value: int) -> bytes:
        return bytes(value)

    @functools.cache
    def imported(value: int) -> bytes:
        return bytes(value)

    module = ModuleType("tests.test_finished")
    own.__module__ = module.__name__
    imported.__module__ = "tests.shared_helper"
    records: dict[str, bytes] = {"row": b"x"}
    settings = {"kept": True}
    vars(module).update(
        own=own, imported=imported, _RECORDS_CACHE=records, SETTINGS=settings
    )
    own(1)
    imported(1)

    release_module_caches(module)

    assert own.cache_info().currsize == 0
    assert imported.cache_info().currsize == 1
    assert (records, settings) == ({}, {"kept": True})


def test_a_finished_module_gives_back_large_product_data() -> None:
    from tests.process_memory import release_product_data
    from wgsextract_cli.core import panel

    panel.load_annotations("hg38")
    release_product_data()
    assert panel.load_annotations.cache_info().currsize == 0


def test_a_worker_does_not_keep_reports(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("WORKER", "WORKER_COUNT", "AUTO_NUM_WORKERS"):
        monkeypatch.delenv(f"PYTEST_XDIST_{name}", raising=False)
    pytester.makeconftest(
        "from tests.conftest import _drop_worker_reports\n"
        "def pytest_sessionstart(session):\n"
        "    if hasattr(session.config, 'workerinput'):\n"
        "        _drop_worker_reports(session.config)\n"
    )
    pytester.makepyfile(
        "def test_first():\n"
        "    print('captured output')\n"
        "def test_second(request):\n"
        "    reporter = request.config.pluginmanager.get_plugin('terminalreporter')\n"
        "    assert not reporter.stats.get('passed')\n"
    )
    result = pytester.runpytest_subprocess("-p", "xdist", "-n", "1")
    result.assert_outcomes(passed=2)
