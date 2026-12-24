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
from pathlib import Path, PurePosixPath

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
# Ways to reach a module's contents without naming what is used.
_DYNAMIC_NAMES = frozenset(
    {"eval", "exec", "globals", "vars", "inspect", "runpy", "__import__", "__name__"}
)
_DYNAMIC_ATTRIBUTES = frozenset(
    {"module", "cls", "instance", "obj", "modules", "reload", "getsource", "stack"}
    | {"__dict__", "__globals__", "__module__", "_getframe", "currentframe"}
)
# The same, for a fixture defined in another file. It can reach the requesting
# module only through the request, a frame or a function's globals.
_DYNAMIC_REQUEST_ATTRIBUTES = frozenset(
    {"module", "cls", "instance", "obj", "__globals__", "_getframe", "currentframe"}
)
_NAMED_LOOKUPS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
_NAMED_LOOKUP_METHODS = frozenset({"getfixturevalue", "import_module"})
# Only empties caches, after the module's last test.
_MODULE_CLEANUP_CALL = "release_module_caches(request.module)"
_BUILTIN_FIXTURES = frozenset(
    {"request", "tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory"}
    | {"monkeypatch", "capsys", "capsysbinary", "capfd", "capfdbinary", "capteesys"}
    | {"caplog", "recwarn", "pytestconfig", "cache", "doctest_namespace", "subtests"}
    | {"record_property", "record_testsuite_property", "record_xml_attribute"}
    | {"pytester", "testdir", "worker_id", "testrun_uid"}
)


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

    An attribute is listed as `.name`, which is also how a method is bound.
    `broad` adds plain attribute names and every word inside a string, so nothing
    that merely mentions a name is missed.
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
            elif isinstance(node, ast.Attribute):
                found.add(f".{node.attr}")
                if broad:
                    found.add(node.attr)
            elif broad and isinstance(node, ast.alias):
                found.update(_WORD_RE.findall(node.name))
    return found


def _is_dynamic(root: ast.AST, own_stem: str) -> bool:
    """Whether `root` can reach module contents that its names don't show."""
    located: set[ast.AST] = set()
    for node in ast.walk(root):
        # Path(__file__).parent finds the checkout, and getLogger(__name__) only
        # labels messages. Neither reads this module.
        if (isinstance(node, ast.Attribute) and node.attr in {"parent", "parents"}) or (
            isinstance(node, ast.Call) and ast.unparse(node.func).endswith("getLogger")
        ):
            located.update(ast.walk(node))
    for node in ast.walk(root):
        if isinstance(node, ast.Name):
            if node in located and node.id in {"__file__", "__name__"}:
                continue
            if node.id in _DYNAMIC_NAMES or node.id == "__file__":
                return True
        elif isinstance(node, ast.Attribute):
            if node.attr in _DYNAMIC_ATTRIBUTES:
                return True
        elif isinstance(node, ast.Call) and _has_computed_lookup(node):
            return True
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imported = [alias.name for alias in node.names]
            imported.append(getattr(node, "module", None) or "")
            if own_stem in {part for name in imported for part in name.split(".")}:
                return True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if own_stem in _WORD_RE.findall(node.value):
                return True
    return False


def _has_computed_lookup(call: ast.Call) -> bool:
    """Whether `call` looks up an attribute or fixture whose name isn't literal."""
    if isinstance(call.func, ast.Name) and call.func.id in _NAMED_LOOKUPS:
        names = call.args[1:2]
    elif (
        isinstance(call.func, ast.Attribute) and call.func.attr in _NAMED_LOOKUP_METHODS
    ) or (isinstance(call.func, ast.Name) and call.func.id in _NAMED_LOOKUP_METHODS):
        names = call.args[:1]
    else:
        return False
    return not names or not (
        isinstance(names[0], ast.Constant) and isinstance(names[0].value, str)
    )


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
    if names & _MODULE_SETTINGS or any(_is_collected_name(name) for name in names):
        return None
    return frozenset(names)


