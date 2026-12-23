"""Which tests in a module depend on which module-level names (#3047).

The bugfix red->green check uses this for two questions, both answered from the
AST alone:

* which tests can a changed helper, fixture or constant affect, so that the
  replay needn't run the whole module;
* which tests don't touch a name that the parent can't import, so that they can
  still run there.

Anything the graph can't follow gives `None`, and callers keep the whole module
(or, for missing imports, no test at all).
"""

from __future__ import annotations

import ast
import copy
import re
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass

_WORD_RE = re.compile(r"\w+")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
# Decorators that only wrap the function they decorate. Any other decorator
# could register the function somewhere the graph can't see.
_LOCAL_DECORATORS = frozenset(
    {
        "pytest.fixture",
        "fixture",
        "contextmanager",
        "contextlib.contextmanager",
        "cache",
        "lru_cache",
        "functools.cache",
        "functools.lru_cache",
        "dataclass",
        "dataclasses.dataclass",
    }
)
_MODULE_HOOKS = frozenset(
    {"setup_module", "teardown_module", "setup_function", "teardown_function"}
    | {"setUpModule", "tearDownModule"}
)
_MODULE_SETTINGS = frozenset(
    {"pytestmark", "pytest_plugins", "collect_ignore", "collect_ignore_glob"}
    | {"__test__", "__all__"}
)
# Ways to reach a module-level name without writing it as a name.
_DYNAMIC_LOOKUPS = frozenset({"eval", "exec", "globals", "vars", "getsource", "reload"})


@dataclass(frozen=True)
class _Unit:
    node: ast.AST
    kind: str  # "test", "class", "def", "import" or "other"
    names: frozenset[str]
    target: str = ""


def node_lines(node: ast.stmt) -> set[int]:
    decorators = getattr(node, "decorator_list", ())
    start = min((node.lineno, *(d.lineno for d in decorators)))
    return set(range(start, (node.end_lineno or node.lineno) + 1))


def _docstrings(node: ast.AST) -> set[ast.AST]:
    return {
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Expr)
        and isinstance(child.value, ast.Constant)
        and isinstance(child.value.value, str)
    }


def references(nodes: Iterable[ast.AST], *, broad: bool = False) -> set[str]:
    """Return names used by `nodes`, including fixture arguments.

    `broad` adds attribute names and every word inside a string, so nothing that
    merely mentions a name is missed.
    """
    found: set[str] = set()
    for root in nodes:
        skipped = _docstrings(root)
        for node in ast.walk(root):
            if isinstance(node, ast.Name):
                found.add(node.id)
            elif isinstance(node, ast.arg):
                found.add(node.arg)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node in skipped:
                    continue
                if broad:
                    found.update(_WORD_RE.findall(node.value))
                else:
                    # usefixtures("name"), getfixturevalue("name") and
                    # parametrize("a, b") name fixtures in strings.
                    parts = [part.strip() for part in node.value.split(",")]
                    if all(part.isidentifier() for part in parts):
                        found.update(parts)
            elif broad and isinstance(node, ast.Attribute):
                found.add(node.attr)
            elif broad and isinstance(node, ast.alias):
                found.update(_WORD_RE.findall(node.name))
    return found


def _assigned_names(node: ast.stmt) -> frozenset[str] | None:
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    else:
        return None
    names: set[str] = set()
    while targets:
        target = targets.pop()
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            targets.extend(target.elts)
        else:
            return None
    return None if names & _MODULE_SETTINGS else frozenset(names)


def _is_local_definition(node: ast.stmt) -> bool:
    if not isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
        return False
    if node.name.startswith("pytest_") or node.name in _MODULE_HOOKS:
        return False
    if isinstance(node, ast.ClassDef) and any(
        isinstance(item, _FUNCTIONS) and item.name.startswith("test")
        for item in node.body
    ):
        return False
    for decorator in node.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        if ast.unparse(call.func if call else decorator) not in _LOCAL_DECORATORS:
            return False
        # An autouse fixture affects every test, and a renamed one is requested
        # by a name that doesn't appear in its definition.
        if call and any(k.arg in {"autouse", "name", None} for k in call.keywords):
            return False
    return True


