"""Static, fail-open test selection; never import application or test code."""

from __future__ import annotations

import ast
import fnmatch
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from importlib.util import resolve_name
from pathlib import Path
from typing import Any

from scripts.ci_scan_cache import digest, shared_entries
from scripts.ci_test_dependencies import (
    EXPLICIT_TEST_INPUTS,
    GENERATED_DOCS,
    ROOT,
    SCHEMA_SCRIPT_READERS,
    SITE_SOURCE_VALIDATORS,
    TOOL_CONFIG_READERS,
    docs_test_targets,
    gui_python_readers,
    is_test_filename,
    marked_test_modules,
    repository_guard_targets,
    schema_path,
    target_exists,
    test_inputs,
)

SITE_SOURCE_TEST = "tests/test_ci_site_sources.py"
NATIVE_UPSTREAM_TEST = "tests/test_ci_native_upstream.py"
CI_TEST_HELPERS = frozenset(
    {"tests/ci_certify_helpers.py", "tests/ci_routing_helpers.py"}
)
SMOKE_TESTS = ("tests/test_microarray_vendor_formats.py", "tests/test_table_writer.py")
REMOTE_CERTIFICATION_TEST = "tests/test_ci_certify_remote.py"
REMOTE_CERTIFICATION_INPUTS = {
    REMOTE_CERTIFICATION_TEST,
    "scripts/ci_certify.py",
    "scripts/ci_certify_hosts.py",
    "scripts/ci_certify_remote.py",
    "scripts/ci_certify_remote_worker.py",
    "scripts/ci_certify_ssh.py",
}
OS_WORKFLOWS = {
    "ubuntu": ".github/workflows/ubuntu_ci.yml",
    "macos": ".github/workflows/macos_ci.yml",
    "windows": ".github/workflows/windows_ci.yml",
    "arm64": ".github/workflows/linux_arm64.yml",
}

# Build policy names from the package prefix so the selector's own literal
# scan doesn't mistake these comparisons for application dependencies.
APP_PACKAGE = "wgsextract_cli"
APP_PREFIX = APP_PACKAGE + "."
CLI_MAIN = APP_PREFIX + "main"
CLI_PARSER = APP_PREFIX + "cli.parser"
LAZY_LOADER = APP_PREFIX + "cli._lazy"
COMMAND_REGISTRY = APP_PREFIX + "commands.registry"
REGISTRATION_PREFIX = APP_PREFIX + "cli.registration."
HELP_INDEX = APP_PREFIX + "cli.help_index"
PACKAGE_SMOKE_FILES = frozenset(
    {
        "pyproject.toml",
        "scripts/build_package_artifacts.py",
        "scripts/gen_server_openapi.py",
        "scripts/package_smoke.py",
    }
)
PACKAGE_SMOKE_ROOT_MODULES = (
    "scripts.build_package_artifacts",
    "scripts.gen_server_openapi",
    HELP_INDEX,
    CLI_MAIN,
)
PACKAGE_SMOKE_PREFIXES = ("src/wgsextract_cli/", "scripts/")


def ci_policy_tests(repository: Path = ROOT) -> frozenset[str]:
    return marked_test_modules(repository.resolve(), "CI_POLICY")


def ci_path(
    path: str,
    removed_ci_tests: frozenset[str] = frozenset(),
    *,
    repository: Path = ROOT,
) -> bool:
    return not path.endswith(".md") and (
        path in removed_ci_tests
        or (path.startswith("tests/") and path in ci_policy_tests(repository))
        or path in CI_TEST_HELPERS
        or path
        in {
            ".gitleaks.toml",
            ".pre-commit-config.yaml",
            "scripts/check_env_settings.py",
            "scripts/check_env_settings_allowlist.json",
            "scripts/check_machine_paths.py",
            "scripts/check_machine_paths_allowlist.json",
            "scripts/check_main_checkout.py",
            "scripts/check_remote_resources.py",
            "scripts/check_terminology.py",
            "scripts/check_terminology_allowlist.json",
            "scripts/check_terminology_baseline.json",
            "scripts/check_test_locators.py",
            "scripts/test_smells.py",
            "scripts/ci_test_budget_baseline.json",
            "scripts/ci_bugfix_node_cases.mjs",
            "scripts/ci_bugfix_node_reporter.mjs",
        }
        or path.startswith(".github/")
        or (path.startswith("scripts/ci_") and path.endswith(".py"))
    )


def _call_argument(call: ast.Call, index: int, keyword: str) -> ast.AST | None:
    if index < len(call.args):
        return call.args[index]
    return next((arg.value for arg in call.keywords if arg.arg == keyword), None)


# One module's import facts, independent of which other modules exist:
# (kind, value) operations replayed against a checkout's module set, the
# string constants that ci_moves checks for renamed modules, and (for verified
# lazy package initializers) its static _LAZY_EXPORTS target map. Kinds:
# "statement" (import statements), "import" (literal dynamic imports),
# "reference" (patch targets and similar), "registry" (all-or-nothing
# registration targets), "from_attr" (named attribute imported from a package),
# "bound_module" (bound module variable and its verified literal attribute
# reads, or None to fail open), and "unsafe" (an import the scan cannot resolve).
FileScan = dict[str, Any]
# Scans depend on this file and on the Python version's ast.
_SCANNER = Path(__file__).read_bytes() + sys.version.encode()