def _is_collected_name(name: str) -> bool:
    return name.startswith(("test", "Test"))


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
            # Another test can call this one, so it's a name others depend on.
            yield _Unit(
                node, "test", frozenset({node.name}), f"{rel_path}::{node.name}"
            )
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            target = f"{rel_path}::{node.name}"
            rest = copy.copy(node)
            rest.body = []
            for item in node.body:
                if isinstance(item, _FUNCTIONS) and item.name.startswith("test"):
                    # Subclasses inherit the case, and self.name() can call it.
                    bound = frozenset({f".{item.name}", node.name})
                    yield _Unit(item, "test", bound, f"{target}::{item.name}")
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


@dataclass(frozen=True)
class _Fixture:
    name: str
    requests: frozenset[str]
    autouse: bool


@dataclass(frozen=True)
class SharedFixtures:
    """Fixtures a test module gets from `conftest.py` and imported helpers."""

    paths: frozenset[str] = frozenset()
    fixtures: tuple[_Fixture, ...] = ()
    dynamic: bool = False


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return required arguments, which is how pytest passes fixtures."""
    args = [*node.args.posonlyargs, *node.args.args]
    args = args[: len(args) - len(node.args.defaults)]
    args += [
        arg
        for arg, default in zip(
            node.args.kwonlyargs, node.args.kw_defaults, strict=True
        )
        if default is None
    ]
    return {arg.arg for arg in args} - {"self", "cls"}


def _fixture(node: ast.AST) -> _Fixture | None:
    if not isinstance(node, _FUNCTIONS):
        return None
    for decorator in node.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        if not ast.unparse(call.func if call else decorator).endswith("fixture"):
            continue
        options = {k.arg: k.value for k in call.keywords} if call else {}
        name = options.get("name")
        literal = {
            child.args[0].value
            for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "getfixturevalue"
            and child.args
            and isinstance(child.args[0], ast.Constant)
            and isinstance(child.args[0].value, str)
        }
        return _Fixture(
            str(name.value) if isinstance(name, ast.Constant) else node.name,
            frozenset(_parameters(node) | literal),
            "autouse" in options,
        )
    return None


def _imported_modules(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def shared_fixtures(root: Path, rel_path: str, source: str) -> SharedFixtures:
    """Read the fixtures that `rel_path` can get from other files under `root`."""
    parents = [str(parent) for parent in PurePosixPath(rel_path).parents]
    pending = [str(PurePosixPath(parent, "conftest.py")) for parent in parents]
    unresolved = False

    def follow(tree: ast.Module) -> None:
        for module in _imported_modules(tree):
            path = module.replace(".", "/") + ".py"
            pending.extend(
                item if item.startswith("tests/") else f"tests/{item}"
                for item in (path, path.removeprefix("tests/"))
            )

    paths: set[str] = set()
    fixtures: list[_Fixture] = []
    try:
        follow(ast.parse(source))
        while pending:
            path = pending.pop()
            if path in paths or path == rel_path or not (root / path).is_file():
                continue
            paths.add(path)
            tree = ast.parse((root / path).read_text(encoding="utf-8"))
            follow(tree)
            for node in ast.walk(tree):
                if (fixture := _fixture(node)) is None:
                    continue
                fixtures.append(fixture)
                allowed = {
                    part
                    for call in ast.walk(node)
                    if isinstance(call, ast.Call)
                    and ast.unparse(call) == _MODULE_CLEANUP_CALL
                    for part in ast.walk(call)
                }
                unresolved |= any(
                    part not in allowed
                    and (
                        isinstance(part, ast.Attribute)
                        and part.attr in _DYNAMIC_REQUEST_ATTRIBUTES
                        or isinstance(part, ast.Call)
                        and isinstance(part.func, ast.Attribute)
                        and part.func.attr == "getfixturevalue"
                        and _has_computed_lookup(part)
                    )
                    for part in ast.walk(node)
                )
            # A hook sees each test item, and through it the test's module. So can
            # a helper that a fixture hands its request to.
            for node in tree.body:
                if not isinstance(node, _FUNCTIONS) or _fixture(node) is not None:
                    continue
                reads_syntax = "ast.ImportFrom" in {
                    ast.unparse(part)
                    for part in ast.walk(node)
                    if isinstance(part, ast.Attribute)
                }
                unresolved |= any(
                    isinstance(part, ast.Attribute)
                    and part.attr in _DYNAMIC_REQUEST_ATTRIBUTES
                    and not (part.attr == "module" and reads_syntax)
                    for part in ast.walk(node)
                )
    except (OSError, SyntaxError, UnicodeError):
        unresolved = True
    return SharedFixtures(frozenset(paths), tuple(fixtures), unresolved)


def _has_unresolved_fixture(units: Collection[_Unit], shared: SharedFixtures) -> bool:
    known = set(_BUILTIN_FIXTURES) | {fixture.name for fixture in shared.fixtures}
    wanted: set[str] = set()
    for unit in units:
        known |= unit.names
        for node in ast.walk(unit.node):
            if not isinstance(node, _FUNCTIONS):
                continue
            fixture = _fixture(node)
            if fixture is not None:
                known.add(fixture.name)
                wanted |= fixture.requests
        if unit.kind == "test":
            assert isinstance(unit.node, _FUNCTIONS)
            declared = references(unit.node.decorator_list)
            wanted |= _parameters(unit.node) - declared
        elif unit.kind in {"class", "other"}:
            # A class or module mark can parametrize the tests it covers.
            known |= references([unit.node])
    return bool(wanted - known)


def _affected(
    units: Collection[_Unit],
    changed: Collection[str],
    *,
    broad: bool,
    shared: SharedFixtures,
) -> tuple[set[str], set[str]] | None:
    """Return (test targets, module names) that depend on `changed`, or None."""
    uses = {unit: references([unit.node], broad=broad) for unit in units}
    names = set(changed)
    if names & _BUILTIN_FIXTURES:
        return None
    targets: set[str] = set()
    pending = [unit for unit in units if unit.kind != "import"]
    # A module can override a fixture that a shared fixture requests.
    pending_shared = list(shared.fixtures)
    grew = True
    while grew:
        grew = False
        for fixture in tuple(pending_shared):
            if fixture.requests & names:
                if fixture.autouse:
                    return None
                pending_shared.remove(fixture)
                names.add(fixture.name)
                grew = True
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
    shared: SharedFixtures = SharedFixtures(),
) -> list[str] | None:
    """Return the changed tests plus those that use a changed module-level name.

    `removed` and `added` are changed code lines in `before` and `after`. None
    means the whole module has to run, because the change could affect any test.
    That includes every module with a dependency the graph can't resolve: seeing
    one user of a name doesn't rule out another.
    """
    try:
        old_units = list(_units(ast.parse(before), rel_path))
        new_units = list(_units(ast.parse(after), rel_path))
    except SyntaxError:
        return None
    stem = PurePosixPath(rel_path).stem
    if (
        shared.dynamic
        or any(_is_dynamic(unit.node, stem) for unit in (*old_units, *new_units))
        or _has_unresolved_fixture(new_units, shared)
        or any(
            name == "*" or _is_collected_name(name)
            for unit in new_units
            if isinstance(unit.node, (ast.Import, ast.ImportFrom))
            for name in unit.names
        )
    ):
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
    affected = _affected(new_units, changed, broad=False, shared=shared)
    if affected is None:
        return None
    # A changed name that no test appears to use is used in a way the graph
    # can't see.
    for name in needs_user:
        single = _affected(new_units, {name}, broad=False, shared=shared)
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
    shared: SharedFixtures = SharedFixtures(),
) -> list[str]:
    """Return tests that neither use nor mention `missing` names or modules.

    A mention includes an attribute or a string, so a test that fails because
    the parent lacks the new name can't pass for one that reproduces the bug.
    """
    if shared.dynamic:
        return []
    units = list(_units(ast.parse(source), rel_path))
    stem = PurePosixPath(rel_path).stem
    mentioned: set[str] = set()
    for item in missing:
        mentioned |= {item.bound, item.name}
    for module in missing_modules:
        mentioned.add(module.rpartition(".")[2])
    for unit in units:
        if _is_dynamic(unit.node, stem):
            if unit.kind == "other" or not unit.names:
                return []
            mentioned |= unit.names
    mentioned |= {f".{name}" for name in mentioned if not name.startswith(".")}
    affected = _affected(units, mentioned - {"", "."}, broad=True, shared=shared)
    if affected is None:
        return []
    tainted = affected[0]
    return [
        unit.target
        for unit in units
        if unit.kind == "test"
        and unit.target not in tainted
        and unit.target.rpartition("::")[0] not in tainted
        and not unit.names & affected[1]
    ]
