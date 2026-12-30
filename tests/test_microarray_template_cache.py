"""Session-owned mapped IDs must not retain finished modules' Python sets."""

from __future__ import annotations

import pytest

from tests.test_ci_scheduling import _clear_outer_xdist_env
from tests.test_ci_scheduling import (
    _repo_on_subprocess_path as _repo_on_subprocess_path,
)

pytest_plugins = ("pytester",)


def test_2977_module_cleanup_releases_materialized_ids_but_reuses_maps(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    pytester.makeini("[pytest]\naddopts = --disable-plugin-autoload")
    pytester.makeconftest(
        "from tests.conftest import _release_module_caches\n"
        "from tests.microarray_template_cache import packaged_templates\n"
    )
    pytester.makepyfile(
        ownership="""
import weakref
from tests.microarray_template_cache import _PACKAGED_TEMPLATES_KEY
from wgsextract_cli.core.microarray import revisions

state = {}
key = ("synthetic", ())
expected = frozenset({"rs1", "rs2", "rs3"})

def cache_for(context, request):
    assert request.session.stash[_PACKAGED_TEMPLATES_KEY] is context
    return context.get(revisions._TEMPLATE_ID_CACHE)

def exercise(ids):
    assert len(ids) == 3
    assert "rs2" in ids
    assert "missing" not in ids
    assert ids & frozenset({"rs2", "missing"}) == {"rs2"}
    assert frozenset({"rs1"}) & ids == {"rs1"}
    assert set(ids | frozenset({"extra"})) == expected | {"extra"}
    assert frozenset(ids) == expected
    return weakref.ref(ids._items)
""",
        test_first="""
import mmap
import ownership
from tests.microarray_template_cache import _FastIdSet

def test_materialize(packaged_templates, request, tmp_path):
    path = tmp_path / "ids.txt"
    path.write_bytes(b"\\nrs1\\nrs2\\nrs3\\n")
    with path.open("rb") as handle:
        buf = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    cache = ownership.cache_for(packaged_templates, request)
    ids = _FastIdSet(buf, 3)
    cache[ownership.key] = ids
    cache[("unmaterialized", ())] = _FastIdSet(b"\\nrs4\\n", 1)
    cache[("ordinary", ())] = ownership.expected
    ownership.state.update(context=packaged_templates, cache=cache, ids=ids, buf=buf)
    ownership.state["items"] = ownership.exercise(ids)
    assert ownership.state["items"]() is not None

def test_reuse_within_module(packaged_templates, request):
    cache = ownership.cache_for(packaged_templates, request)
    assert cache is ownership.state["cache"]
    ids = cache[ownership.key]
    assert ids._items is ownership.state["items"]()
    assert ownership.exercise(ids)() is ownership.state["items"]()
""",
        test_second="""
import ownership

def test_previous_module_released_only_materialization(packaged_templates, request):
    cache = ownership.cache_for(packaged_templates, request)
    assert packaged_templates is ownership.state["context"]
    assert cache is ownership.state["cache"]
    ids = cache[ownership.key]
    assert ids is ownership.state["ids"]
    assert ownership.state["items"]() is None, "finished module still owns ID set"
    assert ids._items is None
    assert ids._buf is ownership.state["buf"]
    assert not ids._buf.closed
    assert cache[("unmaterialized", ())]._items is None
    assert cache[("ordinary", ())] is ownership.expected
    assert len(ids) == 3
    assert "rs2" in ids
    assert ids & frozenset({"rs1", "missing"}) == {"rs1"}
    assert ids._items is None
    assert ownership.exercise(ids)() is ids._items
""",
    )
    result = pytester.runpytest_subprocess("test_first.py", "test_second.py")
    result.assert_outcomes(passed=3)
