"""Guard that packaged schema loaders are called only by tests."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_2292_only_tests_call_packaged_schema_loaders() -> None:
    """Schema JSON selects load_schema() callers among tests only."""
    callers = set()
    for path in (*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if text.isascii() and "load_schema" not in text:
            continue
        tree = ast.parse(text)
        if any(
            isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", None))
            == "load_schema"
            for node in ast.walk(tree)
        ):
            callers.add(path.relative_to(ROOT).as_posix())
    assert not callers
