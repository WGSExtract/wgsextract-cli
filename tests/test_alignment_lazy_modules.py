"""PEP 810 declarations for heavy imports used only when a command runs.

The locked Python predates PEP 810. Check its forward-compatible declaration
contract here; command tests cover the unchanged eager behavior.
"""

from __future__ import annotations

import ast
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("helper", "backend"),
    [
        (
            "src/wgsextract_cli/commands/alignment/short_reads.py",
            "wgsextract_cli.core.bwa_mem2",
        ),
        (
            "src/wgsextract_cli/commands/alignment/short_reads.py",
            "wgsextract_cli.core.dense_suffix_array",
        ),
        (
            "src/wgsextract_cli/commands/alignment/preparation.py",
            "wgsextract_cli.core.bwa_mem2",
        ),
        (
            "src/wgsextract_cli/commands/alignment/preparation.py",
            "wgsextract_cli.core.dense_suffix_array",
        ),
        (
            "src/wgsextract_cli/commands/alignment/reads.py",
            "wgsextract_cli.core.ultima",
        ),
        (
            "src/wgsextract_cli/commands/alignment/read_groups.py",
            "wgsextract_cli.core.ultima",
        ),
        (
            "src/wgsextract_cli/commands/alignment/backends.py",
            "wgsextract_cli.core.ultima",
        ),
        ("src/wgsextract_cli/commands/reads/align.py", "wgsextract_cli.core.bwa_mem2"),
        (
            "src/wgsextract_cli/commands/reads/align.py",
            "wgsextract_cli.core.dense_suffix_array",
        ),
        ("src/wgsextract_cli/commands/reads/align.py", "wgsextract_cli.core.ultima"),
    ],
)
def test_heavy_import_has_pep810_declaration(helper: str, backend: str) -> None:
    tree = ast.parse((ROOT / helper).read_text(encoding="utf-8"))
    lazy_modules: set[str] = set()
    imports: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__lazy_modules__"
            for target in statement.targets
        ):
            lazy_modules = set(ast.literal_eval(statement.value))
        elif isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.name == backend:
                    assert backend in lazy_modules, (
                        f"{helper}: declare {backend} lazy before importing it"
                    )
                    imports.add(alias.name)
        elif isinstance(statement, ast.ImportFrom) and statement.module == backend:
            assert backend in lazy_modules
            imports.add(backend)
    # PEP 810 matches the import statement's module, not a from-list member.
    assert backend in imports, f"{helper}: use an explicit {backend} import"


HEAVY = {"numpy", "psutil", "sqlite3"}


def _evaluated_on_import(node: ast.AST) -> Iterator[ast.AST]:
    """Nodes evaluated when the module loads, under postponed annotations."""
    yield node
    if isinstance(node, (ast.TypeAlias, ast.Lambda)):
        return
    children: list[ast.AST] = list(ast.iter_child_nodes(node))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        defaults = (*node.args.defaults, *node.args.kw_defaults)
        children = [*node.decorator_list, *(d for d in defaults if d is not None)]
    elif isinstance(node, ast.If) and ast.unparse(node.test) in {
        "TYPE_CHECKING",
        "typing.TYPE_CHECKING",
    }:
        children = list(node.orelse)
    for child in children:
        yield from _evaluated_on_import(child)


def _heavy_import_problems(source: str) -> list[str]:
    # Python normalizes identifiers before matching them in the AST. A top-level
    # import of one of these modules requires its normalized name in the source.
    names_in_source = (
        source if source.isascii() else unicodedata.normalize("NFKC", source)
    )
    if not any(module in names_in_source for module in HEAVY):
        return []
    tree = ast.parse(source)
    lazy_modules: set[str] = set()
    names: set[str] = set()
    problems: list[str] = []
    for statement in _evaluated_on_import(tree):
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__lazy_modules__"
            for target in statement.targets
        ):
            lazy_modules = set(ast.literal_eval(statement.value))
            continue
        imported: list[tuple[str, str]] = []
        if isinstance(statement, ast.Import):
            imported = [
                (alias.name, alias.asname or alias.name.partition(".")[0])
                for alias in statement.names
            ]
        elif isinstance(statement, ast.ImportFrom) and statement.level == 0:
            imported = [
                (statement.module or "", alias.asname or alias.name)
                for alias in statement.names
            ]
        for module, name in imported:
            if module.partition(".")[0] in HEAVY:
                names.add(name)
                if module not in lazy_modules:
                    problems.append(f"line {statement.lineno}: declare {module} lazy")
        # A dataclass field's annotation also counts: Python 3.15 resolves it.
        if isinstance(statement, ast.Name) and statement.id in names:
            problems.append(
                f"line {statement.lineno}: {statement.id} is used while the module loads"
            )
    return problems


def test_heavy_imports_stay_lazy_throughout_the_package() -> None:
    package = ROOT / "src" / "wgsextract_cli"
    problems = {
        path.relative_to(ROOT).as_posix(): found
        for path in sorted(package.rglob("*.py"))
        if (found := _heavy_import_problems(path.read_text(encoding="utf-8")))
    }
    assert not problems


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("def f(x: np.ndarray) -> np.ndarray:\n    return np.sort(x)", []),
        ("type Array = np.ndarray\nclass C:\n    x: Array", []),
        ("X = np.zeros(1)", ["line 3: np is used while the module loads"]),
        ("class C:\n    x: np.ndarray", ["line 4: np is used while the module loads"]),
        ("def f(x=np.nan): ...", ["line 3: np is used while the module loads"]),
        (
            "try:\n    import psutil as process\nexcept ImportError:\n    pass\nprocess.virtual_memory()",
            [
                "line 4: declare psutil lazy",
                "line 7: process is used while the module loads",
            ],
        ),
        ("if TYPE_CHECKING:\n    import psutil as process", []),
        ("def f():\n    import psutil as process", []),
    ],
)
def test_lazy_import_check_finds_uses_that_load_the_module(
    body: str, expected: list[str]
) -> None:
    source = f'__lazy_modules__ = ["numpy"]\nimport numpy as np\n{body}\n'
    assert _heavy_import_problems(source) == expected


def test_lazy_import_check_finds_normalized_names() -> None:
    assert _heavy_import_problems("import ｎｕｍｐｙ as np\n") == [
        "line 1: declare numpy lazy"
    ]