def _import_names(node: ast.Import | ast.ImportFrom) -> frozenset[str]:
    return frozenset(a.asname or a.name.partition(".")[0] for a in node.names)


def _import_bindings(units: Iterable[_Unit]) -> set[tuple[str, str]]:
    """Return (bound name, what it's bound to) for every top-level import."""
    return {
        (
            alias.asname or alias.name.partition(".")[0],
            f"{getattr(unit.node, 'level', 0)}:{getattr(unit.node, 'module', '')}:{alias.name}",
        )
        for unit in units
        if isinstance(unit.node, (ast.Import, ast.ImportFrom))
        for alias in unit.node.names
    }


def _units(tree: ast.Module, rel_path: str) -> Iterator[_Unit]:
    for node in tree.body:
        if isinstance(node, _FUNCTIONS) and node.name.startswith("test"):
            yield _Unit(node, "test", frozenset(), f"{rel_path}::{node.name}")
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            target = f"{rel_path}::{node.name}"
            rest = copy.copy(node)
            rest.body = []
            for item in node.body:
                if isinstance(item, _FUNCTIONS) and item.name.startswith("test"):
                    yield _Unit(item, "test", frozenset(), f"{target}::{item.name}")
                else:
                    rest.body.append(item)
            # A subclass inherits tests, so a class is also a name others use.
            yield _Unit(rest, "class", frozenset({node.name}), target)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            star = any(alias.name == "*" for alias in node.names)
            yield _Unit(node, "other" if star else "import", _import_names(node))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        elif _is_local_definition(node):
            assert isinstance(node, (*_FUNCTIONS, ast.ClassDef))
            yield _Unit(node, "def", frozenset({node.name}))
        elif (names := _assigned_names(node)) is not None:
            yield _Unit(node, "def", names)
        else:
            yield _Unit(node, "other", frozenset())


def _affected(
    units: Collection[_Unit], changed: Collection[str], *, broad: bool
) -> tuple[set[str], set[str]] | None:
    """Return (test targets, module names) that depend on `changed`, or None."""
    uses = {unit: references([unit.node], broad=broad) for unit in units}
    names = set(changed)
    targets: set[str] = set()
    pending = [unit for unit in units if unit.kind != "import"]
    grew = True
    while grew:
        grew = False
        for unit in tuple(pending):
            if not uses[unit] & names:
                continue
            if unit.kind == "other":
                return None
            pending.remove(unit)
            names |= unit.names
            grew = grew or bool(unit.names)
            if unit.target:
                targets.add(unit.target)
    return targets, names


def _collapse(units: Iterable[_Unit], targets: Collection[str]) -> list[str]:
    """List `targets` in module order, without cases of an already listed class."""
    return [
        unit.target
        for unit in units
        if unit.target in targets and unit.target.rpartition("::")[0] not in targets
    ]


def narrowed_targets(
    rel_path: str,
    before: str,
    after: str,
    removed: Collection[int],
    added: Collection[int],
) -> list[str] | None:
    """Return the changed tests plus those that use a changed module-level name.

    `removed` and `added` are changed code lines in `before` and `after`. None
    means the whole module has to run, because the change affects every test or
    could affect any of them.
    """
    try:
        old_units = list(_units(ast.parse(before), rel_path))
        new_units = list(_units(ast.parse(after), rel_path))
    except SyntaxError:
        return None
    direct: set[str] = set()
    changed = {
        name for name, _ in _import_bindings(old_units) ^ _import_bindings(new_units)
    }
    needs_user: set[str] = set()
    for units, lines, is_head in (
        (old_units, set(removed), False),
        (new_units, set(added), True),
    ):
        for unit in units:
            assert isinstance(unit.node, ast.stmt)
            span = node_lines(unit.node)
            if unit.kind == "class":
                assert isinstance(unit.node, ast.ClassDef)
                for case in units:
                    if case.target.startswith(f"{unit.target}::"):
                        assert isinstance(case.node, ast.stmt)
                        span -= node_lines(case.node)
            if not span & lines:
                continue
            if unit.kind == "other":
                return None
            if unit.target:
                direct.add(unit.target)
            if unit.kind != "import":
                changed |= unit.names
            if is_head and unit.kind == "def":
                needs_user |= unit.names
    affected = _affected(new_units, changed, broad=False)
    if affected is None:
        return None
    # A changed name that no test appears to use is used in a way the graph
    # can't see.
    for name in needs_user:
        single = _affected(new_units, {name}, broad=False)
        if single is None or not single[0]:
            return None
    selected = _collapse(new_units, affected[0] | direct)
    every_test = _collapse(new_units, {u.target for u in new_units if u.target})
    return selected if selected and selected != every_test else None