def _runtime_nodes(tree: ast.Module) -> list[ast.AST]:
    """Walk AST nodes reachable at runtime, skipping ``if TYPE_CHECKING:`` bodies."""
    tc_names: set[str] = set()
    typing_names: set[str] = set()
    shadowed: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.partition(".")[0]
                if alias.name == "typing":
                    typing_names.add(local)
                else:
                    shadowed.add(local)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local = alias.asname or alias.name
                if (
                    node.module == "typing"
                    and node.level == 0
                    and alias.name == "TYPE_CHECKING"
                ):
                    tc_names.add(local)
                else:
                    shadowed.add(local)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            shadowed.add(node.id)
        elif isinstance(node, ast.arg):
            shadowed.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            shadowed.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            shadowed.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            shadowed.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            shadowed.add(node.rest)
    tc_names -= shadowed
    typing_names -= shadowed

    def is_type_checking_guard(test: ast.AST) -> bool:
        if isinstance(test, ast.Name) and test.id in tc_names:
            return True
        return (
            isinstance(test, ast.Attribute)
            and test.attr == "TYPE_CHECKING"
            and isinstance(test.value, ast.Name)
            and test.value.id in typing_names
        )

    nodes: list[ast.AST] = []
    pending: list[ast.AST] = [tree]
    while pending:
        current = pending.pop()
        nodes.append(current)
        if isinstance(current, ast.ImportFrom) and any(
            alias.name == "*" for alias in current.names
        ):
            return list(ast.walk(tree))
        if isinstance(current, ast.If) and is_type_checking_guard(current.test):
            pending.append(current.test)
            pending.extend(reversed(current.orelse))
        else:
            children = list(ast.iter_child_nodes(current))
            pending.extend(reversed(children))
    return nodes


def _lazy_export_table(
    package: str,
    nodes: list[ast.AST],
    parents: dict[ast.AST, ast.AST],
    tree: ast.Module,
) -> tuple[dict[str, str], ast.Call] | None:
    """Verify a package ``__init__.py`` with a static ``_LAZY_EXPORTS`` map.

    Returns ``({export_name: resolved_module}, authorized_import_call)`` only
    when ``_LAZY_EXPORTS`` is a literal ``dict[str, tuple[str, str | None]]``
    and ``__getattr__`` imports solely through ``_LAZY_EXPORTS`` with
    ``import_module(module_name, __package__)``.
    """
    raw_dict: ast.Dict | None = None
    for stmt in tree.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "_LAZY_EXPORTS":
                if not isinstance(stmt.value, ast.Dict) or raw_dict is not None:
                    return None
                raw_dict = stmt.value
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "_LAZY_EXPORTS":
                    if not isinstance(stmt.value, ast.Dict) or raw_dict is not None:
                        return None
                    raw_dict = stmt.value
    if raw_dict is None or not raw_dict.keys:
        return None

    table: dict[str, str] = {}
    for key_node, val_node in zip(raw_dict.keys, raw_dict.values, strict=True):
        if (
            not isinstance(key_node, ast.Constant)
            or not isinstance(key_node.value, str)
            or not isinstance(val_node, ast.Tuple)
            or len(val_node.elts) != 2
        ):
            return None
        mod_node, attr_node = val_node.elts
        if not isinstance(mod_node, ast.Constant) or not isinstance(
            mod_node.value, str
        ):
            return None
        if not isinstance(attr_node, ast.Constant) or not (
            attr_node.value is None or isinstance(attr_node.value, str)
        ):
            return None
        target_mod = mod_node.value
        if target_mod.startswith("."):
            try:
                target_mod = resolve_name(target_mod, package)
            except ImportError:
                return None
        table[key_node.value] = target_mod

    # Find the single __getattr__ definition among runtime nodes and verify its
    # import_module(module_name, __package__) comes exclusively from _LAZY_EXPORTS.
    getattr_defs = [
        node
        for node in nodes
        if isinstance(node, ast.FunctionDef) and node.name == "__getattr__"
    ]
    if len(getattr_defs) != 1 or len(getattr_defs[0].args.args) != 1:
        return None
    fn = getattr_defs[0]
    param_name = fn.args.args[0].arg
    target_vars: set[str] = set()
    mod_vars: set[str] = set()
    assigned_counts: dict[str, int] = {}
    import_calls: list[ast.Call] = []
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            assigned_counts[sub.id] = assigned_counts.get(sub.id, 0) + 1
        elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if sub is not fn:
                assigned_counts[sub.name] = assigned_counts.get(sub.name, 0) + 1
        elif isinstance(sub, ast.Import):
            for alias in sub.names:
                local = alias.asname or alias.name.partition(".")[0]
                assigned_counts[local] = assigned_counts.get(local, 0) + 1
        elif isinstance(sub, ast.ImportFrom):
            for alias in sub.names:
                if alias.name == "*":
                    return None
                local = alias.asname or alias.name
                assigned_counts[local] = assigned_counts.get(local, 0) + 1
        elif isinstance(sub, ast.ExceptHandler) and sub.name:
            assigned_counts[sub.name] = assigned_counts.get(sub.name, 0) + 1
        elif isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name:
            assigned_counts[sub.name] = assigned_counts.get(sub.name, 0) + 1
        elif isinstance(sub, ast.MatchMapping) and sub.rest:
            assigned_counts[sub.rest] = assigned_counts.get(sub.rest, 0) + 1
        if isinstance(sub, ast.Assign) and len(sub.targets) == 1:
            tgt, val = sub.targets[0], sub.value
            if isinstance(tgt, ast.Name):
                # target = _LAZY_EXPORTS.get(name) or _LAZY_EXPORTS[name]
                if (
                    isinstance(val, ast.Call)
                    and isinstance(val.func, ast.Attribute)
                    and isinstance(val.func.value, ast.Name)
                    and val.func.value.id == "_LAZY_EXPORTS"
                    and val.func.attr == "get"
                    and len(val.args) == 1
                    and isinstance(val.args[0], ast.Name)
                    and val.args[0].id == param_name
                ) or (
                    isinstance(val, ast.Subscript)
                    and isinstance(val.value, ast.Name)
                    and val.value.id == "_LAZY_EXPORTS"
                    and isinstance(val.slice, ast.Name)
                    and val.slice.id == param_name
                ):
                    target_vars.add(tgt.id)
            elif (
                isinstance(tgt, ast.Tuple)
                and len(tgt.elts) == 2
                and isinstance(tgt.elts[0], ast.Name)
                and isinstance(val, ast.Name)
                and val.id in target_vars
                and assigned_counts.get(val.id, 0) == 1
            ):
                mod_vars.add(tgt.elts[0].id)
        elif isinstance(sub, ast.Call):
            f = sub.func
            if (isinstance(f, ast.Name) and f.id == "import_module") or (
                isinstance(f, ast.Attribute) and f.attr == "import_module"
            ):
                import_calls.append(sub)
    if len(import_calls) != 1 or assigned_counts.get(param_name, 0) > 0:
        return None
    call = import_calls[0]
    arg0 = _call_argument(call, 0, "name")
    arg1 = _call_argument(call, 1, "package")
    if not (
        isinstance(arg0, ast.Name)
        and arg0.id in mod_vars
        and assigned_counts.get(arg0.id, 0) == 1
        and isinstance(arg1, ast.Name)
        and arg1.id == "__package__"
    ):
        return None
    # Allow only the verified top-level definition and direct read-only accesses;
    # reject any alias/escape (e.g. `exports = _LAZY_EXPORTS`) or mutation so
    # runtime mutations can never cause a selector miss.
    _SAFE_READ_CALLS = frozenset(
        {"list", "sorted", "set", "tuple", "frozenset", "len", "iter"}
    )
    for node in nodes:
        if isinstance(node, ast.Name) and node.id == "_LAZY_EXPORTS":
            parent = parents.get(node)
            if isinstance(node.ctx, ast.Store):
                if not (
                    isinstance(parent, (ast.Assign, ast.AnnAssign))
                    and parent in tree.body
                ):
                    return None
                continue
            if not isinstance(node.ctx, ast.Load):
                return None
            if (
                isinstance(parent, ast.Subscript)
                and parent.value is node
                and isinstance(parent.ctx, ast.Load)
            ):
                continue
            if (
                isinstance(parent, ast.Attribute)
                and parent.value is node
                and parent.attr in {"get", "keys", "items", "values"}
            ):
                continue
            if (
                isinstance(parent, ast.Compare)
                and node in parent.comparators
                and all(isinstance(op, (ast.In, ast.NotIn)) for op in parent.ops)
            ):
                continue
            if (
                isinstance(parent, ast.Call)
                and isinstance(parent.func, ast.Name)
                and parent.func.id in _SAFE_READ_CALLS
                and parent.args == [node]
                and not parent.keywords
            ):
                continue
            if isinstance(parent, ast.Starred) and parent.value is node:
                continue
            return None
    return table, call


