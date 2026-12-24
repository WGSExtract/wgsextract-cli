"""Test selection from module-level dependencies in the bugfix check (#3047)."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci_bugfix_test_graph import (
    narrowed_targets,
    shared_fixtures,
    top_level_imports,
    without_imports,
)

CI_POLICY = True

PATH = "tests/test_sample.py"
MODULE = """\
import pytest
from demo import first, second

LIMIT = 1

class Base:
    size = LIMIT

@pytest.fixture
def value():
    return 2

@pytest.fixture
def doubled(value):
    return value * 2

def test_limit():
    assert first() == LIMIT

def test_doubled(doubled):
    assert doubled

@pytest.mark.usefixtures("value")
def test_marked():
    assert second()

class TestGroup(Base):
    def test_size(self):
        assert self.size

    def test_other(self):
        assert first()

class TestPlain:
    def test_value(self, value):
        assert value

    def test_plain(self):
        assert second()
"""


def _narrow(old: str, new: str) -> list[str] | None:
    before_lines, after = MODULE.splitlines(), MODULE.replace(old, new)
    assert after != MODULE
    after_lines = after.splitlines()
    return narrowed_targets(
        PATH,
        MODULE,
        after,
        {n for n, line in enumerate(before_lines, 1) if line not in after_lines},
        {n for n, line in enumerate(after_lines, 1) if line not in before_lines},
    )


@pytest.mark.parametrize(
    ("old", "new", "tests"),
    [
        ("LIMIT = 1", "LIMIT = 3", ["test_limit", "TestGroup"]),
        (
            "    return 2\n",
            "    return 4\n",
            ["test_doubled", "test_marked", "TestPlain::test_value"],
        ),
        ("return value * 2", "return value * 3", ["test_doubled"]),
        # A removed definition whose name an import now supplies.
        (
            "from demo import first, second\n\nLIMIT = 1\n",
            "from demo import LIMIT, first, second\n",
            ["test_limit", "TestGroup"],
        ),
    ],
)
def test_3047_changed_name_selects_the_tests_that_use_it(
    old: str, new: str, tests: list[str]
) -> None:
    assert _narrow(old, new) == [f"{PATH}::{test}" for test in tests]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("@pytest.fixture\ndef value", "@pytest.fixture(autouse=True)\ndef value"),
        ("@pytest.fixture\ndef value", "@pytest.fixture(name='v')\ndef value"),
        ("@pytest.fixture\ndef value", "@register\ndef value"),
        ("LIMIT = 1", "LIMIT = 1\npytestmark = pytest.mark.slow"),
        ("LIMIT = 1", "LIMIT = 1\nfirst.limit = 2"),
        ("LIMIT = 1", "LIMIT = 1\nif first():\n    LIMIT = 2"),
        ("LIMIT = 1", "LIMIT = 1\nUNUSED = 2"),
        ("LIMIT = 1", "LIMIT = 1\ndef pytest_runtest_setup(item):\n    pass"),
    ],
)
def test_3047_change_that_can_affect_any_test_keeps_the_whole_module(
    old: str, new: str
) -> None:
    assert _narrow(old, new) is None


def test_3047_changed_name_used_by_an_autouse_fixture_keeps_the_whole_module() -> None:
    before = (
        "import pytest\n\nSIZE = 1\n\n"
        "@pytest.fixture(autouse=True)\ndef setup():\n    return SIZE\n\n"
        "def test_size():\n    assert SIZE\n\n"
        "def test_other():\n    assert True\n"
    )
    after = before.replace("SIZE = 1", "SIZE = 2")
    assert narrowed_targets(PATH, before, after, {3}, {3}) is None


@pytest.mark.parametrize(
    "hidden_user",
    [
        "def test_hidden(request):\n    assert request.module.SIZE\n",
        "def test_hidden(request):\n    assert request.getfixturevalue('si' + 'ze')\n",
        "@pytest.fixture\ndef read(request):\n    return request.module.SIZE\n\n"
        "def test_hidden(read):\n    assert read\n",
        "def test_hidden():\n    name = 'SI' + 'ZE'\n"
        "    assert getattr(sys.modules[__name__], name)\n",
        "def test_hidden():\n    assert globals()['SI' + 'ZE']\n",
        "def test_hidden():\n    import tests.test_sample as own\n    assert own.SIZE\n",
        "def test_hidden():\n    assert 'SIZE' in Path(__file__).read_text()\n",
        "def test_hidden(fixture_from_nowhere):\n    assert fixture_from_nowhere\n",
    ],
)
def test_3047_hidden_user_beside_a_visible_one_keeps_the_whole_module(
    hidden_user: str,
) -> None:
    before = (
        "import sys\nfrom pathlib import Path\nimport pytest\n\nSIZE = 1\n\n"
        "def test_visible():\n    assert SIZE\n\n"
        "def test_other():\n    assert True\n\n" + hidden_user
    )
    after = before.replace("SIZE = 1", "SIZE = 2")
    assert narrowed_targets(PATH, before, after, {5}, {5}) is None


def test_3047_changed_test_or_fixture_override_selects_its_dependents(
    tmp_path: Path,
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef size():\n    return 1\n\n"
        "@pytest.fixture\ndef box(size):\n    return [size]\n",
        encoding="utf-8",
    )
    before = (
        "import pytest\n\n"
        "@pytest.fixture\ndef size():\n    return 2\n\n"
        "def test_box(box):\n    assert box\n\n"
        "def test_part():\n    assert 1\n\n"
        "def test_all():\n    test_part()\n\n"
        "def test_other():\n    assert True\n"
    )
    shared = shared_fixtures(tmp_path, PATH, before)

    fixture = before.replace("return 2", "return 3")
    case = before.replace("assert 1", "assert 2")

    assert narrowed_targets(PATH, before, fixture, {5}, {5}, shared) == [
        f"{PATH}::test_box"
    ]
    assert narrowed_targets(PATH, before, case, {11}, {11}, shared) == [
        f"{PATH}::test_part",
        f"{PATH}::test_all",
    ]


def test_3047_without_imports_keeps_lines_and_module_side_effects() -> None:
    source = (
        "import json, demo.gone\n"
        "from demo import (\n    kept,\n    gone as alias,\n)  # comment\n"
        "from demo.calc import gone\n"
        "from demo.absent import other\n"
        "\nVALUE = kept\n"
    )
    missing = [
        item
        for item in top_level_imports(source)
        if "gone" in (item.module.rpartition(".")[2], item.name)
        or item.module == "demo.absent"
    ]

    replaced = without_imports(source, missing, {"demo", "demo.calc"})

    assert replaced.splitlines() == [
        "import json",
        "from demo import kept",
        "",
        "",
        "",
        "import demo.calc as _bugfix_import_6",
        "pass",
        "",
        "VALUE = kept",
    ]
