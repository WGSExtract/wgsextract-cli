"""Finished test modules must not fill a long-lived pytest worker (#2977)."""

from __future__ import annotations

import functools
import tempfile
from importlib import import_module
from pathlib import Path
from types import ModuleType

import pytest

from tests.test_ci_scheduling import _clear_outer_xdist_env
from tests.test_ci_scheduling import (
    _repo_on_subprocess_path as _repo_on_subprocess_path,
)

pytest_plugins = ("pytester",)


def test_a_finished_module_gives_back_its_own_caches_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import process_memory

    @functools.cache
    def own(value: int) -> bytes:
        return bytes(value)

    @functools.cache
    def imported(value: int) -> bytes:
        return bytes(value)

    monkeypatch.setattr(process_memory, "_MODULE_CACHES", {})
    module = ModuleType("tests.test_finished")
    own.__module__ = module.__name__
    imported.__module__ = "tests.shared_helper"
    records = process_memory.module_cache(module.__name__)
    shared = process_memory.module_cache("tests.shared_helper")
    vars(module).update(
        own=own, imported=imported, _RECORDS_CACHE=records, _SHARED_CACHE=shared
    )
    own(1)
    imported(1)
    records["row"] = shared["row"] = b"x"

    process_memory.release_module_caches(module)

    assert own.cache_info().currsize == 0
    assert imported.cache_info().currsize == 1
    assert (records, shared) == ({}, {"row": b"x"})


@pytest.mark.parametrize(
    ("module", "name", "owner"),
    [
        ("test_realign_resume", "_TOOL_VERSION_CACHE", "tool_version_cache._CACHE"),
        ("test_realign", "_OLD_ALIGNMENT_CACHE", "alignment_test_helpers"),
    ],
)
def test_2977_a_finished_module_keeps_a_dictionary_it_imported(
    module: str, name: str, owner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.process_memory import release_module_caches

    helper, _, attribute = owner.partition(".")
    shared = getattr(import_module(f"tests.{helper}"), attribute or name)
    finished = import_module(f"tests.{module}")
    assert getattr(finished, name) is shared
    monkeypatch.setitem(shared, "probe", "kept for the other modules")

    release_module_caches(finished)

    assert shared.get("probe") == "kept for the other modules"


def test_a_finished_module_gives_back_large_product_data() -> None:
    from tests.process_memory import release_product_data
    from wgsextract_cli.core import panel

    panel.load_annotations("hg38")
    release_product_data()
    assert panel.load_annotations.cache_info().currsize == 0


def test_a_worker_does_not_keep_reports(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    # Outside the checkout, whose own pytest settings would put `tests` on the path.
    with (
        tempfile.TemporaryDirectory(prefix="wgse-reports-") as outside,
        monkeypatch.context() as inside,
    ):
        inside.chdir(outside)
        Path("pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        Path("conftest.py").write_text(
            "from tests.conftest import _drop_worker_reports\n"
            "def pytest_sessionstart(session):\n"
            "    if hasattr(session.config, 'workerinput'):\n"
            "        _drop_worker_reports(session.config)\n",
            encoding="utf-8",
        )
        Path("test_reports.py").write_text(
            "def test_first():\n"
            "    print('captured output')\n"
            "def test_second(request):\n"
            "    plugins = request.config.pluginmanager\n"
            "    assert not plugins.get_plugin('terminalreporter').stats.get('passed')\n",
            encoding="utf-8",
        )
        result = pytester.runpytest_subprocess("-p", "xdist", "-n", "1")
    assert result.ret == 0, result.stderr.str()
    result.assert_outcomes(passed=2)