def _index_name_uses(
    nodes: list[ast.AST], parents: dict[ast.AST, ast.AST]
) -> tuple[set[str], dict[str, list[ast.Name]]]:
    """Collect shadowed names and all ``ast.Name`` nodes in one O(N) pass."""
    shadowed: set[str] = set()
    by_name: dict[str, list[ast.Name]] = {}
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            shadowed.add(node.name)
            for arg in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *([node.args.vararg] if node.args.vararg else ()),
                *([node.args.kwarg] if node.args.kwarg else ()),
            ):
                shadowed.add(arg.arg)
        elif isinstance(node, ast.ClassDef):
            shadowed.add(node.name)
        elif isinstance(node, ast.Name):
            by_name.setdefault(node.id, []).append(node)
    return shadowed, by_name


def _bound_literal_attrs(
    local_name: str,
    shadowed: set[str],
    by_name: dict[str, list[ast.Name]],
    parents: dict[ast.AST, ast.AST],
) -> tuple[str, ...] | None:
    """Return all literal ``<local_name>.<attr>`` reads, or None if the binding escapes."""
    if local_name in shadowed:
        return None
    attrs: set[str] = set()
    for node in by_name.get(local_name, ()):
        if not isinstance(node.ctx, ast.Load):
            return None
        parent = parents.get(node)
        if not (isinstance(parent, ast.Attribute) and parent.value is node):
            return None
        attrs.add(parent.attr)
    return tuple(sorted(attrs))


def _dotted_chain_attrs(
    root_name: str,
    chain: tuple[str, ...],
    shadowed: set[str],
    by_name: dict[str, list[ast.Name]],
    parents: dict[ast.AST, ast.AST],
) -> tuple[str, ...] | None:
    """For unaliased ``import a.b.c``, collect literal attrs after ``a.b`` or fail open."""
    if root_name in shadowed:
        return None
    attrs: set[str] = set()
    for node in by_name.get(root_name, ()):
        if not isinstance(node.ctx, ast.Load):
            return None
        current: ast.AST = node
        matched = True
        for part in chain:
            parent = parents.get(current)
            if not (isinstance(parent, ast.Attribute) and parent.value is current):
                return None
            if parent.attr != part:
                matched = False
                break
            current = parent
        if not matched:
            continue
        nxt = parents.get(current)
        if not (isinstance(nxt, ast.Attribute) and nxt.value is current):
            return None
        attrs.add(nxt.attr)
    return tuple(sorted(attrs))


