"""Guard that packaged schema loaders and data assets keep declared readers."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from scripts.ci_test_dependencies import PACKAGED_ASSET_READERS

REPOSITORY_GUARD = True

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


def _docstring_constants(tree: ast.Module) -> set[ast.AST]:
    docs: set[ast.AST] = set()
    for node in ast.walk(tree):
        if (
            isinstance(
                node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            docs.add(node.body[0].value)
    return docs


def test_2292_packaged_asset_readers_stay_declared() -> None:
    """Every Python reference to a mapped packaged data asset must stay declared."""
    patterns: dict[str, tuple[re.Pattern[str], set[str]]] = {}
    for asset_path, declared in PACKAGED_ASSET_READERS.items():
        assert (ROOT / asset_path).is_file(), f"missing asset: {asset_path}"
        for reader in declared:
            assert (ROOT / reader).is_file(), f"missing declared reader: {reader}"
        basename = Path(asset_path).name
        patterns[asset_path] = (
            re.compile(rf"(?:^|[/\\]){re.escape(basename)}$"),
            set(declared),
        )
    undisclosed: dict[str, set[str]] = {}
    for path in (*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel == "scripts/ci_test_dependencies.py":
            continue
        text = path.read_text(encoding="utf-8")
        relevant = [
            (asset_path, regex, declared)
            for asset_path, (regex, declared) in patterns.items()
            if rel not in declared
        ]
        if not relevant:
            continue
        tree = ast.parse(text)
        docs = _docstring_constants(tree)
        literals = [
            node.value
            for node in ast.walk(tree)
            if node not in docs
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
        ]
        for asset_path, regex, _ in relevant:
            if any(regex.search(lit) for lit in literals):
                undisclosed.setdefault(asset_path, set()).add(rel)
    assert not undisclosed, (
        "Add new packaged asset readers to PACKAGED_ASSET_READERS in "
        f"scripts/ci_test_dependencies.py: {undisclosed}"
    )


def test_packaged_asset_guard_reads_implicitly_concatenated_literals(
    tmp_path, monkeypatch
):
    import pytest

    import tests.test_load_schema_guard as guard

    (tmp_path / "src").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "seed_genomes.csv").touch()
    (tmp_path / "src" / "reader.py").write_text('ASSET = "seed_" "genomes.csv"\n')
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    monkeypatch.setattr(guard, "PACKAGED_ASSET_READERS", {"data/seed_genomes.csv": []})
    with pytest.raises(AssertionError, match="src/reader.py"):
        guard.test_2292_packaged_asset_readers_stay_declared()
