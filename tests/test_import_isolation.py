"""Fakes don't outlive a test file in the product modules it imported."""

import sys
from pathlib import Path
from pkgutil import resolve_name
from types import ModuleType

import pytest

from tests.import_isolation import rebind_captured_imports


def test_2825_modules_imported_under_a_fake_get_the_real_name_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = ModuleType("wgsextract_cli.probe_2825")
    package.__path__ = [str(tmp_path)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    for name, text in {
        "source": "def lookup():\n    return 'real'\n",
        "direct": "from .source import lookup\n",
        "chained": "from wgsextract_cli.probe_2825.direct import lookup as find\n",
        "wrapper": "from .source import lookup\nlookup = [lookup]\n",
    }.items():
        (tmp_path / f"{name}.py").write_text(text, encoding="utf-8")
        monkeypatch.delitem(sys.modules, f"{package.__name__}.{name}", raising=False)

    def load(name: str) -> ModuleType:
        module = resolve_name(f"{package.__name__}.{name}")
        assert isinstance(module, ModuleType)
        return module

    source = load("source")
    before = frozenset(sys.modules)
    try:
        with pytest.MonkeyPatch.context() as fakes:
            fakes.setattr(source, "lookup", lambda: "fake")
            chained, direct, wrapper = load("chained"), load("direct"), load("wrapper")
        assert direct.lookup() == chained.find() == "fake"
        own = wrapper.lookup

        assert sorted(rebind_captured_imports(before)) == [
            f"{package.__name__}.chained.find",
            f"{package.__name__}.direct.lookup",
        ]
        assert direct.lookup() == chained.find() == "real"
        assert wrapper.lookup is own
        assert rebind_captured_imports(before) == []
    finally:
        for name in ("source", "direct", "chained", "wrapper"):
            sys.modules.pop(f"{package.__name__}.{name}", None)