def _is_module_level(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Return True when ``node`` is not nested inside a function or class body."""
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return False
        current = parents.get(current)
    return True


def scan_module(name: str, is_package: bool, tree: ast.Module) -> FileScan:
    package = name if is_package else name.rpartition(".")[0]
    ops: dict[tuple[str, Any], None] = {}
    module_exports: dict[tuple[str, ...], None] = {}

    def add(kind: str, value: Any = "") -> None:
        ops[(kind, value)] = None

    def add_export(*parts: str) -> None:
        module_exports[parts] = None

    strings: set[str] = set()
    nodes = _runtime_nodes(tree)
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    shadowed_names, names_by_id = _index_name_uses(nodes, parents)
    lazy_table: dict[str, str] = {}
    authorized_lazy_call: ast.Call | None = None
    if is_package:
        verified = _lazy_export_table(package, nodes, parents, tree)
        if verified is not None:
            lazy_table, authorized_lazy_call = verified
    builtin_names = {"__import__"}
    dynamic_names: set[str] = set()
    lazy_names = {"command_handler"}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            dynamic_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
        if isinstance(node, ast.ImportFrom) and node.module == "builtins":
            builtin_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "__import__"
            )
        if isinstance(node, ast.ImportFrom) and node.module == LAZY_LOADER:
            lazy_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "command_handler"
            )
    for node in nodes:
        if isinstance(node, ast.Import):
            top_level = _is_module_level(node, parents)
            for alias in node.names:
                add("statement", alias.name)
                if alias.asname is not None:
                    attrs = _bound_literal_attrs(
                        alias.asname, shadowed_names, names_by_id, parents
                    )
                    add("bound_module", (alias.name, attrs))
                    if top_level:
                        add_export("module", alias.asname, alias.name)
                elif "." not in alias.name:
                    attrs = _bound_literal_attrs(
                        alias.name, shadowed_names, names_by_id, parents
                    )
                    add("bound_module", (alias.name, attrs))
                    if top_level:
                        add_export("module", alias.name, alias.name)
                else:
                    parts = alias.name.split(".")
                    if top_level:
                        add_export("module", parts[0], parts[0])
                    # Track chained attribute accesses on every prefix package
                    # reachable through the bound root (e.g. wgsextract_cli.api).
                    for length in range(2, len(parts) + 1):
                        prefix_mod = ".".join(parts[:length])
                        attrs = _dotted_chain_attrs(
                            parts[0],
                            tuple(parts[1:length]),
                            shadowed_names,
                            names_by_id,
                            parents,
                        )
                        if attrs is None or attrs:
                            add("bound_module", (prefix_mod, attrs))
        elif isinstance(node, ast.ImportFrom):
            top_level = _is_module_level(node, parents)
            prefix = node.module or ""
            if node.level:
                parts = package.split(".")
                prefix = ".".join(parts[: len(parts) - node.level + 1])
                if node.module:
                    prefix += "." + node.module
            add("statement", prefix)
            for alias in node.names:
                full = f"{prefix}.{alias.name}" if prefix else alias.name
                add("statement", full)
                if prefix:
                    add("from_attr", (prefix, alias.name))
                if alias.name != "*":
                    local = alias.asname or alias.name
                    attrs = _bound_literal_attrs(
                        local, shadowed_names, names_by_id, parents
                    )
                    add("bound_module", (full, attrs))
                    if top_level:
                        add_export("from", local, prefix, alias.name, full)
                elif top_level and prefix:
                    add_export("star", prefix)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
            # Patch targets and subprocess -m are useful, but not proof of an import.
            if node.value.startswith(APP_PREFIX):
                add("reference", node.value)
            if (
                name.startswith("tests.")
                and node.value
                in {
                    "wgsextract",
                    "wgsextract-cli",
                    "wgsextract_cli",
                }
                and isinstance(parents.get(node), (ast.List, ast.Tuple))
            ):
                add("reference", CLI_MAIN)
        elif isinstance(node, ast.Call):
            if node is authorized_lazy_call:
                continue
            func = node.func
            builtin = (isinstance(func, ast.Name) and func.id in builtin_names) or (
                isinstance(func, ast.Attribute) and func.attr == "__import__"
            )
            dynamic = (
                builtin
                or (isinstance(func, ast.Name) and func.id in dynamic_names)
                or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            )
            lazy = isinstance(func, ast.Name) and func.id in lazy_names
            if not (dynamic or lazy):
                continue
            if builtin and (level := _call_argument(node, 4, "level")) is not None:
                if not (isinstance(level, ast.Constant) and level.value == 0):
                    add("unsafe")
                    continue
            argument = _call_argument(node, 0, "module" if lazy else "name")
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                target = argument.value
                if argument.value.startswith("."):
                    supplied = _call_argument(node, 1, "package")
                    if isinstance(supplied, ast.Constant) and isinstance(
                        supplied.value, str
                    ):
                        anchor = supplied.value
                    elif (
                        isinstance(supplied, ast.Name) and supplied.id == "__package__"
                    ):
                        anchor = package
                    else:
                        add("unsafe")
                        continue
                    try:
                        target = resolve_name(target, anchor)
                    except ImportError:
                        add("unsafe")
                        continue
                add("import", target)
                if (
                    builtin
                    and (names := _call_argument(node, 3, "fromlist")) is not None
                ):
                    if isinstance(names, ast.Constant) and names.value is None:
                        continue
                    if not isinstance(names, (ast.List, ast.Tuple)):
                        add("unsafe")
                        continue
                    for item in names.elts:
                        if (
                            isinstance(item, ast.Constant)
                            and isinstance(item.value, str)
                            and item.value != "*"
                        ):
                            add("import", f"{target}.{item.value}")
                        else:
                            add("unsafe")
            elif name == LAZY_LOADER:
                # Resolved at command_handler call sites, not on this shared
                # execution wrapper (which must not depend on every command).
                if not (
                    isinstance(argument, ast.Attribute)
                    and isinstance(argument.value, ast.Name)
                    and argument.value.id == "self"
                    and argument.attr == "_module"
                ):
                    add("unsafe")
            elif name == COMMAND_REGISTRY:
                targets = registry_targets(tree, argument)
                if targets is None:
                    add("unsafe")
                else:
                    add("registry", targets)
            else:
                add("unsafe")
    return {
        "ops": [
            [
                kind,
                [
                    value[0],
                    list(value[1]) if isinstance(value[1], tuple) else value[1],
                ]
                if kind == "bound_module"
                else (list(value) if isinstance(value, tuple) else value),
            ]
            for kind, value in ops
        ],
        "strings": sorted(strings),
        "lazy_exports": lazy_table,
        "module_exports": [list(entry) for entry in module_exports],
    }


def registry_targets(
    tree: ast.Module, argument: ast.AST | None
) -> tuple[str, ...] | None:
    """Resolve #804's finite CommandRegistration comprehension explicitly."""
    if not (
        isinstance(argument, ast.JoinedStr)
        and len(argument.values) == 2
        and isinstance(argument.values[0], ast.Constant)
        and argument.values[0].value == REGISTRATION_PREFIX
        and isinstance(argument.values[1], ast.FormattedValue)
        and isinstance(argument.values[1].value, ast.Attribute)
        and ast.unparse(argument.values[1].value) == "self.module"
    ):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.GeneratorExp):
            continue
        if not (
            isinstance(node.elt, ast.Call)
            and isinstance(node.elt.func, ast.Name)
            and node.elt.func.id == "CommandRegistration"
            and node.elt.args
            and isinstance(node.elt.args[0], ast.Name)
            and len(node.generators) == 1
        ):
            continue
        generator = node.generators[0]
        if (
            not isinstance(generator.target, ast.Name)
            or generator.target.id != node.elt.args[0].id
            or generator.ifs
            or not isinstance(generator.iter, (ast.Tuple, ast.List))
        ):
            return None
        targets = []
        for item in generator.iter.elts:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                return None
            targets.append(REGISTRATION_PREFIX + item.value)
        return tuple(targets)
    return None


