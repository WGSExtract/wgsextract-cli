"""Replay relative imports against colliding absolute modules."""

import pytest

from scripts.ci_select_tests import select_tests
from scripts.ci_test_dependencies import test_inputs as scan_inputs

CI_POLICY = True


@pytest.mark.parametrize(
    "statement",
    ["from .helper import value", "from . import helper", "from ..helper import value"],
)
def test_relative_import_replay_has_no_misses(tmp_path, statement):
    reader = "tests/sub/test_reader.py" if ".." in statement else "tests/test_reader.py"
    files = {
        "helper.py": "value = 1",
        "tests/__init__.py": "",
        "tests/sub/__init__.py": "",
        "tests/helper.py": "value = 2",
        reader: statement + "\ndef test_value(): pass",
        "tests/test_absolute.py": "import helper\ndef test_value(): pass",
    }
    for path, text in files.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    inputs = scan_inputs(tmp_path)
    assert reader not in inputs.get("helper.py", ())
    assert reader in inputs["tests/helper.py"]
    for path, expected in [
        ("tests/helper.py", {reader}),
        ("helper.py", {"tests/test_absolute.py"}),
        (reader, {reader}),
    ]:
        selected = select_tests([path], repository=tmp_path)
        assert selected == "all" or expected <= set(selected), (path, selected)