@dataclass(frozen=True)
class ModuleImport:
    """One name bound by a top-level import of a test module."""

    line: int
    index: int
    module: str
    name: str  # empty for `import module`
    bound: str


def top_level_imports(source: str) -> list[ModuleImport]:
    """List absolute top-level imports. Relative and star imports aren't listed."""
    found: list[ModuleImport] = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            found += [
                ModuleImport(
                    node.lineno,
                    index,
                    alias.name,
                    "",
                    alias.asname or alias.name.partition(".")[0],
                )
                for index, alias in enumerate(node.names)
            ]
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and not node.level
            and node.module != "__future__"
        ):
            found += [
                ModuleImport(
                    node.lineno,
                    index,
                    node.module,
                    alias.name,
                    alias.asname or alias.name,
                )
                for index, alias in enumerate(node.names)
                if alias.name != "*"
            ]
    return found


def without_imports(
    source: str, missing: Collection[ModuleImport], importable: Collection[str]
) -> str:
    """Drop `missing` names from `source`, keeping every other line in place.

    A module in `importable` is still imported, so its side effects remain.
    """
    dropped = {(item.line, item.index) for item in missing}
    lines = source.splitlines(keepends=True)
    for node in reversed(ast.parse(source).body):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        kept = [
            alias
            for index, alias in enumerate(node.names)
            if (node.lineno, index) not in dropped
        ]
        if len(kept) == len(node.names):
            continue
        end = node.end_lineno or node.lineno
        first, last = lines[node.lineno - 1], lines[end - 1]
        if (
            first[: node.col_offset].strip()
            or last.encode()[node.end_col_offset :].decode().partition("#")[0].strip()
        ):
            raise ValueError(f"import shares line {node.lineno} with other code")
        if kept:
            replacement = _import_source(node, kept)
        elif isinstance(node, ast.ImportFrom) and node.module in importable:
            replacement = f"import {node.module} as _bugfix_import_{node.lineno}"
        else:
            replacement = "pass"
        lines[node.lineno - 1 : end] = [
            replacement + "\n",
            *["\n"] * (end - node.lineno),
        ]
    return "".join(lines)


def _import_source(node: ast.Import | ast.ImportFrom, names: list[ast.alias]) -> str:
    if isinstance(node, ast.Import):
        return ast.unparse(ast.Import(names=names))
    return ast.unparse(
        ast.ImportFrom(module=node.module, names=names, level=node.level)
    )


def tests_without(
    rel_path: str,
    source: str,
    missing: Collection[ModuleImport],
    missing_modules: Collection[str] = (),
) -> list[str]:
    """Return tests that neither use nor mention `missing` names or modules.

    A mention includes an attribute or a string, so a test that fails because
    the parent lacks the new name can't pass for one that reproduces the bug.
    """
    units = list(_units(ast.parse(source), rel_path))
    mentioned = set(_DYNAMIC_LOOKUPS)
    for item in missing:
        mentioned |= {item.bound, item.name}
    for module in missing_modules:
        mentioned.add(module.rpartition(".")[2])
    affected = _affected(units, mentioned - {""}, broad=True)
    if affected is None:
        return []
    tainted = affected[0]
    return [
        unit.target
        for unit in units
        if unit.kind == "test"
        and unit.target not in tainted
        and unit.target.rpartition("::")[0] not in tainted
    ]