def _scan_files(files: dict[str, Path]) -> dict[str, FileScan | None]:
    """Scan each file once per content; None marks an unreadable module."""
    keys: dict[str, str] = {}
    sources: dict[str, bytes] = {}
    scans: dict[str, FileScan | None] = {}
    for name, file in files.items():
        try:
            sources[name] = file.read_bytes()
        except OSError:
            scans[name] = None
            continue
        package = b"1" if file.name == "__init__.py" else b"0"
        keys[name] = digest(_SCANNER, name.encode(), package, sources[name])

    def build(missing: set[str]) -> dict[str, FileScan | None]:
        built: dict[str, FileScan | None] = {}
        for name, key in keys.items():
            if key not in missing or key in built:
                continue
            try:
                # As Path.read_text: UTF-8 with universal newlines.
                text = sources[name].decode("utf-8")
                text = text.replace("\r\n", "\n").replace("\r", "\n")
                built[key] = scan_module(
                    name, files[name].name == "__init__.py", ast.parse(text)
                )
            except (SyntaxError, ValueError):
                built[key] = None
        return built

    entries = shared_entries("file-scans", set(keys.values()), build)
    scans.update((name, entries[key]) for name, key in keys.items())
    return scans


class ImportGraph:
    """Module edges include package initializers and literal lazy registries."""

    def __init__(
        self,
        root: Path,
        *,
        files: dict[str, Path] | None = None,
        parse: Callable[[Path], ast.Module] | None = None,
    ) -> None:
        self.root = root
        self.files = self.checkout_files(root) if files is None else files
        self.edges: dict[str, set[str]] = {}
        self.import_edges: dict[str, set[str]] = {}
        self.fixture_cache: dict[tuple[Path, bool], set[str]] = {}
        self.reach_cache: dict[tuple[str, bool], frozenset[str]] = {}
        self.unsafe: set[str] = set()
        self.scans: dict[str, FileScan | None] = {}
        self.lazy_exports: dict[str, dict[str, str]] = {}
        self.lazy_bindings: dict[str, dict[str, set[str]]] = {}
        if parse is None:
            self.scans = _scan_files(self.files)
        else:
            for name, file in self.files.items():
                try:
                    self.scans[name] = scan_module(
                        name, file.name == "__init__.py", parse(file)
                    )
                except (SyntaxError, ValueError, OSError):
                    self.scans[name] = None
        for name, scan in self.scans.items():
            if scan is not None and (table := scan.get("lazy_exports")):
                self.lazy_exports[name] = table
        self._resolve_lazy_bindings()
        for name, file in self.files.items():
            scan = self.scans[name]
            if scan is None:
                self.edges[name] = set()
                self.unsafe.add(name)
                continue
            imports, references = self.resolve(name, file, scan)
            self.import_edges[name] = imports
            self.edges[name] = imports | references

    @staticmethod
    def checkout_files(root: Path) -> dict[str, Path]:
        files = {}
        if (conftest := root / "conftest.py").is_file():
            files["conftest"] = conftest
        for base in (root / "src", root):
            directories = (
                ("wgsextract_cli",) if base.name == "src" else ("tests", "scripts")
            )
            for directory in directories:
                for file in (base / directory).rglob("*.py"):
                    parts = file.relative_to(base).with_suffix("").parts
                    name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
                    files[name] = file
        return files

    def _canonical_name(self, name: str) -> str:
        # pytest's pythonpath includes tests/, so `import smoke_utils` loads
        # tests/smoke_utils.py just as `import test_reader` loads a test module.
        first = name.split(".", 1)[0]
        if first not in self.files and f"tests.{first}" in self.files:
            return f"tests.{name}"
        return name

    def module(self, name: str) -> set[str]:
        name = self._canonical_name(name)
        parts = name.split(".")
        return {
            ".".join(parts[:length])
            for length in range(1, len(parts) + 1)
            if ".".join(parts[:length]) in self.files
        }

    def _resolve_lazy_bindings(self) -> None:
        """Propagate module-level re-exports of lazy packages (and their parents)."""
        if not self.lazy_exports:
            return
        relevant: set[str] = set(self.lazy_exports)
        for pkg in self.lazy_exports:
            parts = pkg.split(".")
            for length in range(1, len(parts)):
                relevant.add(".".join(parts[:length]))
        bindings = self.lazy_bindings
        for mod, scan in self.scans.items():
            if scan is None:
                continue
            for entry in scan.get("module_exports", ()):
                kind = entry[0]
                if kind == "module":
                    _, local, target = entry
                    canonical = self._canonical_name(target)
                    if canonical in relevant:
                        bindings.setdefault(mod, {}).setdefault(local, set()).add(
                            canonical
                        )
                elif kind == "from":
                    _, local, _prefix, _attr, full = entry
                    canonical = self._canonical_name(full)
                    if canonical in relevant:
                        bindings.setdefault(mod, {}).setdefault(local, set()).add(
                            canonical
                        )
        changed = True
        while changed:
            changed = False
            for mod, scan in self.scans.items():
                if scan is None:
                    continue
                for entry in scan.get("module_exports", ()):
                    kind = entry[0]
                    if kind == "from":
                        _, local, prefix, attr, _full = entry
                        if not prefix:
                            continue
                        forwarded = bindings.get(self._canonical_name(prefix), {}).get(
                            attr
                        )
                        if not forwarded:
                            continue
                        dest = bindings.setdefault(mod, {}).setdefault(local, set())
                        before = len(dest)
                        dest.update(forwarded)
                        if len(dest) > before:
                            changed = True
                    elif kind == "star":
                        _, prefix = entry
                        source = bindings.get(self._canonical_name(prefix))
                        if not source:
                            continue
                        for attr, forwarded in source.items():
                            dest = bindings.setdefault(mod, {}).setdefault(attr, set())
                            before = len(dest)
                            dest.update(forwarded)
                            if len(dest) > before:
                                changed = True

    def _lazy_targets_under(self, target: str) -> set[str]:
        """Fail open to all lazy exports for ``target`` or any lazy package under it."""
        result: set[str] = set()
        if target in self.lazy_exports:
            result.update(self._lazy_targets(target, None, fail_open_all=True))
        prefix = target + "."
        for pkg in self.lazy_exports:
            if pkg.startswith(prefix):
                result.update(self._lazy_targets(pkg, None, fail_open_all=True))
        return result

    def _bound_lazy_targets(self, target_mod: str, attrs: list[str] | None) -> set[str]:
        """Resolve lazy targets for a bound module or a re-exported lazy binding."""
        result: set[str] = set()
        canonical = self._canonical_name(target_mod)
        direct_targets: set[str] = set()
        if canonical in self.lazy_exports or any(
            pkg.startswith(canonical + ".") for pkg in self.lazy_exports
        ):
            direct_targets.add(canonical)
        prefix, sep, attr_name = canonical.rpartition(".")
        if sep and (forwarded := self.lazy_bindings.get(prefix, {}).get(attr_name)):
            direct_targets.update(forwarded)
        for target in direct_targets:
            if target in self.lazy_exports:
                if attrs is None:
                    result.update(self._lazy_targets(target, None, fail_open_all=True))
                else:
                    for attr in attrs:
                        result.update(self._lazy_targets(target, attr))
            elif attrs is None:
                result.update(self._lazy_targets_under(target))
            else:
                for attr in attrs:
                    result.update(self._lazy_targets_under(f"{target}.{attr}"))
        if mod_bindings := self.lazy_bindings.get(canonical):
            if attrs is None:
                for targets in mod_bindings.values():
                    for target in targets:
                        result.update(self._lazy_targets_under(target))
            else:
                for attr in attrs:
                    if attr in mod_bindings:
                        for target in mod_bindings[attr]:
                            result.update(self._lazy_targets_under(target))
        return result

    def _lazy_targets(
        self, pkg: str, attr: str | None, *, fail_open_all: bool = False
    ) -> set[str]:
        table = self.lazy_exports.get(pkg)
        if not table:
            return set()
        if fail_open_all or attr is None or attr == "*":
            targets: set[str] = set()
            for target_mod in table.values():
                targets.update(self.module(target_mod))
            return targets
        if attr in table:
            return self.module(table[attr])
        if f"{pkg}.{attr}" in self.files:
            return self.module(f"{pkg}.{attr}")
        targets = set()
        for target_mod in table.values():
            targets.update(self.module(target_mod))
        return targets

    def resolve(
        self, name: str, file: Path, scan: FileScan
    ) -> tuple[set[str], set[str]]:
        """Replay a module's scan against this checkout's modules."""
        package = name if file.name == "__init__.py" else name.rpartition(".")[0]
        result = self.module(package) - {name}
        references: set[str] = set()
        for kind, value in scan["ops"]:
            if kind == "statement":
                result.update(self.module(value))
            elif kind == "import":
                result.update(self.module(value))
                result.update(self._bound_lazy_targets(value, None))
            elif kind == "from_attr":
                prefix, attr = value
                if prefix in self.lazy_exports:
                    result.update(self._lazy_targets(prefix, attr))
                elif attr == "*" and (
                    mod_bindings := self.lazy_bindings.get(self._canonical_name(prefix))
                ):
                    for targets in mod_bindings.values():
                        for target in targets:
                            result.update(self._lazy_targets_under(target))
            elif kind == "bound_module":
                target_mod, attrs = value
                result.update(self._bound_lazy_targets(target_mod, attrs))
            elif kind == "reference":
                references.update(self.module(value))
                for pkg in self.lazy_exports:
                    if value == pkg:
                        references.update(
                            self._lazy_targets(pkg, None, fail_open_all=True)
                        )
                    elif value.startswith(pkg + "."):
                        attr = value[len(pkg) + 1 :].split(".", 1)[0]
                        references.update(self._lazy_targets(pkg, attr))
                for mod, mod_bindings in self.lazy_bindings.items():
                    if not value.startswith(mod + "."):
                        continue
                    rest = value[len(mod) + 1 :]
                    attr, _, tail = rest.partition(".")
                    if attr not in mod_bindings:
                        continue
                    for target in mod_bindings[attr]:
                        if target in self.lazy_exports and tail:
                            references.update(
                                self._lazy_targets(target, tail.split(".", 1)[0])
                            )
                        else:
                            references.update(self._lazy_targets_under(target))
            elif kind == "registry" and all(target in self.files for target in value):
                for target in value:
                    result.update(self.module(target))
            else:
                self.unsafe.add(name)
        return result, references

    def reaches(self, name: str, *, imports_only: bool = False) -> frozenset[str]:
        key = (name, imports_only)
        if key in self.reach_cache:
            return self.reach_cache[key]
        edges = self.import_edges if imports_only else self.edges
        seen: set[str] = set()
        pending = [name]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(edges.get(current, set()) - seen)
        self.reach_cache[key] = frozenset(seen)
        return self.reach_cache[key]

    def fixture_dependencies(
        self, directory: Path, *, imports_only: bool = False
    ) -> set[str]:
        """Tests implicitly import conftest and its shared helper dependencies."""
        key = (directory, imports_only)
        if key in self.fixture_cache:
            return self.fixture_cache[key]
        dependencies: set[str] = set()

        for parent in (directory, *directory.parents):
            if not parent.is_relative_to(self.root):
                break
            conftest = parent / "conftest.py"
            name = ".".join(conftest.relative_to(self.root).with_suffix("").parts)
            if name in self.files:
                dependencies.update(self.reaches(name, imports_only=imports_only))
        self.fixture_cache[key] = dependencies
        return dependencies


@cache
def import_graph(root: Path = ROOT) -> ImportGraph:
    return ImportGraph(root.resolve())


@dataclass(frozen=True)
class SelectionContext:
    tests: dict[str, str]
    by_path: dict[str, str]
    direct_closures: dict[str, frozenset[str]]
    closures: dict[str, frozenset[str]]


@cache
def selection_context(root: Path) -> SelectionContext:
    """Per-checkout graph views, shared by every selection query."""
    graph = import_graph(root)
    tests = {
        file.relative_to(root).as_posix(): name
        for name, file in graph.files.items()
        if name.startswith("tests.") and is_test_filename(file.name)
    }
    direct_closures = {test: graph.reaches(name) for test, name in tests.items()}
    return SelectionContext(
        tests=tests,
        by_path={
            file.relative_to(root).as_posix(): name
            for name, file in graph.files.items()
        },
        direct_closures=direct_closures,
        closures={
            test: direct_closures[test]
            | graph.fixture_dependencies((root / test).parent)
            for test in tests
        },
    )


@cache
def _glob_inputs(root: Path) -> tuple[tuple[str, frozenset[str]], ...]:
    """Test inputs that can match other paths; the rest match only themselves."""
    return tuple(
        (pattern, readers)
        for pattern, readers in test_inputs(root).items()
        if any(character in pattern for character in "*?[")
    )


def select_tests(
    paths: list[str],
    *,
    repository: Path = ROOT,
    known_only: bool = False,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str] | str:
    """Return affected files, or 'all' for uncertainty unless collecting known users."""
    root = repository.resolve()
    graph = import_graph(root)
    context = selection_context(root)
    tests = context.tests
    policy_tests = ci_policy_tests(root)
    selected = {
        target.split("::")[0]
        for target in docs_test_targets(paths, repository=root)
        if target.split("::")[0] in tests
    }
    selected.update(
        test
        for test in repository_guard_targets(paths, repository=root)
        if test in tests
    )
    changed_modules: set[str] = set()
    ci_modules: set[str] = set()
    inputs = test_inputs(root)
    by_path = context.by_path
    direct_closures = context.direct_closures
    closures = context.closures
    for path in paths:
        if path.endswith(".md") or path in GENERATED_DOCS:
            continue
        is_ci = ci_path(path, removed_ci_tests, repository=root)
        if is_ci:
            selected.update(policy_tests & tests.keys())
        schema = schema_path(path)
        if not known_only and (
            path in {"pyproject.toml", "pixi.toml", "pixi.lock"}
            or (
                path.startswith("src/wgsextract_cli/")
                and not path.endswith(".py")
                and not schema
            )
            # Shared test modules select their importers through the graph;
            # non-Python test scripts/fixtures with declared readers narrow below.
            or (
                path.startswith("tests/")
                and path not in CI_TEST_HELPERS
                and path not in removed_ci_tests
                and (
                    Path(path).name == "conftest.py"
                    or path.startswith(("tests/fixtures/", "tests/data/"))
                    or (path.endswith(".py") and path not in by_path)
                )
            )
        ):
            return "all"
        readers = {
            test
            for pattern, modules in (
                *([(path, inputs[path])] if path in inputs else []),
                *_glob_inputs(root),
            )
            if path == pattern or fnmatch.fnmatchcase(path, pattern)
            for test in modules
            if is_ci
            or test not in policy_tests
            or test in EXPLICIT_TEST_INPUTS.get(path, ())
            or test in TOOL_CONFIG_READERS.get(path, ())
        }
        if path.startswith("gui/") and path.endswith(".py"):
            readers.update(
                test
                for test in gui_python_readers(path, inputs)
                if test not in policy_tests or is_ci
            )
        if schema:
            readers.update(SCHEMA_SCRIPT_READERS)
        selected.update(readers & tests.keys())
        reader_modules = {by_path[reader] for reader in readers if reader in by_path}
        reader_closures = direct_closures if is_ci else closures
        selected.update(
            test
            for test, reached in reader_closures.items()
            if reached & reader_modules
        )
        if path in tests:
            selected.add(path)
        if path in by_path:
            (ci_modules if is_ci else changed_modules).add(by_path[path])
        elif not known_only and not schema and path not in TOOL_CONFIG_READERS:
            if path.startswith("src/wgsextract_cli/") or (
                not readers
                and not is_ci
                and (
                    (path.endswith(".py") and not path.startswith("gui/"))
                    or not path.startswith(("gui/", "native/", "site/", "site_src/"))
                )
            ):
                return "all"
    if changed_modules:
        for test, reached in closures.items():
            if not known_only and reached & graph.unsafe:
                if CLI_MAIN in reached or CLI_PARSER in reached:
                    return "all"
                selected.add(test)
            if reached & changed_modules:
                selected.add(test)
    selected.update(
        test for test, reached in direct_closures.items() if reached & ci_modules
    )
    return sorted(selected)


def ready_test_selection(
    paths: list[str],
    selection: list[str] | str,
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str]:
    """Omit measured slow modules only from broad, unproven fallback coverage."""
    if isinstance(selection, list):
        return selection
    from scripts.ci_test_tiers import fast_test

    root = repository.resolve()
    known = select_tests(
        paths, repository=root, known_only=True, removed_ci_tests=removed_ci_tests
    )
    assert isinstance(known, list)
    return sorted(
        set(known) | {test for test in selection_context(root).tests if fast_test(test)}
    )


ARM64_IMPUTATION_TEST = "tests/test_imputation.py"
ARM64_PLATFORM_FILES = frozenset(
    {
        "conftest.py",
        "install.sh",
        "pixi.lock",
        "pixi.toml",
        "pyproject.toml",
        "tests/conftest.py",
        ARM64_IMPUTATION_TEST,
        "uninstall.sh",
        ".github/workflows/linux_arm64.yml",
        ".github/workflows/os_tests.yml",
        "scripts/ci_run_tests.py",
        "scripts/ci_test_tiers.py",
        "src/wgsextract_cli/api/_platform_support.py",
        "src/wgsextract_cli/commands/_command_needs.py",
        "src/wgsextract_cli/commands/_deps_status.py",
        "src/wgsextract_cli/commands/_readiness.py",
        "src/wgsextract_cli/commands/align.py",
        "src/wgsextract_cli/commands/benchmark/machine.py",
        "src/wgsextract_cli/commands/call/imputation.py",
        "src/wgsextract_cli/commands/clair3_onnx.py",
        "src/wgsextract_cli/commands/deps.py",
        "src/wgsextract_cli/commands/vcf/callers.py",
        "src/wgsextract_cli/core/_resource_callers.py",
        "src/wgsextract_cli/core/dependencies.py",
        "src/wgsextract_cli/core/dependency_checks.py",
        "src/wgsextract_cli/core/gatk_engines.py",
        "src/wgsextract_cli/core/imputation_panel.py",
        "src/wgsextract_cli/core/imputed_vcf.py",
        "src/wgsextract_cli/core/issue_report/environment.py",
        "src/wgsextract_cli/core/managed_binaries.py",
        "src/wgsextract_cli/core/managed_binary_catalog.py",
        "src/wgsextract_cli/core/mimalloc.py",
        "src/wgsextract_cli/core/optional_tools.py",
        "src/wgsextract_cli/core/parabricks.py",
        "src/wgsextract_cli/core/pixi_tools.py",
        "src/wgsextract_cli/core/resources.py",
        "src/wgsextract_cli/core/runtime.py",
        "src/wgsextract_cli/core/tool_catalog.py",
        "src/wgsextract_cli/server/preflight_callers.py",
        "src/wgsextract_cli/server/preflight_yfull.py",
    }
)
ARM64_PLATFORM_PREFIXES = (
    "daemon/",
    "native/",
    "tests/fixtures/imputation_hg002/",
    ".github/actions/setup-pixi/",
    "src/wgsextract_cli/commands/alignment/",
    "src/wgsextract_cli/commands/vcf/clair3",
    "src/wgsextract_cli/commands/vcf/deepvariant",
    "src/wgsextract_cli/core/alignment/",
    "src/wgsextract_cli/core/native_",
)
ARM64_WINDOWS_ONLY_PREFIXES = ("packaging/windows/", "packaging/windows-arm64/")
ARM64_PLATFORM_TOKENS = (
    "mimalloc",
    "native_aligner",
    "native_deepvariant",
    "native_pairhmm",
    "native_support",
)


def arm64_platform_relevant(paths: list[str]) -> bool:
    """PR Linux ARM64 runs only for platform-relevant edits; full ARM64 stays nightly (#2292)."""
    for path in paths:
        if path.endswith(".md"):
            continue
        if path in ARM64_PLATFORM_FILES or path.startswith(ARM64_PLATFORM_PREFIXES):
            return True
        if path.startswith("packaging/") and not path.startswith(
            ARM64_WINDOWS_ONLY_PREFIXES
        ):
            return True
        lower = path.lower()
        if (
            ("arm64" in lower or "aarch64" in lower)
            and "windows_arm64" not in lower
            and "windows-arm64" not in lower
        ):
            return True
        if any(token in lower for token in ARM64_PLATFORM_TOKENS):
            return True
    return False


def os_selection(
    paths: list[str],
    selection: list[str] | str,
    *,
    cli: bool,
    repository: Path = ROOT,
    arm64_required: bool = False,
) -> dict[str, list[str] | str]:
    remote = bool(REMOTE_CERTIFICATION_INPUTS.intersection(paths))
    if cli:
        result: dict[str, list[str] | str] = {
            os: selection for os in OS_WORKFLOWS if os != "arm64"
        }
        needs_arm64 = (
            selection == "all"
            or arm64_required
            or arm64_platform_relevant(paths)
            or (isinstance(selection, list) and ARM64_IMPUTATION_TEST in selection)
        )
        if needs_arm64:
            result["arm64"] = selection
        else:
            result["arm64"] = (
                [REMOTE_CERTIFICATION_TEST]
                if remote and target_exists(REMOTE_CERTIFICATION_TEST, repository)
                else []
            )
        return result
    result = {}
    for os, workflow in OS_WORKFLOWS.items():
        smoke = workflow in paths or ".github/workflows/os_tests.yml" in paths
        # The supervisor exercises native Windows jobs and POSIX process groups.
        candidates = [
            *(SMOKE_TESTS if smoke else ()),
            *([REMOTE_CERTIFICATION_TEST] if remote else []),
        ]
        result[os] = [test for test in candidates if target_exists(test, repository)]
    return result


def package_smoke_required(paths: list[str], *, repository: Path = ROOT) -> bool:
    """True when build config, build hooks, CLI entry point, or reached modules changed."""
    if any(path in PACKAGE_SMOKE_FILES for path in paths):
        return True
    python_paths = [path for path in paths if path.endswith(".py")]
    if not python_paths:
        return False
    root = repository.resolve()
    graph = import_graph(root)
    by_path = selection_context(root).by_path
    reached: set[str] = set()
    for root_module in PACKAGE_SMOKE_ROOT_MODULES:
        if root_module in graph.files:
            reached.update(graph.reaches(root_module, imports_only=True))
    unsafe_hook = bool(reached & graph.unsafe)
    for path in python_paths:
        module = by_path.get(path)
        if module is not None:
            if module in reached:
                return True
            if unsafe_hook and path.startswith(PACKAGE_SMOKE_PREFIXES):
                return True
        elif path.startswith(PACKAGE_SMOKE_PREFIXES):
            # Deleted or moved package/script modules fail open so broken
            # hook or entry-point imports are caught before release.
            return True
    return False


def ci_test_targets(
    paths: list[str],
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str]:
    """Baseline policy checks plus actual CI script/action dependency readers."""
    selected = select_tests(
        [
            path
            for path in paths
            if ci_path(path, removed_ci_tests, repository=repository)
        ],
        repository=repository,
        removed_ci_tests=removed_ci_tests,
    )
    if isinstance(selected, str):
        return sorted(
            test
            for test in ci_policy_tests(repository)
            if target_exists(test, repository)
        )
    if any(
        path.startswith(("native/", "packaging/")) and not path.endswith(".md")
        for path in paths
    ) and target_exists(NATIVE_UPSTREAM_TEST, repository):
        selected = sorted({*selected, NATIVE_UPSTREAM_TEST})
    if SITE_SOURCE_VALIDATORS.intersection(paths) and target_exists(
        SITE_SOURCE_TEST, repository
    ):
        return sorted({*selected, SITE_SOURCE_TEST})
    return selected
