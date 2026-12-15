"""Static, fail-open test selection; never import application or test code."""

from __future__ import annotations

import ast
import fnmatch
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from importlib.util import resolve_name
from pathlib import Path
from typing import Any

from scripts.ci_scan_cache import digest, shared_entries
from scripts.ci_test_dependencies import (
    EXPLICIT_TEST_INPUTS,
    GENERATED_DOCS,
    PACKAGED_ASSET_READERS,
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
CLI_DUNDER_MAIN = APP_PREFIX + "__main__"
CLI_PARSER = APP_PREFIX + "cli.parser"
CLI_HELP = APP_PREFIX + "cli.help"
LAZY_LOADER = APP_PREFIX + "cli._lazy"
COMMAND_REGISTRY = APP_PREFIX + "commands.registry"
REGISTRATION_PREFIX = APP_PREFIX + "cli.registration."
HELP_INDEX = APP_PREFIX + "cli.help_index"
CLI_HELPERS = "tests.cli_helpers"
IN_PROCESS_CLI = "tests.fakes.in_process_cli"
VCF_CLI_HELPERS = "tests._vcf_cli_helpers"
VCF_PIPELINE_HELPERS = "tests.vcf_pipeline_helpers"
VEP_PGS_HELPERS = "tests.vep_pgs_helpers"
CLI_BOUNDARY = frozenset(
    {
        COMMAND_REGISTRY,
        CLI_PARSER,
        CLI_MAIN,
        CLI_DUNDER_MAIN,
        CLI_HELP,
        HELP_INDEX,
        CLI_HELPERS,
        IN_PROCESS_CLI,
        VCF_CLI_HELPERS,
    }
)
_CLI_ALWAYS_ALL_BOUNDARY = frozenset(
    {COMMAND_REGISTRY, CLI_HELP, HELP_INDEX, CLI_DUNDER_MAIN}
)
_SAFE_PARSER_NON_BUILDER_EXPORTS = frozenset(
    {
        "DEFAULT_CONFIG",
        "GLOBAL_OPTIONS_TITLE",
        "add_shared_arguments",
        "bootstrap_default_config",
        "config_path_from_argv",
        "run_config",
    }
)
_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "--input",
        "-i",
        "--outdir",
        "-o",
        "--genome",
        "--ref",
        "--threads",
        "-t",
        "--memory",
        "-m",
        "--tmp-dir",
        "--working-copies",
        "--working-copy-dir",
        "--working-copy-max-size",
        "--working-copy-idle-hours",
        "--log-file",
        "--config",
        "--network",
        "--allow-online-only",
        "--result-file",
        "--parent-run",
        "--root-run",
        "--run-step",
        "--read-scope",
        "--parent-pid",
    }
)
_GLOBAL_BOOL_FLAGS = frozenset(
    {
        "--json",
        "--card",
        "--no-card",
        "--quiet",
        "--debug",
        "--keep-awake",
        "--no-keep-awake",
        "--atomic-output",
        "--no-atomic-output",
        "--allow-large-download",
    }
)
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
            or key_node.value == "__getattr__"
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
    # Reject any direct call, alias, or attribute access to __getattr__ inside
    # the module (e.g. `def helper(): return __getattr__("lazy_export")`) so a
    # local defined helper cannot bypass lazy export resolution.
    for node in nodes:
        if isinstance(node, ast.Name) and node.id == "__getattr__":
            return None
        if isinstance(node, ast.Attribute) and node.attr == "__getattr__":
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
        elif isinstance(node, ast.ExceptHandler) and node.name:
            shadowed.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            shadowed.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            shadowed.add(node.rest)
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


def _top_level_defined_names(tree: ast.Module) -> list[str]:
    """Names statically bound in module globals (not deleted), so PEP 562 __getattr__ never runs for them."""
    defined: set[str] = set()
    deleted: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Del):
            deleted.add(node.id)
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    defined.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.value is not None:
                defined.add(stmt.target.id)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                defined.add(alias.asname or alias.name.partition(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    defined.add(alias.asname or alias.name)
    return sorted(defined - deleted)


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
    lazy_defined: list[str] = []
    authorized_lazy_call: ast.Call | None = None
    verified = _lazy_export_table(package, nodes, parents, tree)
    if verified is not None:
        lazy_table, authorized_lazy_call = verified
        lazy_defined = [
            sym
            for sym in _top_level_defined_names(tree)
            if sym not in lazy_table and sym != "__getattr__"
        ]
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
                pairs = registry_command_map(tree, argument)
                if pairs is None:
                    add("unsafe")
                else:
                    add("registry", pairs)
            else:
                add("unsafe")
    lazy_entrypoint: str | None = None
    if name == CLI_MAIN and _is_verified_lazy_main(tree, nodes):
        lazy_entrypoint = "main"
    elif name == CLI_PARSER and _is_verified_lazy_parser(tree, nodes):
        lazy_entrypoint = "parser"
    elif name == CLI_HELPERS and _is_verified_cli_helpers(tree, nodes):
        lazy_entrypoint = "cli_helpers"
    elif name == IN_PROCESS_CLI and _is_verified_in_process_cli(tree):
        lazy_entrypoint = "in_process_cli"
    elif name == VCF_CLI_HELPERS and _is_verified_vcf_cli_helpers(tree):
        lazy_entrypoint = "vcf_cli_helpers"
    cli_groups: list[str] | None = None
    local_cli_wrappers: dict[str, str] = {}
    verified_cli_boundaries: list[str] = []
    if name not in CLI_BOUNDARY:
        cli_groups, local_cli_wrappers, verified_cli_boundaries = _scan_cli_groups(
            name,
            package,
            tree,
            nodes,
            parents,
            shadowed_names,
            names_by_id,
            dynamic_names=dynamic_names,
            builtin_names=builtin_names,
        )
    return {
        "ops": [
            [
                kind,
                [
                    value[0],
                    list(value[1]) if isinstance(value[1], tuple) else value[1],
                ]
                if kind == "bound_module"
                else (
                    [list(item) for item in value]
                    if kind == "registry"
                    else (list(value) if isinstance(value, tuple) else value)
                ),
            ]
            for kind, value in ops
        ],
        "strings": sorted(strings),
        "lazy_exports": lazy_table,
        "lazy_defined": lazy_defined,
        "module_exports": [list(entry) for entry in module_exports],
        "lazy_cli_entrypoint": lazy_entrypoint,
        "cli_groups": cli_groups,
        "local_cli_wrappers": local_cli_wrappers,
        "verified_cli_boundaries": verified_cli_boundaries,
        "overrides_monkeypatch_fixture": _overrides_monkeypatch_fixture(tree),
    }


def _is_build_parser_call(call: ast.Call) -> bool:
    func = call.func
    return (isinstance(func, ast.Name) and func.id == "build_parser") or (
        isinstance(func, ast.Attribute) and func.attr == "build_parser"
    )


def _is_lazy_true_build_parser(call: ast.Call) -> bool:
    if call.args or len(call.keywords) != 1:
        return False
    kw = call.keywords[0]
    return (
        kw.arg == "lazy"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is True
    )


def _mutated_or_rebound_names(
    nodes: list[ast.AST], shadowed: set[str]
) -> tuple[set[str], dict[str, int]]:
    """Collect names rebound, deleted, pattern/except-bound, or attribute-written, plus import counts."""
    rebound: set[str] = set(shadowed)
    import_counts: dict[str, int] = {}
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            rebound.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            root: ast.AST = node.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                rebound.add(root.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            rebound.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            rebound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            rebound.add(node.rest)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.partition(".")[0]
                import_counts[local] = import_counts.get(local, 0) + 1
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    local = alias.asname or alias.name
                    import_counts[local] = import_counts.get(local, 0) + 1
    return rebound, import_counts


def _unconditional_top_level_aliases(
    tree: ast.Module,
    nodes: list[ast.AST],
    target_mod: str,
    shadowed: set[str],
) -> set[str]:
    """Return top-level ``import <target_mod> [as alias]`` names never rebound, deleted, shadowed, or attr-written."""
    rebound, import_counts = _mutated_or_rebound_names(nodes, shadowed)
    aliases: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == target_mod:
                    local = alias.asname or target_mod
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        aliases.add(local)
    return aliases


def _unconditional_patch_bindings(
    tree: ast.Module,
    nodes: list[ast.AST],
    shadowed: set[str],
) -> tuple[set[str], set[str], set[str]]:
    """Return unshadowed, never-rebound, never-attr-written top-level ``(patch_funcs, mock_mods, unittest_mods)``."""
    rebound, import_counts = _mutated_or_rebound_names(nodes, shadowed)
    patch_funcs: set[str] = set()
    mock_mods: set[str] = set()
    unittest_mods: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0:
            if stmt.module == "unittest.mock":
                for alias in stmt.names:
                    if alias.name == "patch":
                        local = alias.asname or "patch"
                        if local not in rebound and import_counts.get(local, 0) == 1:
                            patch_funcs.add(local)
            elif stmt.module == "unittest":
                for alias in stmt.names:
                    if alias.name == "mock":
                        local = alias.asname or "mock"
                        if local not in rebound and import_counts.get(local, 0) == 1:
                            mock_mods.add(local)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "unittest.mock" and alias.asname is not None:
                    local = alias.asname
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        mock_mods.add(local)
                elif alias.name == "unittest":
                    local = alias.asname or "unittest"
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        unittest_mods.add(local)
    return patch_funcs, mock_mods, unittest_mods


def _is_verified_patch_receiver(
    receiver: ast.AST,
    patch_funcs: set[str],
    mock_mods: set[str],
    unittest_mods: set[str],
) -> bool:
    """True ONLY when ``receiver`` is an unconditionally imported ``unittest.mock.patch``."""
    if isinstance(receiver, ast.Name) and receiver.id in patch_funcs:
        return True
    if (
        isinstance(receiver, ast.Attribute)
        and receiver.attr == "patch"
        and isinstance(receiver.value, ast.Name)
        and receiver.value.id in mock_mods
    ):
        return True
    return (
        isinstance(receiver, ast.Attribute)
        and receiver.attr == "patch"
        and isinstance(receiver.value, ast.Attribute)
        and receiver.value.attr == "mock"
        and isinstance(receiver.value.value, ast.Name)
        and receiver.value.value.id in unittest_mods
    )


def _is_sys_argv_slice(expr: ast.AST, sys_aliases: set[str]) -> bool:
    """True ONLY for exact ``sys.argv[1:]`` using an unshadowed ``import sys`` binding."""
    return (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.value, ast.Attribute)
        and expr.value.attr == "argv"
        and isinstance(expr.value.value, ast.Name)
        and expr.value.value.id in sys_aliases
        and isinstance(expr.slice, ast.Slice)
        and isinstance(expr.slice.lower, ast.Constant)
        and expr.slice.lower.value == 1
        and expr.slice.upper is None
        and expr.slice.step is None
    )


def _is_argv_passthrough_expr(
    expr: ast.AST, param_name: str, sys_aliases: set[str]
) -> bool:
    """True when ``expr`` derives tokens strictly from ``param_name`` (or ``sys.argv[1:]`` when None)."""
    if isinstance(expr, ast.Name) and expr.id == param_name:
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in {"list", "tuple"}
        and len(expr.args) == 1
        and not expr.keywords
    ):
        inner = expr.args[0]
        if isinstance(inner, ast.Name) and inner.id == param_name:
            return True
        if (
            isinstance(inner, ast.BoolOp)
            and isinstance(inner.op, ast.Or)
            and len(inner.values) == 2
            and isinstance(inner.values[0], ast.Name)
            and inner.values[0].id == param_name
            and isinstance(inner.values[1], (ast.List, ast.Tuple))
            and not inner.values[1].elts
        ):
            return True
        if (
            isinstance(inner, ast.IfExp)
            and isinstance(inner.test, ast.Compare)
            and isinstance(inner.test.left, ast.Name)
            and inner.test.left.id == param_name
            and len(inner.test.ops) == 1
            and isinstance(inner.test.ops[0], ast.Is)
            and len(inner.test.comparators) == 1
            and isinstance(inner.test.comparators[0], ast.Constant)
            and inner.test.comparators[0].value is None
            and _is_sys_argv_slice(inner.body, sys_aliases)
            and isinstance(inner.orelse, ast.Name)
            and inner.orelse.id == param_name
        ):
            return True
    return False


def _non_name_binding(node: ast.AST) -> str | None:
    """Return the bound identifier for AST nodes that bind without an ``ast.Name(Store)``."""
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _is_non_name_rebind(node: ast.AST, target: str) -> bool:
    """Return True if ``node`` binds ``target`` via pattern capture, except, or import."""
    if _non_name_binding(node) == target:
        return True
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        for alias in node.names:
            bound = alias.asname or alias.name.split(".", 1)[0]
            if bound == target:
                return True
    return False


def _is_verified_lazy_main(tree: ast.Module, nodes: list[ast.AST]) -> bool:
    """Verify wgsextract_cli.main builds its parser lazily and passes caller argv directly."""
    funcs = {stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.FunctionDef)}
    main_fn = funcs.get("main")
    if main_fn is None or not main_fn.args.args:
        return False
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    shadowed, _ = _index_name_uses(nodes, parents)
    sys_aliases = _unconditional_top_level_aliases(tree, nodes, "sys", shadowed)
    seen_lazy = False
    parse_calls: list[ast.Call] = []
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module in {
            COMMAND_REGISTRY,
            "commands.registry",
        }:
            return False
        if isinstance(node, ast.Name) and node.id in {
            "COMMAND_MODULES",
            "command_loader",
        }:
            return False
        if isinstance(node, ast.Attribute) and node.attr == "command_loader":
            return False
        if isinstance(node, ast.Call):
            if _is_build_parser_call(node):
                if not _is_lazy_true_build_parser(node):
                    return False
                seen_lazy = True
            elif isinstance(node.func, ast.Name) and node.func.id == "parse_args":
                if len(node.args) != 3 or node.keywords:
                    return False
                parse_calls.append(node)
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id in {"import_module", "__import__"}
            ) or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"import_module", "__import__"}
            ):
                return False
    if not (seen_lazy and parse_calls):
        return False
    # Verify every parse_args(..., ..., arg2) passes caller's argv (not a hardcoded literal).
    main_argv_param = main_fn.args.args[0].arg
    for pcall in parse_calls:
        enclosing = _enclosing_function(pcall, parents)
        if not isinstance(enclosing, ast.FunctionDef) or not enclosing.args.args:
            return False
        argv_param = enclosing.args.args[0].arg
        if any(
            (
                isinstance(sub, ast.Name)
                and sub.id == argv_param
                and isinstance(sub.ctx, (ast.Store, ast.Del))
            )
            or _is_non_name_rebind(sub, argv_param)
            for sub in ast.walk(enclosing)
        ):
            return False
        if enclosing is not main_fn:
            # Verify main() forwards its own argv parameter to this helper.
            fwd_calls = [
                sub
                for sub in ast.walk(main_fn)
                if isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == enclosing.name
            ]
            if not fwd_calls or not all(
                bool(c.args)
                and isinstance(c.args[0], ast.Name)
                and c.args[0].id == main_argv_param
                for c in fwd_calls
            ):
                return False
        arg2 = pcall.args[2]
        if _is_argv_passthrough_expr(arg2, argv_param, sys_aliases):
            continue
        if isinstance(arg2, ast.Name) and isinstance(arg2.ctx, ast.Load):
            tok_name = arg2.id
            stores: list[ast.Name] = []
            mutated = False
            for sub in ast.walk(enclosing):
                if _is_non_name_rebind(sub, tok_name):
                    mutated = True
                    break
                if isinstance(sub, ast.Name) and sub.id == tok_name:
                    if isinstance(sub.ctx, ast.Del):
                        mutated = True
                        break
                    if isinstance(sub.ctx, ast.Store):
                        stores.append(sub)
                    else:
                        lp = parents.get(sub)
                        if isinstance(
                            lp, (ast.Subscript, ast.Attribute, ast.AugAssign)
                        ):
                            mutated = True
                            break
            if mutated or len(stores) != 1:
                return False
            sp = parents.get(stores[0])
            if not (
                isinstance(sp, ast.Assign)
                and len(sp.targets) == 1
                and _is_argv_passthrough_expr(sp.value, argv_param, sys_aliases)
            ):
                return False
            continue
        return False
    return True


def _is_verified_lazy_parser(tree: ast.Module, nodes: list[ast.AST]) -> bool:
    """Verify wgsextract_cli.cli.parser only eagerly registers when lazy=False."""
    builders = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.FunctionDef) and stmt.name == "build_parser"
    ]
    if len(builders) != 1:
        return False
    fn = builders[0]
    has_lazy_param = any(
        arg.arg == "lazy" for arg in (*fn.args.args, *fn.args.kwonlyargs)
    )
    if not has_lazy_param:
        return False
    # `lazy` must never be reassigned or deleted inside build_parser.
    if any(
        (
            isinstance(sub, ast.Name)
            and sub.id == "lazy"
            and isinstance(sub.ctx, (ast.Store, ast.Del))
        )
        or _is_non_name_rebind(sub, "lazy")
        for sub in ast.walk(fn)
    ):
        return False
    # All references to COMMAND_MODULES outside build_parser must be only the import statement.
    builder_nodes = set(ast.walk(fn))
    for node in nodes:
        if (
            isinstance(node, ast.Name)
            and node.id == "COMMAND_MODULES"
            and node not in builder_nodes
        ):
            return False
    # Inside build_parser, COMMAND_MODULES may only be referenced inside `if lazy:`
    # (without calling .register/.load) or inside `else:` of `if lazy:`.
    lazy_ifs = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "lazy"
    ]
    if not lazy_ifs:
        return False
    then_nodes = {
        sub
        for if_node in lazy_ifs
        for sub in ast.walk(ast.Module(body=if_node.body, type_ignores=[]))
    }
    else_nodes = {
        sub
        for if_node in lazy_ifs
        for sub in ast.walk(ast.Module(body=if_node.orelse, type_ignores=[]))
    }
    # Verify the `if lazy:` branch never eagerly calls .register() or .load().
    for sub in then_nodes:
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr in {"register", "load"}
        ):
            return False
    cm_uses = [
        sub
        for sub in ast.walk(fn)
        if isinstance(sub, ast.Name) and sub.id == "COMMAND_MODULES"
    ]
    if not cm_uses:
        return False
    return all(u in then_nodes or u in else_nodes for u in cm_uses)


def _strip_docstring_and_imports(
    stmts: list[ast.stmt],
) -> tuple[list[ast.ImportFrom], list[ast.stmt]]:
    imports: list[ast.ImportFrom] = []
    body: list[ast.stmt] = []
    for idx, stmt in enumerate(stmts):
        if (
            idx == 0
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if isinstance(stmt, ast.ImportFrom):
            imports.append(stmt)
        else:
            body.append(stmt)
    return imports, body


def _is_verified_cli_helpers(tree: ast.Module, nodes: list[ast.AST]) -> bool:
    """Verify tests.cli_helpers matches the exact lazy CLI wrapper contract."""
    allowed_funcs = {
        "get_cli_command",
        "run_cli",
        "parse_wgsextract",
        "run_wgsextract",
    }
    funcs: dict[str, ast.FunctionDef] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef):
            if stmt.name not in allowed_funcs or stmt.name in funcs:
                return False
            funcs[stmt.name] = stmt
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        elif (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        else:
            return False
    if not funcs:
        return False
    # Verify get_cli_command() returns [sys.executable, "-m", "wgsextract_cli.main"].
    if (fn := funcs.get("get_cli_command")) is not None:
        if fn.args.args or fn.args.vararg or fn.args.kwonlyargs or fn.args.kwarg:
            return False
        imports, body = _strip_docstring_and_imports(fn.body)
        if imports or len(body) != 1 or not isinstance(body[0], ast.Return):
            return False
        ret = body[0].value
        if not (
            isinstance(ret, ast.List)
            and len(ret.elts) == 3
            and isinstance(ret.elts[1], ast.Constant)
            and ret.elts[1].value == "-m"
            and isinstance(ret.elts[2], ast.Constant)
            and ret.elts[2].value == CLI_MAIN
        ):
            return False
    # Verify run_cli(args, ...) invokes subprocess.run(get_cli_command() + args, ...).
    if (fn := funcs.get("run_cli")) is not None:
        if not fn.args.args:
            return False
        args_param = fn.args.args[0].arg
        imports, body = _strip_docstring_and_imports(fn.body)
        if imports or len(body) != 2:
            return False
        if not (
            isinstance(body[0], ast.Assign)
            and len(body[0].targets) == 1
            and isinstance(body[0].targets[0], ast.Name)
            and isinstance(body[0].value, ast.Call)
            and isinstance(body[0].value.func, ast.Attribute)
            and isinstance(body[0].value.func.value, ast.Name)
            and body[0].value.func.value.id == "subprocess"
            and body[0].value.func.attr == "run"
            and len(body[0].value.args) == 1
            and isinstance(body[0].value.args[0], ast.BinOp)
            and isinstance(body[0].value.args[0].op, ast.Add)
            and isinstance(body[0].value.args[0].left, ast.Call)
            and isinstance(body[0].value.args[0].left.func, ast.Name)
            and body[0].value.args[0].left.func.id == "get_cli_command"
            and not body[0].value.args[0].left.args
            and isinstance(body[0].value.args[0].right, ast.Name)
            and body[0].value.args[0].right.id == args_param
            and isinstance(body[1], ast.Return)
        ):
            return False

    def _is_lazy_parse_call(call: ast.AST, vararg_name: str) -> bool:
        return (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "parse_args"
            and not call.keywords
            and len(call.args) == 2
            and isinstance(call.args[0], ast.Starred)
            and isinstance(call.args[0].value, ast.Call)
            and _is_build_parser_call(call.args[0].value)
            and _is_lazy_true_build_parser(call.args[0].value)
            and isinstance(call.args[1], ast.Call)
            and isinstance(call.args[1].func, ast.Name)
            and call.args[1].func.id == "list"
            and len(call.args[1].args) == 1
            and not call.args[1].keywords
            and isinstance(call.args[1].args[0], ast.Name)
            and call.args[1].args[0].id == vararg_name
        )

    def _is_parser_import(imports: list[ast.ImportFrom]) -> bool:
        return (
            len(imports) == 1
            and imports[0].module == CLI_PARSER
            and imports[0].level == 0
            and {a.name for a in imports[0].names} == {"build_parser", "parse_args"}
            and all(a.asname is None for a in imports[0].names)
        )

    # Verify parse_wgsextract(*argv) -> return parse_args(*build_parser(lazy=True), list(argv)).
    if (fn := funcs.get("parse_wgsextract")) is not None:
        if (
            fn.args.vararg is None
            or fn.args.args
            or fn.args.posonlyargs
            or fn.args.kwonlyargs
            or fn.args.kwarg
        ):
            return False
        vname = fn.args.vararg.arg
        imports, body = _strip_docstring_and_imports(fn.body)
        if (
            not _is_parser_import(imports)
            or len(body) != 1
            or not isinstance(body[0], ast.Return)
            or body[0].value is None
            or not _is_lazy_parse_call(body[0].value, vname)
        ):
            return False
    # Verify run_wgsextract(*argv) -> args, _ = parse_args(*build_parser(lazy=True), list(argv)); args.func(args).
    if (fn := funcs.get("run_wgsextract")) is not None:
        if (
            fn.args.vararg is None
            or fn.args.args
            or fn.args.posonlyargs
            or fn.args.kwonlyargs
            or fn.args.kwarg
        ):
            return False
        vname = fn.args.vararg.arg
        imports, body = _strip_docstring_and_imports(fn.body)
        if not _is_parser_import(imports) or len(body) != 2:
            return False
        if not (
            isinstance(body[0], ast.Assign)
            and len(body[0].targets) == 1
            and isinstance(body[0].targets[0], ast.Tuple)
            and len(body[0].targets[0].elts) == 2
            and isinstance(body[0].targets[0].elts[0], ast.Name)
            and _is_lazy_parse_call(body[0].value, vname)
        ):
            return False
        args_var = body[0].targets[0].elts[0].id
        if not (
            isinstance(body[1], ast.Expr)
            and isinstance(body[1].value, ast.Call)
            and isinstance(body[1].value.func, ast.Attribute)
            and isinstance(body[1].value.func.value, ast.Name)
            and body[1].value.func.value.id == args_var
            and body[1].value.func.attr == "func"
            and len(body[1].value.args) == 1
            and not body[1].value.keywords
            and isinstance(body[1].value.args[0], ast.Name)
            and body[1].value.args[0].id == args_var
        ):
            return False
    return True


def _is_verified_in_process_cli(tree: ast.Module) -> bool:
    """Verify tests.fakes.in_process_cli dispatches run_cli_in_process via wgsextract_cli.main."""
    funcs = {stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.FunctionDef)}
    fn = funcs.get("run_cli_in_process")
    if fn is None or not fn.args.args:
        return False
    args_param = fn.args.args[0].arg
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_build_parser_call(node):
            return False
        if isinstance(node, ast.Name) and node.id == "COMMAND_MODULES":
            return False
    # Verify run_cli_in_process imports `from wgsextract_cli import main as <alias>`,
    # cleans `args` with `_strip_parent_pid(args)` into `cleaned_argv`, and dispatches
    # `cli_main_mod.main` only with `cleaned_argv`.
    main_aliases: set[str] = set()
    cleaned_vars: set[str] = set()
    main_calls: list[ast.Call] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.ImportFrom) and node.module == APP_PACKAGE:
            for alias in node.names:
                if alias.name == "main":
                    main_aliases.add(alias.asname or alias.name)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Tuple)
            and len(node.targets[0].elts) == 2
            and isinstance(node.targets[0].elts[0], ast.Name)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "_strip_parent_pid"
            and len(node.value.args) == 1
            and isinstance(node.value.args[0], ast.Name)
            and node.value.args[0].id == args_param
        ):
            cleaned_vars.add(node.targets[0].elts[0].id)
        elif isinstance(node, ast.Call):
            # ctx.run(cli_main_mod.main, cleaned_argv, ...)
            if (
                len(node.args) >= 2
                and isinstance(node.args[0], ast.Attribute)
                and node.args[0].attr == "main"
                and isinstance(node.args[0].value, ast.Name)
                and node.args[0].value.id in main_aliases
            ):
                main_calls.append(node)
    if not main_aliases or not cleaned_vars or not main_calls:
        return False
    return all(
        isinstance(c.args[1], ast.Name) and c.args[1].id in cleaned_vars
        for c in main_calls
    )


_VCF_TRUSTED_HELPERS = frozenset(
    {
        "_real_build_parser",
        "_cached_parser_for",
        "cached_lazy_parser",
        "cached_eager_parser",
        "install_cached_build_parser",
        "fast_run_wgsextract",
        "fast_parse_and_dispatch",
    }
)


def _verified_functools_cache_bindings(
    tree: ast.Module,
) -> tuple[set[str], set[str], set[str]]:
    """Return unshadowed, never-rebound top-level ``(functools_mods, cache_fns, lru_cache_fns)``."""
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    shadowed, _ = _index_name_uses(nodes, parents)
    rebound, import_counts = _mutated_or_rebound_names(nodes, shadowed)
    functools_mods: set[str] = set()
    cache_fns: set[str] = set()
    lru_cache_fns: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "functools":
                    local = alias.asname or "functools"
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        functools_mods.add(local)
        elif (
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module == "functools"
        ):
            for alias in stmt.names:
                if alias.name == "cache":
                    local = alias.asname or "cache"
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        cache_fns.add(local)
                elif alias.name == "lru_cache":
                    local = alias.asname or "lru_cache"
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        lru_cache_fns.add(local)
    return functools_mods, cache_fns, lru_cache_fns


def _is_verified_cache_decorator(
    decorator: ast.expr,
    functools_mods: set[str],
    cache_fns: set[str],
    lru_cache_fns: set[str],
) -> bool:
    """Accept only verified ``@functools.cache`` / ``@cache`` / ``@functools.lru_cache(...)``."""
    if isinstance(decorator, ast.Name):
        return decorator.id in cache_fns or decorator.id in lru_cache_fns
    if (
        isinstance(decorator, ast.Attribute)
        and isinstance(decorator.value, ast.Name)
        and decorator.value.id in functools_mods
        and decorator.attr in {"cache", "lru_cache"}
    ):
        return True
    if isinstance(decorator, ast.Call):
        func = decorator.func
        is_lru = (isinstance(func, ast.Name) and func.id in lru_cache_fns) or (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in functools_mods
            and func.attr == "lru_cache"
        )
        if not is_lru:
            return False
        literal_ok = (int, bool, type(None))
        return all(
            isinstance(arg, ast.Constant) and isinstance(arg.value, literal_ok)
            for arg in decorator.args
        ) and all(
            kw.arg in {"maxsize", "typed"}
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, literal_ok)
            for kw in decorator.keywords
        )
    return False


def _has_no_trusted_helper_rebindings(
    tree: ast.Module, funcs: dict[str, ast.FunctionDef]
) -> bool:
    """Reject duplicate definitions, rebindings, deletions, or imports of trusted VCF helpers."""
    top_defs: dict[str, int] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name in _VCF_TRUSTED_HELPERS:
            top_defs[stmt.name] = top_defs.get(stmt.name, 0) + 1
            if top_defs[stmt.name] > 1:
                return False
    seen_defs: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in _VCF_TRUSTED_HELPERS:
                seen_defs[node.name] = seen_defs.get(node.name, 0) + 1
                if funcs.get(node.name) is not node:
                    return False
        elif isinstance(node, ast.arg):
            if node.arg in _VCF_TRUSTED_HELPERS:
                return False
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.id in _VCF_TRUSTED_HELPERS:
                return False
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            if any(name in _VCF_TRUSTED_HELPERS for name in node.names):
                return False
        else:
            for name in _VCF_TRUSTED_HELPERS:
                if _is_non_name_rebind(node, name):
                    return False
    return all(count == 1 for count in seen_defs.values())


def _is_verified_real_build_parser_getter(
    funcs: dict[str, ast.FunctionDef],
    functools_mods: set[str],
    cache_fns: set[str],
    lru_cache_fns: set[str],
) -> bool:
    """Verify ``_real_build_parser()`` is an unshadowed 0-arg getter for ``cli.parser.build_parser``."""
    rbp = funcs.get("_real_build_parser")
    if rbp is None:
        return False
    if not all(
        _is_verified_cache_decorator(dec, functools_mods, cache_fns, lru_cache_fns)
        for dec in rbp.decorator_list
    ):
        return False
    if (
        rbp.args.posonlyargs
        or rbp.args.args
        or rbp.args.kwonlyargs
        or rbp.args.vararg is not None
        or rbp.args.kwarg is not None
    ):
        return False
    imports, body = _strip_docstring_and_imports(rbp.body)
    if (
        len(imports) != 1
        or imports[0].level != 0
        or len(imports[0].names) != 1
        or len(body) != 1
        or not isinstance(body[0], ast.Return)
        or rbp.body[-1] is not body[0]
    ):
        return False
    imp = imports[0]
    alias = imp.names[0]
    local = alias.asname or alias.name
    ret = body[0].value
    if imp.module == f"{APP_PREFIX}cli" and alias.name == "parser":
        return (
            isinstance(ret, ast.Attribute)
            and ret.attr == "build_parser"
            and isinstance(ret.value, ast.Name)
            and ret.value.id == local
        )
    if imp.module == CLI_PARSER and alias.name == "build_parser":
        return isinstance(ret, ast.Name) and ret.id == local
    return False


def _is_real_build_parser_invocation(node: ast.Call) -> bool:
    """True for ``_real_build_parser()(...)``."""
    return (
        isinstance(node.func, ast.Call)
        and isinstance(node.func.func, ast.Name)
        and node.func.func.id == "_real_build_parser"
        and not node.func.args
        and not node.func.keywords
    )


def _is_verified_direct_build_parser_call(
    tree: ast.Module,
    cpf: ast.FunctionDef,
    cpf_imports: list[ast.ImportFrom],
    ret_call: ast.Call,
) -> bool:
    """Verify ``ret_call`` invokes an unshadowed ``wgsextract_cli.cli.parser.build_parser`` binding."""
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    shadowed, _ = _index_name_uses(nodes, parents)
    rebound, import_counts = _mutated_or_rebound_names(nodes, shadowed)
    bp_fns: set[str] = set()
    parser_mods: set[str] = set()
    for imp in cpf_imports:
        if imp.level != 0:
            return False
        if imp.module == CLI_PARSER:
            for alias in imp.names:
                if alias.name != "build_parser":
                    return False
                local = alias.asname or "build_parser"
                if local not in rebound and import_counts.get(local, 0) == 1:
                    bp_fns.add(local)
        elif imp.module == f"{APP_PREFIX}cli":
            for alias in imp.names:
                if alias.name != "parser":
                    return False
                local = alias.asname or "parser"
                if local not in rebound and import_counts.get(local, 0) == 1:
                    parser_mods.add(local)
        else:
            return False
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0:
            if stmt.module == CLI_PARSER:
                for alias in stmt.names:
                    if alias.name == "build_parser":
                        local = alias.asname or "build_parser"
                        if local not in rebound and import_counts.get(local, 0) == 1:
                            bp_fns.add(local)
            elif stmt.module == f"{APP_PREFIX}cli":
                for alias in stmt.names:
                    if alias.name == "parser":
                        local = alias.asname or "parser"
                        if local not in rebound and import_counts.get(local, 0) == 1:
                            parser_mods.add(local)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == CLI_PARSER and alias.asname is not None:
                    local = alias.asname
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        parser_mods.add(local)
    # Reject any local `import` statement inside _cached_parser_for.
    if any(isinstance(sub, ast.Import) for sub in ast.walk(cpf)):
        return False
    func = ret_call.func
    if isinstance(func, ast.Name):
        return func.id in bp_fns
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "build_parser"
        and isinstance(func.value, ast.Name)
        and func.value.id in parser_mods
    )


def _is_verified_cached_parser_wrapper(
    fn: ast.FunctionDef,
    cpf: ast.FunctionDef,
    pos_params: list[str],
    regular_params: list[str],
    kwonly_params: list[str],
    *,
    expected_lazy: bool,
) -> bool:
    """Verify a 0-arg undecorated wrapper returns ``_cached_parser_for(..., lazy=expected_lazy)``."""
    if (
        fn.decorator_list
        or fn.args.posonlyargs
        or fn.args.args
        or fn.args.kwonlyargs
        or fn.args.vararg is not None
        or fn.args.kwarg is not None
    ):
        return False
    imports, body = _strip_docstring_and_imports(fn.body)
    if (
        imports
        or len(body) != 1
        or not isinstance(body[0], ast.Return)
        or fn.body[-1] is not body[0]
        or not isinstance(body[0].value, ast.Call)
    ):
        return False
    call = body[0].value
    if not (
        isinstance(call.func, ast.Name)
        and call.func.id == "_cached_parser_for"
        and not any(isinstance(arg, ast.Starred) for arg in call.args)
        and len(call.args) <= len(pos_params)
    ):
        return False
    bound_args: dict[str, ast.expr] = dict(zip(pos_params, call.args, strict=False))
    allowed_kw_params = set(regular_params) | set(kwonly_params)
    for kw in call.keywords:
        if kw.arg is None or kw.arg not in allowed_kw_params or kw.arg in bound_args:
            return False
        bound_args[kw.arg] = kw.value
    required_pos = set(pos_params[: len(pos_params) - len(cpf.args.defaults)])
    required_kwonly = {
        arg.arg
        for arg, default in zip(cpf.args.kwonlyargs, cpf.args.kw_defaults, strict=True)
        if default is None
    }
    if not (required_pos | required_kwonly) <= set(bound_args):
        return False
    lazy_bound = bound_args.get("lazy")
    return isinstance(lazy_bound, ast.Constant) and lazy_bound.value is expected_lazy


def _is_verified_install_cached_build_parser(fn: ast.FunctionDef) -> bool:
    """Verify install_cached_build_parser(monkeypatch) transparently preserves lazy."""
    if (
        fn.decorator_list
        or fn.args.posonlyargs
        or len(fn.args.args) != 1
        or fn.args.defaults
        or fn.args.kwonlyargs
        or fn.args.vararg is not None
        or fn.args.kwarg is not None
    ):
        return False
    mp_name = fn.args.args[0].arg
    imports, body = _strip_docstring_and_imports(fn.body)
    if len(imports) != 1 or len(body) != 3 or fn.body[-1] is not body[2]:
        return False
    if any(isinstance(sub, ast.Import) for sub in ast.walk(fn)):
        return False
    if any(
        isinstance(sub, ast.ImportFrom) and sub is not imports[0]
        for sub in ast.walk(fn)
    ):
        return False
    imp = imports[0]
    if not (
        imp.level == 0
        and imp.module == f"{APP_PREFIX}cli"
        and len(imp.names) == 1
        and imp.names[0].name == "parser"
    ):
        return False
    parser_local = imp.names[0].asname or imp.names[0].name
    if parser_local == mp_name:
        return False
    # Reject any rebinding/deletion of mp_name or parser_local inside fn.
    for sub in ast.walk(fn):
        if sub is imp:
            continue
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            if sub.id in {mp_name, parser_local}:
                return False
        elif _is_non_name_rebind(sub, mp_name) or _is_non_name_rebind(
            sub, parser_local
        ):
            return False
    # Statement 0: _real_build_parser()
    s0, s1, s2 = body
    if not (
        isinstance(s0, ast.Expr)
        and isinstance(s0.value, ast.Call)
        and isinstance(s0.value.func, ast.Name)
        and s0.value.func.id == "_real_build_parser"
        and not s0.value.args
        and not s0.value.keywords
    ):
        return False
    # Statement 1: def _cached(*, lazy: bool = False): return cached_lazy_parser() if lazy else cached_eager_parser()
    if not (
        isinstance(s1, ast.FunctionDef)
        and s1.name not in {mp_name, parser_local}
        and not s1.decorator_list
        and not s1.args.posonlyargs
        and not s1.args.args
        and len(s1.args.kwonlyargs) == 1
        and s1.args.kwonlyargs[0].arg == "lazy"
        and len(s1.args.kw_defaults) == 1
        and isinstance(s1.args.kw_defaults[0], ast.Constant)
        and s1.args.kw_defaults[0].value is False
        and s1.args.vararg is None
        and s1.args.kwarg is None
    ):
        return False
    c_imports, c_body = _strip_docstring_and_imports(s1.body)
    if (
        c_imports
        or len(c_body) != 1
        or not isinstance(c_body[0], ast.Return)
        or s1.body[-1] is not c_body[0]
        or not isinstance(c_body[0].value, ast.IfExp)
    ):
        return False
    ifexp = c_body[0].value
    if not (
        isinstance(ifexp.test, ast.Name)
        and ifexp.test.id == "lazy"
        and isinstance(ifexp.body, ast.Call)
        and isinstance(ifexp.body.func, ast.Name)
        and ifexp.body.func.id == "cached_lazy_parser"
        and not ifexp.body.args
        and not ifexp.body.keywords
        and isinstance(ifexp.orelse, ast.Call)
        and isinstance(ifexp.orelse.func, ast.Name)
        and ifexp.orelse.func.id == "cached_eager_parser"
        and not ifexp.orelse.args
        and not ifexp.orelse.keywords
    ):
        return False
    # Statement 2: monkeypatch.setattr(cli_parser, "build_parser", _cached)
    return (
        isinstance(s2, ast.Expr)
        and isinstance(s2.value, ast.Call)
        and isinstance(s2.value.func, ast.Attribute)
        and isinstance(s2.value.func.value, ast.Name)
        and s2.value.func.value.id == mp_name
        and s2.value.func.attr == "setattr"
        and len(s2.value.args) == 3
        and not s2.value.keywords
        and isinstance(s2.value.args[0], ast.Name)
        and s2.value.args[0].id == parser_local
        and isinstance(s2.value.args[1], ast.Constant)
        and s2.value.args[1].value == "build_parser"
        and isinstance(s2.value.args[2], ast.Name)
        and s2.value.args[2].id == s1.name
    )


def _has_only_constant_defaults(fn: ast.FunctionDef) -> bool:
    """Reject executable parameter default expressions (e.g. ``lazy=other.build_parser()``)."""
    return all(isinstance(d, ast.Constant) for d in fn.args.defaults) and all(
        d is None or isinstance(d, ast.Constant) for d in fn.args.kw_defaults
    )


def _is_verified_vcf_cli_helpers(tree: ast.Module) -> bool:
    """Verify tests._vcf_cli_helpers lazy parser/dispatch wrappers match the exact contract."""
    funcs = {stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.FunctionDef)}
    for required in (
        "_cached_parser_for",
        "cached_lazy_parser",
        "fast_run_wgsextract",
        "fast_parse_and_dispatch",
    ):
        if required not in funcs:
            return False
    if any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "*" for alias in node.names)
        for node in ast.walk(tree)
    ):
        return False
    if not _has_no_trusted_helper_rebindings(tree, funcs):
        return False
    for helper_name in _VCF_TRUSTED_HELPERS:
        if helper_name in funcs and not _has_only_constant_defaults(funcs[helper_name]):
            return False
    functools_mods, cache_fns, lru_cache_fns = _verified_functools_cache_bindings(tree)
    # _cached_parser_for must use only verified cache decorators and no *args/**kwargs.
    cpf = funcs["_cached_parser_for"]
    if not all(
        _is_verified_cache_decorator(dec, functools_mods, cache_fns, lru_cache_fns)
        for dec in cpf.decorator_list
    ):
        return False
    if cpf.args.vararg is not None or cpf.args.kwarg is not None:
        return False
    posonly_params = [arg.arg for arg in cpf.args.posonlyargs]
    regular_params = [arg.arg for arg in cpf.args.args]
    pos_params = posonly_params + regular_params
    kwonly_params = [arg.arg for arg in cpf.args.kwonlyargs]
    if "lazy" not in set(pos_params) | set(kwonly_params) or any(
        (
            isinstance(sub, ast.Name)
            and sub.id == "lazy"
            and isinstance(sub.ctx, (ast.Store, ast.Del))
        )
        or _is_non_name_rebind(sub, "lazy")
        for sub in ast.walk(cpf)
    ):
        return False
    # Verify the actual return statement directly returns build_parser(lazy=lazy)
    # or _real_build_parser()(lazy=lazy), with only benign `del ...` before it.
    cpf_imports, cpf_body = _strip_docstring_and_imports(cpf.body)
    if (
        not cpf_body
        or not all(isinstance(stmt, ast.Delete) for stmt in cpf_body[:-1])
        or not isinstance(cpf_body[-1], ast.Return)
        or cpf.body[-1] is not cpf_body[-1]
        or not isinstance(cpf_body[-1].value, ast.Call)
    ):
        return False
    ret_call = cpf_body[-1].value
    if not (
        not ret_call.args
        and len(ret_call.keywords) == 1
        and ret_call.keywords[0].arg == "lazy"
        and isinstance(ret_call.keywords[0].value, ast.Name)
        and ret_call.keywords[0].value.id == "lazy"
    ):
        return False
    has_verified_real = False
    if "_real_build_parser" in funcs:
        has_verified_real = _is_verified_real_build_parser_getter(
            funcs, functools_mods, cache_fns, lru_cache_fns
        )
        if not has_verified_real:
            return False
    if _is_real_build_parser_invocation(ret_call):
        if cpf_imports or not has_verified_real:
            return False
        rbp_names = [
            sub
            for sub in ast.walk(cpf)
            if isinstance(sub, ast.Name) and sub.id == "_real_build_parser"
        ]
        if len(rbp_names) != 1:
            return False
    elif not _is_verified_direct_build_parser_call(tree, cpf, cpf_imports, ret_call):
        return False
    # cached_lazy_parser() must be undecorated, 0-arg, and bind lazy=True.
    if not _is_verified_cached_parser_wrapper(
        funcs["cached_lazy_parser"],
        cpf,
        pos_params,
        regular_params,
        kwonly_params,
        expected_lazy=True,
    ):
        return False
    if "cached_eager_parser" in funcs and not _is_verified_cached_parser_wrapper(
        funcs["cached_eager_parser"],
        cpf,
        pos_params,
        regular_params,
        kwonly_params,
        expected_lazy=False,
    ):
        return False
    if "install_cached_build_parser" in funcs and not (
        has_verified_real
        and "cached_eager_parser" in funcs
        and _is_verified_install_cached_build_parser(
            funcs["install_cached_build_parser"]
        )
    ):
        return False
    # fast_run_wgsextract(*argv) -> parse_args(*cached_lazy_parser(), list(argv)); args.func(args).
    frw = funcs["fast_run_wgsextract"]
    if (
        frw.decorator_list
        or frw.args.posonlyargs
        or frw.args.args
        or frw.args.kwonlyargs
        or frw.args.vararg is None
        or frw.args.kwarg is not None
    ):
        return False
    frw_vname = frw.args.vararg.arg
    _, frw_body = _strip_docstring_and_imports(frw.body)
    if (
        len(frw_body) != 2
        or frw.body[-1] is not frw_body[-1]
        or not isinstance(frw_body[0], ast.Assign)
        or not isinstance(frw_body[0].value, ast.Call)
        or not (
            isinstance(frw_body[0].value.func, ast.Name)
            and frw_body[0].value.func.id == "parse_args"
            and len(frw_body[0].value.args) == 2
            and isinstance(frw_body[0].value.args[0], ast.Starred)
            and isinstance(frw_body[0].value.args[0].value, ast.Call)
            and isinstance(frw_body[0].value.args[0].value.func, ast.Name)
            and frw_body[0].value.args[0].value.func.id == "cached_lazy_parser"
            and isinstance(frw_body[0].value.args[1], ast.Call)
            and isinstance(frw_body[0].value.args[1].func, ast.Name)
            and frw_body[0].value.args[1].func.id == "list"
            and len(frw_body[0].value.args[1].args) == 1
            and isinstance(frw_body[0].value.args[1].args[0], ast.Name)
            and frw_body[0].value.args[1].args[0].id == frw_vname
        )
    ):
        return False
    # fast_parse_and_dispatch(argv) -> parse_args(*cached_lazy_parser(), list(argv)); dispatch_command(args, explicit).
    fpd = funcs["fast_parse_and_dispatch"]
    if (
        fpd.decorator_list
        or fpd.args.posonlyargs
        or len(fpd.args.args) != 1
        or fpd.args.defaults
        or fpd.args.kwonlyargs
        or fpd.args.vararg is not None
        or fpd.args.kwarg is not None
    ):
        return False
    fpd_pname = fpd.args.args[0].arg
    _, fpd_body = _strip_docstring_and_imports(fpd.body)
    if (
        len(fpd_body) != 2
        or fpd.body[-1] is not fpd_body[-1]
        or not isinstance(fpd_body[0], ast.Assign)
        or not isinstance(fpd_body[0].value, ast.Call)
        or not (
            isinstance(fpd_body[0].value.func, ast.Name)
            and fpd_body[0].value.func.id == "parse_args"
            and len(fpd_body[0].value.args) == 2
            and isinstance(fpd_body[0].value.args[0], ast.Starred)
            and isinstance(fpd_body[0].value.args[0].value, ast.Call)
            and isinstance(fpd_body[0].value.args[0].value.func, ast.Name)
            and fpd_body[0].value.args[0].value.func.id == "cached_lazy_parser"
            and (
                (
                    isinstance(fpd_body[0].value.args[1], ast.Name)
                    and fpd_body[0].value.args[1].id == fpd_pname
                )
                or (
                    isinstance(fpd_body[0].value.args[1], ast.Call)
                    and isinstance(fpd_body[0].value.args[1].func, ast.Name)
                    and fpd_body[0].value.args[1].func.id == "list"
                    and len(fpd_body[0].value.args[1].args) == 1
                    and isinstance(fpd_body[0].value.args[1].args[0], ast.Name)
                    and fpd_body[0].value.args[1].args[0].id == fpd_pname
                )
            )
        )
    ):
        return False
    return True


def _enclosing_function(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def _resolve_local_unmutated_seq(
    name_node: ast.Name,
    parents: dict[ast.AST, ast.AST],
    safe_load_nodes: set[ast.Name],
    *,
    depth: int = 0,
) -> list[ast.AST] | None:
    """Resolve a single-assignment, provably unmutated local tuple/list variable."""
    if depth > 2:
        return None
    fn = _enclosing_function(name_node, parents)
    if fn is None:
        return None
    var_id = name_node.id
    param_names = {
        arg.arg
        for arg in (
            *fn.args.posonlyargs,
            *fn.args.args,
            *fn.args.kwonlyargs,
            *([fn.args.vararg] if fn.args.vararg else ()),
            *([fn.args.kwarg] if fn.args.kwarg else ()),
        )
    }
    if var_id in param_names:
        return None
    stores: list[ast.AST] = []
    loads: list[ast.Name] = []
    for sub in ast.walk(fn):
        if sub is not fn and isinstance(
            sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if sub.name == var_id:
                return None
        elif isinstance(sub, (ast.Global, ast.Nonlocal)) and var_id in sub.names:
            return None
        elif _is_non_name_rebind(sub, var_id):
            return None
        elif isinstance(sub, ast.Name) and sub.id == var_id:
            if isinstance(sub.ctx, ast.Del):
                return None
            if isinstance(sub.ctx, ast.Store):
                stores.append(sub)
            elif isinstance(sub.ctx, ast.Load):
                loads.append(sub)
    if len(stores) != 1:
        return None
    store_parent = parents.get(stores[0])
    if isinstance(store_parent, ast.Assign) and len(store_parent.targets) == 1:
        rhs = store_parent.value
    elif isinstance(store_parent, ast.AnnAssign) and store_parent.value is not None:
        rhs = store_parent.value
    else:
        return None
    if _enclosing_function(stores[0], parents) is not fn:
        return None
    is_immutable_tuple = isinstance(rhs, ast.Tuple)
    if not is_immutable_tuple:
        # For a list (or list concat), every Load in the function must be
        # provably non-mutating (no subscript, no attribute method like .append,
        # no AugAssign, and only consumed as a direct CLI argv or read-only == compare).
        for load_node in loads:
            lp = parents.get(load_node)
            if isinstance(lp, (ast.Subscript, ast.Attribute, ast.AugAssign)):
                return None
            if load_node in safe_load_nodes:
                continue
            if isinstance(lp, ast.Compare) and all(
                isinstance(op, (ast.Eq, ast.NotEq)) for op in lp.ops
            ):
                continue
            return None
    return _flatten_seq_expr(rhs, parents, safe_load_nodes, depth=depth + 1)


def _flatten_seq_expr(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
    safe_load_nodes: set[ast.Name],
    *,
    depth: int = 0,
) -> list[ast.AST] | None:
    """Flatten an inline list/tuple, `+` chain of known-length seqs, or provably unmutated local variable."""
    if isinstance(node, (ast.List, ast.Tuple)):
        expanded: list[ast.AST] = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name):
                sub = _resolve_local_unmutated_seq(
                    elt.value, parents, safe_load_nodes, depth=depth + 1
                )
                if sub is not None:
                    expanded.extend(sub)
                    continue
            expanded.append(elt)
        return expanded
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _flatten_seq_expr(node.left, parents, safe_load_nodes, depth=depth)
        if left is None:
            return None
        right = _flatten_seq_expr(node.right, parents, safe_load_nodes, depth=depth)
        if right is None:
            # Unknown-length concatenation operand (e.g. ["--config"] + prefix() + ["ancestry"]): fail closed!
            return None
        return [*left, *right]
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return _resolve_local_unmutated_seq(
            node, parents, safe_load_nodes, depth=depth + 1
        )
    return None


def _flatten_inline_seq(node: ast.AST) -> list[ast.AST] | None:
    """Flatten an inline list/tuple (or `+` chain of known-length seqs); reject variables & dynamic operands."""
    if isinstance(node, (ast.List, ast.Tuple)):
        return list(node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _flatten_inline_seq(node.left)
        if left is None:
            return None
        right = _flatten_inline_seq(node.right)
        if right is None:
            return None
        return [*left, *right]
    return None


def _extract_argv_group(elts: Sequence[ast.AST]) -> str | None:
    """Return the literal CLI command name for ``elts``, ``""`` for no-reg built-ins, or None to fail closed."""
    if not elts:
        return None
    for item in elts:
        if isinstance(item, ast.Constant) and item.value == "--full-help":
            return None
    idx = 0
    while idx < len(elts):
        item = elts[idx]
        if isinstance(item, ast.Starred) or not (
            isinstance(item, ast.Constant) and isinstance(item.value, str)
        ):
            return None
        token = item.value
        if token in _GLOBAL_VALUE_FLAGS:
            if idx + 1 >= len(elts) or isinstance(elts[idx + 1], ast.Starred):
                return None
            idx += 2
            continue
        if (
            token.startswith("-")
            and "=" in token
            and token.partition("=")[0] in _GLOBAL_VALUE_FLAGS
        ):
            idx += 1
            continue
        if token in _GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        if token in {"--version", "-V"} and idx == 0 and len(elts) == 1:
            return ""
        if token.startswith("-"):
            return None
        if token == "config":
            return ""
        if token == "help":
            return None
        return token
    return None


_SUBPROCESS_SINK_METHODS = frozenset(
    {"run", "Popen", "check_output", "check_call", "call"}
)


def _recognized_exec_sinks(nodes: list[ast.AST], shadowed: set[str]) -> set[ast.Call]:
    """Collect calls directly invoking subprocess.{run,Popen,check_output,check_call,call} or run_command."""
    subproc_mods: set[str] = set()
    subproc_funcs: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    local = alias.asname or "subprocess"
                    if local not in shadowed:
                        subproc_mods.add(local)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess" and node.level == 0:
                for alias in node.names:
                    if alias.name in _SUBPROCESS_SINK_METHODS:
                        local = alias.asname or alias.name
                        if local not in shadowed:
                            subproc_funcs.add(local)
            elif node.module == f"{APP_PREFIX}core.utils" and node.level == 0:
                for alias in node.names:
                    if alias.name == "run_command":
                        local = alias.asname or alias.name
                        if local not in shadowed:
                            subproc_funcs.add(local)
    sinks: set[ast.Call] = set()
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id in subproc_funcs:
            sinks.add(node)
        elif (
            isinstance(fn, ast.Attribute)
            and fn.attr in _SUBPROCESS_SINK_METHODS
            and isinstance(fn.value, ast.Name)
            and fn.value.id in subproc_mods
        ):
            sinks.add(node)
    return sinks


def _is_inline_exec_arg(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
    exec_sinks: set[ast.Call],
) -> bool:
    """True ONLY when ``node`` is the exact direct command argument of a recognized execution sink."""
    parent = parents.get(node)
    if isinstance(parent, ast.Call):
        return parent in exec_sinks and bool(parent.args) and parent.args[0] is node
    if isinstance(parent, ast.keyword):
        outer = parents.get(parent)
        return (
            isinstance(outer, ast.Call)
            and outer in exec_sinks
            and parent.arg in {"args", "cmd", "command"}
        )
    return False


def _pytest_aliases(
    tree: ast.Module, nodes: list[ast.AST], shadowed: set[str]
) -> set[str]:
    """Collect unconditional, never-rebound top-level ``import pytest [as alias]`` bindings."""
    return _unconditional_top_level_aliases(tree, nodes, "pytest", shadowed)


def _pytest_monkeypatch_class_aliases(
    tree: ast.Module, nodes: list[ast.AST], shadowed: set[str]
) -> set[str]:
    """Collect unconditional, never-rebound top-level ``from pytest import MonkeyPatch`` bindings."""
    rebound, import_counts = _mutated_or_rebound_names(nodes, shadowed)
    aliases: set[str] = set()
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module == "pytest"
        ):
            for alias in stmt.names:
                if alias.name == "MonkeyPatch":
                    local = alias.asname or "MonkeyPatch"
                    if local not in rebound and import_counts.get(local, 0) == 1:
                        aliases.add(local)
    return aliases


def _is_pytest_fixture_decorator(dec: ast.expr, pytest_aliases: set[str]) -> bool:
    """True for ``@pytest.fixture`` or ``@pytest.fixture(...)``."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "fixture"
        and isinstance(target.value, ast.Name)
        and target.value.id in pytest_aliases
    )


def _fixture_decorator_names(tree: ast.Module) -> set[str]:
    """Collect ``fixture`` plus any imported or locally aliased ``pytest`` fixture decorator names."""
    names = {"fixture"}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module in {"pytest", "_pytest.fixtures"}
        ):
            for alias in node.names:
                if alias.name == "fixture":
                    names.add(alias.asname or alias.name)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                val = node.value
                is_fx = (isinstance(val, ast.Name) and val.id in names) or (
                    isinstance(val, ast.Attribute) and val.attr in names
                )
                if is_fx:
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in names:
                            names.add(target.id)
                            changed = True
    return names


def _is_any_fixture_decorator_call(
    dec: ast.expr, fixture_names: set[str]
) -> ast.Call | None:
    """Return ``dec`` if it calls ``fixture(...)``, ``*.fixture(...)``, or an imported fixture alias."""
    if not isinstance(dec, ast.Call):
        return None
    func = dec.func
    if (isinstance(func, ast.Name) and func.id in fixture_names) or (
        isinstance(func, ast.Attribute) and func.attr in fixture_names
    ):
        return dec
    return None


def _overrides_monkeypatch_fixture(tree: ast.Module) -> bool:
    """True when ``tree`` defines, aliases, or could dynamically shadow pytest's ``monkeypatch`` fixture."""
    fixture_names = _fixture_decorator_names(tree)
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*" or (alias.asname or alias.name) == "monkeypatch":
                    return True
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if (alias.asname or alias.name.partition(".")[0]) == "monkeypatch":
                    return True
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if any(
                    isinstance(sub, ast.Name) and sub.id == "monkeypatch"
                    for sub in ast.walk(target)
                ):
                    return True
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "monkeypatch":
                return True
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == "monkeypatch"
        ):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                fcall = _is_any_fixture_decorator_call(dec, fixture_names)
                if fcall is None:
                    continue
                for kw in fcall.keywords:
                    if kw.arg is None:
                        return True
                    if kw.arg == "name":
                        if not (
                            isinstance(kw.value, ast.Constant)
                            and isinstance(kw.value.value, str)
                        ):
                            return True
                        if kw.value.value == "monkeypatch":
                            return True
    return False


def _is_verified_monkeypatch_arg(
    call: ast.Call,
    tree: ast.Module,
    nodes: list[ast.AST],
    parents: dict[ast.AST, ast.AST],
    shadowed: set[str],
    pytest_aliases: set[str],
) -> bool:
    """Verify ``install_cached_build_parser(arg)`` receives a real pytest MonkeyPatch.

    Accepts only:
    1. A ``with pytest.MonkeyPatch.context() as mp:`` target (unrebound in the enclosing function), or
    2. An unshadowed, default-free ``monkeypatch`` parameter of an uncalled pytest test/fixture.
    Any other argument (such as a test double whose ``setattr`` invokes the replacement eagerly)
    fails closed so all command groups are selected.
    """
    if len(call.args) != 1 or call.keywords:
        return False
    arg = call.args[0]
    if not (isinstance(arg, ast.Name) and isinstance(arg.ctx, ast.Load)):
        return False
    fn = _enclosing_function(call, parents)
    if fn is None:
        return False
    var_name = arg.id

    # Case 1: inside `with pytest.MonkeyPatch.context() as <var_name>:` (or MonkeyPatch.context()).
    mp_cls_aliases = _pytest_monkeypatch_class_aliases(tree, nodes, shadowed)
    matched_with_target: ast.Name | None = None
    prev: ast.AST = call
    cur = parents.get(call)
    while cur is not None and cur is not fn:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            break
        if isinstance(cur, (ast.With, ast.AsyncWith)) and prev in cur.body:
            for item in cur.items:
                if not (
                    isinstance(item.optional_vars, ast.Name)
                    and item.optional_vars.id == var_name
                    and isinstance(item.context_expr, ast.Call)
                    and not item.context_expr.args
                    and not item.context_expr.keywords
                ):
                    continue
                cfunc = item.context_expr.func
                is_ctx = (
                    isinstance(cfunc, ast.Attribute)
                    and cfunc.attr == "context"
                    and (
                        (
                            isinstance(cfunc.value, ast.Attribute)
                            and cfunc.value.attr == "MonkeyPatch"
                            and isinstance(cfunc.value.value, ast.Name)
                            and cfunc.value.value.id in pytest_aliases
                        )
                        or (
                            isinstance(cfunc.value, ast.Name)
                            and cfunc.value.id in mp_cls_aliases
                        )
                    )
                )
                if is_ctx:
                    matched_with_target = item.optional_vars
                    break
            if matched_with_target is not None:
                break
        prev = cur
        cur = parents.get(cur)

    if matched_with_target is not None:
        # Ensure var_name is not a parameter and has no other Store/Del/rebind/shadowing in fn.
        fn_params = {
            a.arg
            for a in (
                *fn.args.posonlyargs,
                *fn.args.args,
                *fn.args.kwonlyargs,
                *([fn.args.vararg] if fn.args.vararg else ()),
                *([fn.args.kwarg] if fn.args.kwarg else ()),
            )
        }
        if var_name in fn_params:
            return False
        for sub in ast.walk(fn):
            if sub is matched_with_target:
                continue
            if (
                isinstance(sub, ast.Name)
                and sub.id == var_name
                and isinstance(sub.ctx, (ast.Store, ast.Del))
            ):
                return False
            if (
                isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and sub is not fn
                and sub.name == var_name
            ):
                return False
            if isinstance(sub, ast.arg) and sub.arg == var_name:
                return False
            if isinstance(sub, (ast.Global, ast.Nonlocal)) and var_name in sub.names:
                return False
            if _is_non_name_rebind(sub, var_name):
                return False
        return True

    # Case 2: pytest `monkeypatch` fixture parameter on a pytest test or @pytest.fixture.
    if var_name != "monkeypatch":
        return False
    # Reject any module-level redefinition/override (including @pytest.fixture(name="monkeypatch")).
    if _overrides_monkeypatch_fixture(tree):
        return False
    # fn must be top-level or a direct method of a top-level class.
    fn_parent = parents.get(fn)
    enclosing_cls: ast.ClassDef | None = None
    if fn_parent is tree:
        pass
    elif isinstance(fn_parent, ast.ClassDef) and parents.get(fn_parent) is tree:
        enclosing_cls = fn_parent
    else:
        return False
    is_test_or_fixture = fn.name.startswith("test_") or any(
        _is_pytest_fixture_decorator(dec, pytest_aliases) for dec in fn.decorator_list
    )
    if not is_test_or_fixture:
        return False
    # Parameter `monkeypatch` must be a regular arg with NO default value.
    reg_names = [a.arg for a in fn.args.args]
    if "monkeypatch" not in reg_names:
        return False
    mp_idx = reg_names.index("monkeypatch")
    if mp_idx >= len(reg_names) - len(fn.args.defaults):
        return False
    # Reject if any decorator on fn or enclosing class mentions "monkeypatch" (e.g. parametrize).
    decs: list[ast.expr] = list(fn.decorator_list)
    if enclosing_cls is not None:
        decs.extend(enclosing_cls.decorator_list)
    for dec in decs:
        for sub in ast.walk(dec):
            if (
                isinstance(sub, ast.Constant)
                and isinstance(sub.value, str)
                and "monkeypatch" in sub.value
            ):
                return False
    # Reject any local rebinding, deletion, or shadowing of monkeypatch inside fn.
    for sub in ast.walk(fn):
        if (
            isinstance(sub, ast.Name)
            and sub.id == "monkeypatch"
            and isinstance(sub.ctx, (ast.Store, ast.Del))
        ):
            return False
        if (
            isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and sub is not fn
            and sub.name == "monkeypatch"
        ):
            return False
        if (
            isinstance(sub, ast.arg)
            and sub.arg == "monkeypatch"
            and sub is not fn.args.args[mp_idx]
        ):
            return False
        if isinstance(sub, (ast.Global, ast.Nonlocal)) and "monkeypatch" in sub.names:
            return False
        if _is_non_name_rebind(sub, "monkeypatch"):
            return False
    # Reject if fn itself is directly referenced/called anywhere in the module.
    for sub in nodes:
        if (
            isinstance(sub, ast.Name)
            and sub.id == fn.name
            and isinstance(sub.ctx, ast.Load)
        ):
            return False
        if isinstance(sub, ast.Attribute) and sub.attr == fn.name:
            return False
    return True


def _parametrized_param_variants(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    var_id: str,
    parents: dict[ast.AST, ast.AST],
    safe_load_nodes: set[ast.Name],
    pytest_aliases: set[str],
) -> list[list[ast.AST]] | None:
    """Return all literal sequence values for ``var_id`` from ``@pytest.mark.parametrize``, or None."""
    # Ensure var_id is never reassigned, deleted, subscripted, attribute-mutated, or escaped.
    for sub in ast.walk(fn):
        if _is_non_name_rebind(sub, var_id):
            return None
        if isinstance(sub, ast.Name) and sub.id == var_id:
            if isinstance(sub.ctx, (ast.Store, ast.Del)):
                return None
            lp = parents.get(sub)
            if isinstance(lp, (ast.Subscript, ast.Attribute, ast.AugAssign)):
                return None
            if sub in safe_load_nodes:
                continue
            if isinstance(lp, ast.Compare) and all(
                isinstance(op, (ast.Eq, ast.NotEq)) for op in lp.ops
            ):
                continue
            return None
    matched_variants: list[list[ast.AST]] | None = None
    allowed_kw = {"argnames", "argvalues", "ids", "scope", "indirect"}
    for dec in fn.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        func = dec.func
        is_param = (
            isinstance(func, ast.Attribute)
            and func.attr == "parametrize"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "mark"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id in pytest_aliases
        )
        if not is_param:
            continue
        # Reject positional indirect (>2 positional args), **kwargs, unknown kwargs, or indirect != False.
        if len(dec.args) > 2:
            return None
        for kw in dec.keywords:
            if kw.arg is None or kw.arg not in allowed_kw:
                return None
            if kw.arg == "indirect" and not (
                isinstance(kw.value, ast.Constant) and kw.value.value is False
            ):
                return None
        names_node = _call_argument(dec, 0, "argnames")
        values_node = _call_argument(dec, 1, "argvalues")
        if names_node is None or values_node is None:
            return None
        if isinstance(names_node, ast.Constant) and isinstance(names_node.value, str):
            param_list = [p.strip() for p in names_node.value.split(",") if p.strip()]
        elif isinstance(names_node, (ast.Tuple, ast.List)) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str)
            for e in names_node.elts
        ):
            param_list = [
                e.value
                for e in names_node.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            ]
        else:
            continue
        if var_id not in param_list:
            continue
        if matched_variants is not None:
            # Duplicate parametrize for the same variable: fail closed.
            return None
        if not isinstance(values_node, (ast.List, ast.Tuple)) or not values_node.elts:
            return None
        col = param_list.index(var_id)
        multi = len(param_list) > 1
        variants: list[list[ast.AST]] = []
        for entry in values_node.elts:
            # Unwrap pytest.param(..., id=...) ONLY when receiver is an unshadowed `pytest` import.
            val_node = entry
            if (
                isinstance(entry, ast.Call)
                and isinstance(entry.func, ast.Attribute)
                and entry.func.attr == "param"
                and isinstance(entry.func.value, ast.Name)
                and entry.func.value.id in pytest_aliases
            ):
                if multi:
                    if col >= len(entry.args):
                        return None
                    val_node = entry.args[col]
                else:
                    if len(entry.args) != 1:
                        return None
                    val_node = entry.args[0]
            elif multi:
                if not isinstance(entry, (ast.Tuple, ast.List)) or col >= len(
                    entry.elts
                ):
                    return None
                val_node = entry.elts[col]
            # Accept ONLY immutable str literals or tuple[str, ...] literals
            # (never mutable list literals, which another fixture could mutate).
            if isinstance(val_node, ast.Tuple) and all(
                isinstance(el, ast.Constant) and isinstance(el.value, str)
                for el in val_node.elts
            ):
                variants.append(list(val_node.elts))
            elif isinstance(val_node, ast.Constant) and isinstance(val_node.value, str):
                variants.append([val_node])
            else:
                return None
        matched_variants = variants
    return matched_variants


def _extract_groups_from_elts(
    elts: Sequence[ast.AST],
    parents: dict[ast.AST, ast.AST],
    safe_load_nodes: set[ast.Name],
    pytest_aliases: set[str],
) -> set[str] | None:
    """Like _extract_argv_group, but also expands @pytest.mark.parametrize literal variants."""
    direct = _extract_argv_group(elts)
    if direct is not None:
        return {direct} if direct else set()
    for idx, item in enumerate(elts):
        var_node: ast.Name | None = None
        if isinstance(item, ast.Starred) and isinstance(item.value, ast.Name):
            var_node = item.value
        elif isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
            var_node = item
        if var_node is None:
            continue
        fn = _enclosing_function(var_node, parents)
        if fn is None:
            return None
        variants = _parametrized_param_variants(
            fn, var_node.id, parents, safe_load_nodes, pytest_aliases
        )
        if variants is None:
            return None
        out: set[str] = set()
        for variant in variants:
            expanded = [*elts[:idx], *variant, *elts[idx + 1 :]]
            grp = _extract_argv_group(expanded)
            if grp is None:
                return None
            if grp:
                out.add(grp)
        return out
    return None


def _scan_cli_groups(
    name: str,
    package: str,
    tree: ast.Module,
    nodes: list[ast.AST],
    parents: dict[ast.AST, ast.AST],
    shadowed: set[str],
    by_name: dict[str, list[ast.Name]],
    *,
    dynamic_names: set[str],
    builtin_names: set[str],
) -> tuple[list[str] | None, dict[str, str], list[str]]:
    """Return ``(verified_cli_groups_or_None, {local_wrapper: kind}, verified_boundary_targets)``.

    Returns ``([], {}, [])`` if the module has no direct interaction with ``CLI_BOUNDARY``.
    """
    result = _scan_cli_groups_inner(
        name,
        package,
        tree,
        nodes,
        parents,
        shadowed,
        by_name,
        dynamic_names=dynamic_names,
        builtin_names=builtin_names,
    )
    return (None, {}, []) if result is None else result


def _scan_cli_groups_inner(
    name: str,
    package: str,
    tree: ast.Module,
    nodes: list[ast.AST],
    parents: dict[ast.AST, ast.AST],
    shadowed: set[str],
    by_name: dict[str, list[ast.Name]],
    *,
    dynamic_names: set[str],
    builtin_names: set[str],
) -> tuple[list[str], dict[str, str], list[str]] | None:

    def resolve_import_prefix(node: ast.ImportFrom) -> str:
        prefix = node.module or ""
        if node.level:
            parts = package.split(".")
            prefix = ".".join(parts[: len(parts) - node.level + 1])
            if node.module:
                prefix += "." + node.module
        if prefix == "cli_helpers":
            return CLI_HELPERS
        if prefix == "vcf_pipeline_helpers":
            return VCF_PIPELINE_HELPERS
        if prefix == "vep_pgs_helpers":
            return VEP_PGS_HELPERS
        return prefix

    # Track direct bindings to CLI_MAIN, CLI_HELPERS, CLI_PARSER, IN_PROCESS_CLI, VCF_CLI_HELPERS.
    # bound_funcs[local] = kind in {"run_wgsextract", "parse_wgsextract", "run_cli",
    #   "get_cli_command", "main", "build_parser", "lazy_parser_factory", "parse_args", "safe_parser"}
    # bound_mods[local] = "cli_helpers" | "main" | "parser" | "in_process_cli" | "vcf_cli_helpers"
    # Any dynamic import (importlib import/from-import or import_module/__import__ reference) fails closed.
    if dynamic_names:
        return None
    all_dyn_names = builtin_names | {"import_module", "__import__"}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib" or alias.name.startswith("importlib."):
                    return None
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and (
                node.module == "importlib"
                or (node.module is not None and node.module.startswith("importlib."))
            ):
                return None
        elif isinstance(node, ast.Name) and node.id in all_dyn_names:
            return None
        elif isinstance(node, ast.Attribute) and node.attr in {
            "import_module",
            "__import__",
        }:
            return None

    bound_funcs: dict[str, str] = {}
    bound_mods: dict[str, str] = {}
    verified_boundaries: set[str] = set()
    touched_boundary = False
    exec_sinks = _recognized_exec_sinks(nodes, shadowed)
    pytest_aliases = _pytest_aliases(tree, nodes, shadowed)
    sys_aliases = _unconditional_top_level_aliases(tree, nodes, "sys", shadowed)
    patch_funcs, mock_mods, unittest_mods = _unconditional_patch_bindings(
        tree, nodes, shadowed
    )

    def bind_func(local: str, kind: str) -> bool:
        if local in shadowed or local in bound_mods:
            return False
        prev = bound_funcs.get(local)
        if prev is not None and prev != kind:
            return False
        bound_funcs[local] = kind
        return True

    def bind_mod(local: str, kind: str) -> bool:
        if local in shadowed or local in bound_funcs:
            return False
        prev = bound_mods.get(local)
        if prev is not None and prev != kind:
            return False
        bound_mods[local] = kind
        return True

    # Detect top-level single-file lazy parser helpers:
    #   def _lazy_parser():
    #       from wgsextract_cli.cli.parser import build_parser
    #       return build_parser(lazy=True)
    local_lazy_parser_factories: dict[str, ast.Call] = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.FunctionDef)
            and not stmt.args.args
            and not stmt.args.posonlyargs
            and not stmt.args.kwonlyargs
            and stmt.args.vararg is None
            and stmt.args.kwarg is None
        ):
            body_stmts = [
                s
                for s in stmt.body
                if not (
                    isinstance(s, ast.Expr)
                    and isinstance(s.value, ast.Constant)
                    and isinstance(s.value.value, str)
                )
                and not (
                    isinstance(s, ast.ImportFrom)
                    and s.module == CLI_PARSER
                    and all(a.name == "build_parser" for a in s.names)
                )
            ]
            if (
                len(body_stmts) == 1
                and isinstance(body_stmts[0], ast.Return)
                and isinstance(body_stmts[0].value, ast.Call)
                and _is_build_parser_call(body_stmts[0].value)
                and _is_lazy_true_build_parser(body_stmts[0].value)
            ):
                local_lazy_parser_factories[stmt.name] = body_stmts[0].value
    factory_internal_bp_calls = set(local_lazy_parser_factories.values())

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = CLI_HELPERS if alias.name == "cli_helpers" else alias.name
                if target in _CLI_ALWAYS_ALL_BOUNDARY:
                    return None
                if target in {
                    CLI_HELPERS,
                    CLI_MAIN,
                    CLI_PARSER,
                    IN_PROCESS_CLI,
                    VCF_CLI_HELPERS,
                }:
                    touched_boundary = True
                    verified_boundaries.add(target)
                    if alias.asname is None and "." in alias.name:
                        return None
                    local = alias.asname or alias.name
                    kind = (
                        "cli_helpers"
                        if target == CLI_HELPERS
                        else (
                            "main"
                            if target == CLI_MAIN
                            else (
                                "parser"
                                if target == CLI_PARSER
                                else (
                                    "in_process_cli"
                                    if target == IN_PROCESS_CLI
                                    else "vcf_cli_helpers"
                                )
                            )
                        )
                    )
                    if not bind_mod(local, kind):
                        return None
        elif isinstance(node, ast.ImportFrom):
            prefix = resolve_import_prefix(node)
            if prefix in _CLI_ALWAYS_ALL_BOUNDARY:
                return None
            for alias in node.names:
                full = f"{prefix}.{alias.name}" if prefix else alias.name
                if full in _CLI_ALWAYS_ALL_BOUNDARY:
                    return None
                if prefix in {
                    CLI_HELPERS,
                    CLI_MAIN,
                    CLI_PARSER,
                    IN_PROCESS_CLI,
                    VCF_CLI_HELPERS,
                }:
                    touched_boundary = True
                    verified_boundaries.add(prefix)
                    if alias.name == "*":
                        return None
                    local = alias.asname or alias.name
                    if prefix == CLI_HELPERS:
                        if alias.name not in {
                            "run_wgsextract",
                            "parse_wgsextract",
                            "run_cli",
                            "get_cli_command",
                        }:
                            return None
                        if not bind_func(local, alias.name):
                            return None
                    elif prefix == IN_PROCESS_CLI:
                        if alias.name != "run_cli_in_process":
                            return None
                        if not bind_func(local, "run_cli"):
                            return None
                    elif prefix == VCF_CLI_HELPERS:
                        if alias.name == "fast_run_wgsextract":
                            if not bind_func(local, "run_wgsextract"):
                                return None
                        elif alias.name == "fast_parse_and_dispatch":
                            if not bind_func(local, "main"):
                                return None
                        elif alias.name == "cached_lazy_parser":
                            if not bind_func(local, "lazy_parser_factory"):
                                return None
                        elif alias.name == "install_cached_build_parser":
                            if not bind_func(local, "install_cached_build_parser"):
                                return None
                        else:
                            return None
                    elif prefix == CLI_MAIN:
                        if alias.name != "main":
                            return None
                        if not bind_func(local, "main"):
                            return None
                    else:  # CLI_PARSER
                        if alias.name in {"build_parser", "parse_args"}:
                            if not bind_func(local, alias.name):
                                return None
                        elif alias.name in _SAFE_PARSER_NON_BUILDER_EXPORTS:
                            if not bind_func(local, "safe_parser"):
                                return None
                        else:
                            return None
                elif prefix in {VCF_PIPELINE_HELPERS, VEP_PGS_HELPERS}:
                    if alias.name == "*":
                        return None
                    local = alias.asname or alias.name
                    if alias.name == "run_cli_in_process":
                        touched_boundary = True
                        verified_boundaries.add(IN_PROCESS_CLI)
                        if not bind_func(local, "run_cli"):
                            return None
                    elif (
                        prefix == VCF_PIPELINE_HELPERS
                        and alias.name == "fast_run_wgsextract"
                    ):
                        touched_boundary = True
                        verified_boundaries.add(VCF_CLI_HELPERS)
                        if not bind_func(local, "run_wgsextract"):
                            return None
                    elif (
                        prefix == VCF_PIPELINE_HELPERS
                        and alias.name == "fast_parse_and_dispatch"
                    ):
                        touched_boundary = True
                        verified_boundaries.add(VCF_CLI_HELPERS)
                        if not bind_func(local, "main"):
                            return None
                    elif (
                        prefix == VCF_PIPELINE_HELPERS
                        and alias.name == "cached_lazy_parser"
                    ):
                        touched_boundary = True
                        verified_boundaries.add(VCF_CLI_HELPERS)
                        if not bind_func(local, "lazy_parser_factory"):
                            return None
                    elif (
                        prefix == VCF_PIPELINE_HELPERS
                        and alias.name == "install_cached_build_parser"
                    ):
                        touched_boundary = True
                        verified_boundaries.add(VCF_CLI_HELPERS)
                        if not bind_func(local, "install_cached_build_parser"):
                            return None
                    elif prefix == VCF_PIPELINE_HELPERS and alias.name in {
                        "cached_eager_parser",
                        "_cached_parser_for",
                        "in_process_cli_children",
                        "install_in_process_cli_children",
                        "_is_wgsextract_cli_command",
                    }:
                        return None
                elif full in {
                    CLI_HELPERS,
                    CLI_MAIN,
                    CLI_PARSER,
                    IN_PROCESS_CLI,
                    VCF_CLI_HELPERS,
                }:
                    touched_boundary = True
                    verified_boundaries.add(full)
                    local = alias.asname or alias.name
                    kind = (
                        "cli_helpers"
                        if full == CLI_HELPERS
                        else (
                            "main"
                            if full == CLI_MAIN
                            else (
                                "parser"
                                if full == CLI_PARSER
                                else (
                                    "in_process_cli"
                                    if full == IN_PROCESS_CLI
                                    else "vcf_cli_helpers"
                                )
                            )
                        )
                    )
                    if not bind_mod(local, kind):
                        return None
        elif isinstance(node, ast.Call):
            func = node.func
            all_dyn = dynamic_names | builtin_names | {"import_module", "__import__"}
            is_dyn = (isinstance(func, ast.Name) and func.id in all_dyn) or (
                isinstance(func, ast.Attribute)
                and func.attr in {"import_module", "__import__"}
            )
            if is_dyn:
                # Any dynamic import call in the module fails closed immediately.
                return None

    # Detect single-file local forwarding CLI wrappers, e.g.:
    #   def run_wgsextract(*argv): args, _ = parse_args(*_cli_parser(), list(argv)); ...
    #   def _run(*argv): ... run_wgsextract(*argv)
    #   def _run_cli(*argv): with patch.object(sys, "argv", ["wgsextract", *argv]): main()
    #   def _run(argv): ... main(argv) / run_cli(argv)
    # Cross-module safety is enforced in ImportGraph._init_lazy_cli_dispatch:
    # if ANY other module imports a local wrapper (or `*` / escaped module), we fail closed.
    local_wrappers: dict[str, str] = {}  # fn_name -> "run_wgsextract" | "run_cli"
    wrapper_internal_calls: set[ast.Call] = set()
    wrapper_internal_seqs: set[ast.AST] = set()

    def _is_argv_expr(expr: ast.AST, param_name: str, *, vararg: bool) -> bool:
        if isinstance(expr, ast.Name) and expr.id == param_name:
            return True
        if (
            vararg
            and isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id in {"list", "tuple"}
            and len(expr.args) == 1
            and not expr.keywords
            and isinstance(expr.args[0], ast.Name)
            and expr.args[0].id == param_name
        ):
            return True
        return False

    def _is_cli_call_kind(call: ast.Call) -> str | None:
        fn = call.func
        if isinstance(fn, ast.Name):
            if fn.id in local_lazy_parser_factories:
                return "lazy_parser_factory"
            return bound_funcs.get(fn.id)
        if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
            mk = bound_mods.get(fn.value.id)
            if mk == "cli_helpers" and fn.attr in {
                "run_wgsextract",
                "parse_wgsextract",
                "run_cli",
                "get_cli_command",
            }:
                return fn.attr
            if mk == "in_process_cli" and fn.attr == "run_cli_in_process":
                return "run_cli"
            if mk == "main" and fn.attr == "main":
                return "main"
            if mk == "parser" and fn.attr in {"build_parser", "parse_args"}:
                return fn.attr
            if mk == "vcf_cli_helpers" and fn.attr == "fast_run_wgsextract":
                return "run_wgsextract"
            if mk == "vcf_cli_helpers" and fn.attr == "fast_parse_and_dispatch":
                return "main"
            if mk == "vcf_cli_helpers" and fn.attr == "cached_lazy_parser":
                return "lazy_parser_factory"
        return None

    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef) or stmt.decorator_list:
            continue
        if stmt.name in local_lazy_parser_factories:
            continue
        if stmt.name in bound_funcs or stmt.name in bound_mods:
            continue
        vararg_name: str | None = None
        first_pos_name: str | None = None
        if (
            stmt.args.vararg is not None
            and not stmt.args.posonlyargs
            and not stmt.args.args
        ):
            vararg_name = stmt.args.vararg.arg
        elif stmt.args.args:
            first_pos_name = stmt.args.args[0].arg
        else:
            continue
        # Find all CLI calls inside this function body.
        cli_calls_in_fn = [
            sub
            for sub in ast.walk(stmt)
            if isinstance(sub, ast.Call) and _is_cli_call_kind(sub) is not None
        ]
        if not cli_calls_in_fn:
            continue
        # Ensure the forwarded param is never reassigned, deleted, mutated, or
        # passed to an unverified sink inside the wrapper.
        fwd_name = vararg_name or first_pos_name
        assert fwd_name is not None
        fwd_loads: list[ast.Name] = []
        fwd_unsafe = False
        for sub in ast.walk(stmt):
            if _is_non_name_rebind(sub, fwd_name):
                fwd_unsafe = True
                break
            if isinstance(sub, ast.Name) and sub.id == fwd_name:
                if isinstance(sub.ctx, (ast.Store, ast.Del)):
                    fwd_unsafe = True
                    break
                fwd_loads.append(sub)
        if fwd_unsafe or not fwd_loads:
            continue
        if first_pos_name is not None:
            # A mutable positional list/sequence parameter must appear ONLY ONCE
            # (strictly as the forwarded CLI argument) — zero subscripts, methods,
            # or other calls that could mutate it in place (e.g. `argv[0] = "vcf"`).
            if len(fwd_loads) != 1:
                continue
            lp = parents.get(fwd_loads[0])
            if isinstance(lp, (ast.Subscript, ast.Attribute, ast.AugAssign)):
                continue
        else:
            # *vararg is an immutable tuple, but still reject any attribute/method
            # or non-read-only context.
            if any(
                isinstance(parents.get(ld), (ast.Attribute, ast.AugAssign))
                or (
                    isinstance(parents.get(ld), ast.Subscript)
                    and not isinstance(getattr(parents.get(ld), "ctx", None), ast.Load)
                )
                for ld in fwd_loads
            ):
                continue
        # Case A: def F(*argv): ... parse_args(*_cli_parser(), list(argv))
        if (
            vararg_name is not None
            and len(cli_calls_in_fn) == 2
            and any(_is_cli_call_kind(c) == "parse_args" for c in cli_calls_in_fn)
            and any(
                _is_cli_call_kind(c) in {"lazy_parser_factory", "build_parser"}
                for c in cli_calls_in_fn
            )
        ):
            pa_call = next(
                c for c in cli_calls_in_fn if _is_cli_call_kind(c) == "parse_args"
            )
            lp_call = next(c for c in cli_calls_in_fn if c is not pa_call)
            lp_kind = _is_cli_call_kind(lp_call)
            if (
                (
                    lp_kind == "lazy_parser_factory"
                    and not lp_call.args
                    and not lp_call.keywords
                )
                or (lp_kind == "build_parser" and _is_lazy_true_build_parser(lp_call))
            ) and (
                len(pa_call.args) >= 2
                and isinstance(pa_call.args[0], ast.Starred)
                and pa_call.args[0].value is lp_call
                and _is_argv_expr(pa_call.args[1], vararg_name, vararg=True)
            ):
                local_wrappers[stmt.name] = "run_wgsextract"
                wrapper_internal_calls.update(cli_calls_in_fn)
                continue
        # Case B: single CLI call inside wrapper
        if len(cli_calls_in_fn) == 1:
            call = cli_calls_in_fn[0]
            ck = _is_cli_call_kind(call)
            if (
                vararg_name is not None
                and ck in {"run_wgsextract", "parse_wgsextract"}
                and len(call.args) == 1
                and not call.keywords
                and isinstance(call.args[0], ast.Starred)
                and isinstance(call.args[0].value, ast.Name)
                and call.args[0].value.id == vararg_name
            ):
                local_wrappers[stmt.name] = "run_wgsextract"
                wrapper_internal_calls.add(call)
                continue
            if (
                vararg_name is not None
                and ck in {"run_cli", "main"}
                and (
                    a0 := _call_argument(call, 0, "args" if ck == "run_cli" else "argv")
                )
                is not None
                and _is_argv_expr(a0, vararg_name, vararg=True)
            ):
                local_wrappers[stmt.name] = "run_wgsextract"
                wrapper_internal_calls.add(call)
                continue
            if (
                vararg_name is not None
                and ck == "main"
                and not call.args
                and not call.keywords
            ):
                # Require `main()` to be the ONLY statement directly inside a
                # single-item `with patch.object(sys, "argv", ["wgsextract", *argv]):`
                # block with NO `as` target (no `optional_vars`, no `ast.Try`, no other statements).
                call_stmt = parents.get(call)
                enclosing_with = (
                    parents.get(call_stmt)
                    if isinstance(call_stmt, (ast.Expr, ast.Return, ast.Assign))
                    and getattr(call_stmt, "value", None) is call
                    else None
                )
                if (
                    isinstance(enclosing_with, ast.With)
                    and len(enclosing_with.items) == 1
                    and enclosing_with.items[0].optional_vars is None
                    and len(enclosing_with.body) == 1
                    and enclosing_with.body[0] is call_stmt
                ):
                    ctx_expr = enclosing_with.items[0].context_expr
                    if (
                        isinstance(ctx_expr, ast.Call)
                        and isinstance(ctx_expr.func, ast.Attribute)
                        and ctx_expr.func.attr == "object"
                        and _is_verified_patch_receiver(
                            ctx_expr.func.value,
                            patch_funcs,
                            mock_mods,
                            unittest_mods,
                        )
                        and not ctx_expr.keywords
                        and len(ctx_expr.args) == 3
                        and isinstance(ctx_expr.args[0], ast.Name)
                        and ctx_expr.args[0].id in sys_aliases
                        and isinstance(ctx_expr.args[1], ast.Constant)
                        and ctx_expr.args[1].value == "argv"
                        and isinstance(ctx_expr.args[2], (ast.List, ast.Tuple))
                        and len(ctx_expr.args[2].elts) == 2
                        and isinstance(ctx_expr.args[2].elts[0], ast.Constant)
                        and ctx_expr.args[2].elts[0].value
                        in {"wgsextract", "wgsextract-cli", "wgsextract_cli"}
                        and isinstance(ctx_expr.args[2].elts[1], ast.Starred)
                        and isinstance(ctx_expr.args[2].elts[1].value, ast.Name)
                        and ctx_expr.args[2].elts[1].value.id == vararg_name
                    ):
                        local_wrappers[stmt.name] = "run_wgsextract"
                        wrapper_internal_calls.add(call)
                        wrapper_internal_seqs.add(ctx_expr.args[2])
                        continue
            if (
                first_pos_name is not None
                and ck in {"run_cli", "main"}
                and (
                    a0 := _call_argument(call, 0, "args" if ck == "run_cli" else "argv")
                )
                is not None
                and _is_argv_expr(a0, first_pos_name, vararg=False)
            ):
                local_wrappers[stmt.name] = "run_cli"
                wrapper_internal_calls.add(call)
                continue
            if (
                first_pos_name is not None
                and ck in {"run_wgsextract", "parse_wgsextract"}
                and len(call.args) == 1
                and not call.keywords
                and isinstance(call.args[0], ast.Starred)
                and isinstance(call.args[0].value, ast.Name)
                and call.args[0].value.id == first_pos_name
            ):
                local_wrappers[stmt.name] = "run_cli"
                wrapper_internal_calls.add(call)
                continue

    # Pre-collect ast.Name loads that sit directly in CLI argv positions so
    # _resolve_local_unmutated_seq can prove a local list variable has no other uses.
    safe_argv_loads: set[ast.Name] = set()

    def _collect_safe_loads(expr: ast.AST) -> None:
        if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
            safe_argv_loads.add(expr)
        elif isinstance(expr, (ast.List, ast.Tuple)):
            for elt in expr.elts:
                if isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name):
                    safe_argv_loads.add(elt.value)
        elif isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            _collect_safe_loads(expr.left)
            _collect_safe_loads(expr.right)

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        ckind: str | None = None
        if isinstance(fn, ast.Name):
            ckind = bound_funcs.get(fn.id) or local_wrappers.get(fn.id)
        elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
            mk = bound_mods.get(fn.value.id)
            if mk == "cli_helpers" and fn.attr in {
                "run_wgsextract",
                "parse_wgsextract",
                "run_cli",
            }:
                ckind = fn.attr
            elif mk == "in_process_cli" and fn.attr == "run_cli_in_process":
                ckind = "run_cli"
            elif mk == "main" and fn.attr == "main":
                ckind = "main"
            elif mk == "parser" and fn.attr == "parse_args":
                ckind = "parse_args"
            elif mk == "vcf_cli_helpers" and fn.attr == "fast_run_wgsextract":
                ckind = "run_wgsextract"
            elif mk == "vcf_cli_helpers" and fn.attr == "fast_parse_and_dispatch":
                ckind = "main"
        if ckind in {"run_wgsextract", "parse_wgsextract"}:
            for arg in node.args:
                if isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
                    safe_argv_loads.add(arg.value)
        elif ckind in {"run_cli", "main"}:
            a0 = _call_argument(node, 0, "args" if ckind == "run_cli" else "argv")
            if a0 is not None:
                _collect_safe_loads(a0)
        elif ckind == "parse_args":
            a1 = _call_argument(node, 1, "argv")
            if a1 is not None:
                _collect_safe_loads(a1)

    groups: set[str] = set()
    verified_calls: dict[str, int] = {}
    verified_mod_calls: dict[str, int] = {}
    verified_parse_args_calls: set[ast.Call] = {
        c for c in wrapper_internal_calls if _is_cli_call_kind(c) == "parse_args"
    }

    def verify_lazy_parser_call(
        call: ast.Call, *, require_lazy_arg: bool
    ) -> set[str] | None:
        if require_lazy_arg and not _is_lazy_true_build_parser(call):
            return None
        if not require_lazy_arg and (call.args or call.keywords):
            return None
        parent = parents.get(call)
        # Pattern 1: parse_args(*build_parser(lazy=True), <argv>)
        if isinstance(parent, ast.Starred) and parent.value is call:
            outer = parents.get(parent)
            if not (
                isinstance(outer, ast.Call)
                and len(outer.args) >= 1
                and outer.args[0] is parent
            ):
                return None
            outer_func = outer.func
            ok_pa = (
                isinstance(outer_func, ast.Name)
                and bound_funcs.get(outer_func.id) == "parse_args"
            ) or (
                isinstance(outer_func, ast.Attribute)
                and outer_func.attr == "parse_args"
                and isinstance(outer_func.value, ast.Name)
                and bound_mods.get(outer_func.value.id) == "parser"
            )
            if not ok_pa:
                return None
            argv_node = _call_argument(outer, 1, "argv")
            if argv_node is None:
                return None
            elts = _flatten_seq_expr(argv_node, parents, safe_argv_loads)
            if elts is None:
                return None
            grps = _extract_groups_from_elts(
                elts, parents, safe_argv_loads, pytest_aliases
            )
            if grps is None:
                return None
            verified_parse_args_calls.add(outer)
            return grps
        # Pattern 2: build_parser(lazy=True)[0].parse_args(<argv>)
        if (
            isinstance(parent, ast.Subscript)
            and parent.value is call
            and isinstance(parent.slice, ast.Constant)
            and parent.slice.value == 0
        ):
            attr = parents.get(parent)
            if (
                isinstance(attr, ast.Attribute)
                and attr.value is parent
                and attr.attr == "parse_args"
            ):
                outer = parents.get(attr)
                if isinstance(outer, ast.Call) and outer.func is attr:
                    argv_node = _call_argument(outer, 0, "args")
                    if argv_node is None:
                        return None
                    elts = _flatten_seq_expr(argv_node, parents, safe_argv_loads)
                    if elts is None:
                        return None
                    return _extract_groups_from_elts(
                        elts, parents, safe_argv_loads, pytest_aliases
                    )
        return None

    def verify_get_cli_command_use(call: ast.Call) -> set[str] | None:
        if call.args or call.keywords:
            return None
        parent = parents.get(call)
        if isinstance(parent, ast.Starred) and parent.value is call:
            seq = parents.get(parent)
            if (
                isinstance(seq, (ast.List, ast.Tuple))
                and seq.elts
                and seq.elts[0] is parent
                and _is_inline_exec_arg(seq, parents, exec_sinks)
            ):
                return _extract_groups_from_elts(
                    seq.elts[1:], parents, safe_argv_loads, pytest_aliases
                )
            return None
        if (
            isinstance(parent, ast.BinOp)
            and isinstance(parent.op, ast.Add)
            and parent.left is call
            and _is_inline_exec_arg(parent, parents, exec_sinks)
        ):
            elts = _flatten_inline_seq(parent.right)
            if elts is not None:
                return _extract_groups_from_elts(
                    elts, parents, safe_argv_loads, pytest_aliases
                )
        return None

    def verify_call(kind: str, call: ast.Call) -> set[str] | None:
        if kind in {"run_wgsextract", "parse_wgsextract"}:
            if call.keywords:
                return None
            expanded: list[ast.AST] = []
            for arg in call.args:
                if isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
                    sub = _resolve_local_unmutated_seq(
                        arg.value, parents, safe_argv_loads
                    )
                    if sub is not None:
                        expanded.extend(sub)
                        continue
                expanded.append(arg)
            return _extract_groups_from_elts(
                expanded, parents, safe_argv_loads, pytest_aliases
            )
        if kind in {"run_cli", "main"}:
            arg_node = _call_argument(call, 0, "args" if kind == "run_cli" else "argv")
            if arg_node is None:
                return None
            elts = _flatten_seq_expr(arg_node, parents, safe_argv_loads)
            if elts is None:
                # Could be a parametrized parameter name (e.g. main(argv))!
                if isinstance(arg_node, ast.Name) and isinstance(
                    arg_node.ctx, ast.Load
                ):
                    return _extract_groups_from_elts(
                        [arg_node], parents, safe_argv_loads, pytest_aliases
                    )
                return None
            return _extract_groups_from_elts(
                elts, parents, safe_argv_loads, pytest_aliases
            )
        if kind == "get_cli_command":
            return verify_get_cli_command_use(call)
        if kind == "build_parser":
            return verify_lazy_parser_call(call, require_lazy_arg=True)
        if kind == "lazy_parser_factory":
            return verify_lazy_parser_call(call, require_lazy_arg=False)
        if kind == "install_cached_build_parser":
            return (
                set()
                if _is_verified_monkeypatch_arg(
                    call, tree, nodes, parents, shadowed, pytest_aliases
                )
                else None
            )
        return None

    # Validate every occurrence of each bound function name.
    for local, kind in bound_funcs.items():
        if kind == "safe_parser":
            continue
        if kind == "parse_args":
            continue
        uses = by_name.get(local, ())
        if not uses:
            return None
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (isinstance(parent, ast.Call) and parent.func is name_node):
                return None
            if (
                kind == "build_parser" and parent in factory_internal_bp_calls
            ) or parent in wrapper_internal_calls:
                verified_calls[local] = verified_calls.get(local, 0) + 1
                continue
            grps = verify_call(kind, parent)
            if grps is None:
                return None
            verified_calls[local] = verified_calls.get(local, 0) + 1
            groups.update(grps)

    # Validate every occurrence of each local lazy parser factory.
    for factory_name in local_lazy_parser_factories:
        uses = by_name.get(factory_name, ())
        if not uses:
            return None
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (isinstance(parent, ast.Call) and parent.func is name_node):
                return None
            if parent in wrapper_internal_calls:
                continue
            grps = verify_lazy_parser_call(parent, require_lazy_arg=False)
            if grps is None:
                return None
            groups.update(grps)

    # Validate every occurrence of each local forwarding CLI wrapper.
    for wrapper_name, wrapper_kind in local_wrappers.items():
        uses = by_name.get(wrapper_name, ())
        if not uses:
            return None
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (isinstance(parent, ast.Call) and parent.func is name_node):
                return None
            grps = verify_call(wrapper_kind, parent)
            if grps is None:
                return None
            groups.update(grps)

    # Validate every occurrence of each bound module alias.
    for local, mod_kind in bound_mods.items():
        uses = by_name.get(local, ())
        if not uses:
            return None
        has_action = False
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (isinstance(parent, ast.Attribute) and parent.value is name_node):
                return None
            attr = parent.attr
            if mod_kind == "parser" and attr in _SAFE_PARSER_NON_BUILDER_EXPORTS:
                continue
            if mod_kind == "parser" and attr == "parse_args":
                continue
            call_node = parents.get(parent)
            if not (isinstance(call_node, ast.Call) and call_node.func is parent):
                return None
            if (
                mod_kind == "parser"
                and attr == "build_parser"
                and call_node in factory_internal_bp_calls
            ) or call_node in wrapper_internal_calls:
                has_action = True
                verified_mod_calls[local] = verified_mod_calls.get(local, 0) + 1
                continue
            if mod_kind == "cli_helpers" and attr in {
                "run_wgsextract",
                "parse_wgsextract",
                "run_cli",
                "get_cli_command",
            }:
                grps = verify_call(attr, call_node)
            elif mod_kind == "in_process_cli" and attr == "run_cli_in_process":
                grps = verify_call("run_cli", call_node)
            elif mod_kind == "vcf_cli_helpers" and attr == "fast_run_wgsextract":
                grps = verify_call("run_wgsextract", call_node)
            elif mod_kind == "vcf_cli_helpers" and attr == "fast_parse_and_dispatch":
                grps = verify_call("main", call_node)
            elif mod_kind == "vcf_cli_helpers" and attr == "cached_lazy_parser":
                grps = verify_call("lazy_parser_factory", call_node)
            elif (
                mod_kind == "vcf_cli_helpers" and attr == "install_cached_build_parser"
            ):
                grps = verify_call("install_cached_build_parser", call_node)
            elif mod_kind == "main" and attr == "main":
                grps = verify_call("main", call_node)
            elif mod_kind == "parser" and attr == "build_parser":
                grps = verify_call("build_parser", call_node)
            else:
                return None
            if grps is None:
                return None
            has_action = True
            verified_mod_calls[local] = verified_mod_calls.get(local, 0) + 1
            groups.update(grps)
        if not has_action and mod_kind != "parser":
            return None

    # Now verify every parse_args load belongs to a verified build_parser(lazy=True) call.
    for local, kind in bound_funcs.items():
        if kind != "parse_args":
            continue
        uses = by_name.get(local, ())
        if not uses:
            return None
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (
                isinstance(parent, ast.Call)
                and parent.func is name_node
                and parent in verified_parse_args_calls
            ):
                return None
    for local, mod_kind in bound_mods.items():
        if mod_kind != "parser":
            continue
        for name_node in by_name.get(local, ()):
            parent = parents.get(name_node)
            if isinstance(parent, ast.Attribute) and parent.attr == "parse_args":
                call_node = parents.get(parent)
                if not (
                    isinstance(call_node, ast.Call)
                    and call_node.func is parent
                    and call_node in verified_parse_args_calls
                ):
                    return None

    # Validate every string constant referencing CLI_BOUNDARY or subprocess CLI names.
    for node in nodes:
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        val = node.value
        parent = parents.get(node)
        if (
            name.startswith("tests.")
            and val in {"wgsextract", "wgsextract-cli", "wgsextract_cli"}
            and isinstance(parent, (ast.List, ast.Tuple))
        ):
            touched_boundary = True
            verified_boundaries.add(CLI_MAIN)
            if parent in wrapper_internal_seqs:
                continue
            if not _is_inline_exec_arg(parent, parents, exec_sinks):
                return None
            idx = parent.elts.index(node)
            grps = _extract_groups_from_elts(
                parent.elts[idx + 1 :], parents, safe_argv_loads, pytest_aliases
            )
            if grps is None:
                return None
            groups.update(grps)
        elif val.startswith(APP_PREFIX):
            # Check if this string reference points into CLI_BOUNDARY.
            hits_always = any(
                val == b or val.startswith(b + ".") for b in _CLI_ALWAYS_ALL_BOUNDARY
            )
            if hits_always:
                return None
            if val == CLI_PARSER or val.startswith(CLI_PARSER + "."):
                return None
            if val == CLI_MAIN or val.startswith(CLI_MAIN + "."):
                touched_boundary = True
                verified_boundaries.add(CLI_MAIN)
                if (
                    val == CLI_MAIN
                    and isinstance(parent, (ast.List, ast.Tuple))
                    and _is_inline_exec_arg(parent, parents, exec_sinks)
                ):
                    idx = parent.elts.index(node)
                    grps = _extract_groups_from_elts(
                        parent.elts[idx + 1 :],
                        parents,
                        safe_argv_loads,
                        pytest_aliases,
                    )
                    if grps is None:
                        return None
                    groups.update(grps)
                else:
                    return None

    used_wrappers: dict[str, str] = {
        **local_wrappers,
        **dict.fromkeys(local_lazy_parser_factories, "lazy_parser_factory"),
    }
    if not touched_boundary:
        return [], {}, []
    return sorted(groups), used_wrappers, sorted(verified_boundaries)


def _verify_imported_wrapper_calls(
    tree: ast.Module,
    importer_mod: str,
    importer_is_package: bool,
    target_mod: str,
    wrapper_kinds: dict[str, str],
) -> set[str] | None:
    """Verify every call in ``tree`` to wrappers imported from ``target_mod``.

    Resolves relative imports (``node.level > 0``) identically to ``scan_module``,
    supports direct ``from`` and module-qualified imports, and requires EVERY
    binding to ``target_mod`` and EVERY wrapper in ``wrapper_kinds`` to have
    verified calls (failing closed on any unverified/escaped binding).
    """
    if not wrapper_kinds:
        return None
    nodes = _runtime_nodes(tree)
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    shadowed, by_name = _index_name_uses(nodes, parents)
    pytest_aliases = _pytest_aliases(tree, nodes, shadowed)
    importer_pkg = (
        importer_mod if importer_is_package else importer_mod.rpartition(".")[0]
    )
    short_mod = (
        target_mod.removeprefix("tests.") if target_mod.startswith("tests.") else ""
    )
    parent_pkg, _, leaf_mod = target_mod.rpartition(".")
    bound: dict[str, tuple[str, str]] = {}  # local -> (wrapper_name, kind)
    mod_aliases: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            pref = node.module or ""
            if node.level:
                parts = importer_pkg.split(".")
                if node.level > len(parts):
                    return None
                pref = ".".join(parts[: len(parts) - node.level + 1])
                if node.module:
                    pref += "." + node.module
            if pref in {target_mod, short_mod}:
                for alias in node.names:
                    if alias.name == "*":
                        return None
                    if alias.name in wrapper_kinds:
                        local = alias.asname or alias.name
                        if local in shadowed or local in mod_aliases:
                            return None
                        prev = bound.get(local)
                        if prev is not None and prev[0] != alias.name:
                            return None
                        bound[local] = (alias.name, wrapper_kinds[alias.name])
            elif parent_pkg and pref == parent_pkg:
                for alias in node.names:
                    if alias.name == "*":
                        return None
                    if alias.name == leaf_mod:
                        local = alias.asname or alias.name
                        if local in shadowed or local in bound:
                            return None
                        mod_aliases.add(local)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {target_mod, short_mod}:
                    if alias.asname is None and "." in alias.name:
                        # Unaliased dotted `import tests.test_owner`: fail closed.
                        return None
                    local = alias.asname or alias.name
                    if local in shadowed or local in bound:
                        return None
                    mod_aliases.add(local)
    if not bound and not mod_aliases:
        return None
    safe_loads: set[ast.Name] = set()

    def _mark_safe(call: ast.Call, kind: str) -> None:
        if kind == "run_wgsextract":
            for arg in call.args:
                if isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
                    safe_loads.add(arg.value)
        elif kind == "run_cli" and call.args:
            a0 = call.args[0]
            if isinstance(a0, ast.Name) and isinstance(a0.ctx, ast.Load):
                safe_loads.add(a0)
            elif isinstance(a0, (ast.List, ast.Tuple)):
                for elt in a0.elts:
                    if isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name):
                        safe_loads.add(elt.value)

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in bound:
            _mark_safe(node, bound[node.func.id][1])
        elif (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in mod_aliases
            and node.func.attr in wrapper_kinds
        ):
            _mark_safe(node, wrapper_kinds[node.func.attr])

    def _check_call(call: ast.Call, kind: str) -> set[str] | None:
        if kind not in {"run_wgsextract", "run_cli"}:
            return None
        if kind == "run_wgsextract":
            if call.keywords:
                return None
            expanded: list[ast.AST] = []
            for arg in call.args:
                if isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
                    sub = _resolve_local_unmutated_seq(arg.value, parents, safe_loads)
                    if sub is not None:
                        expanded.extend(sub)
                        continue
                expanded.append(arg)
            return _extract_groups_from_elts(
                expanded, parents, safe_loads, pytest_aliases
            )
        if not call.args:
            return None
        a0 = call.args[0]
        elts = _flatten_seq_expr(a0, parents, safe_loads)
        if elts is None:
            if isinstance(a0, ast.Name) and isinstance(a0.ctx, ast.Load):
                return _extract_groups_from_elts(
                    [a0], parents, safe_loads, pytest_aliases
                )
            return None
        return _extract_groups_from_elts(elts, parents, safe_loads, pytest_aliases)

    groups: set[str] = set()
    verified_wrapper_names: set[str] = set()
    for local, (wname, kind) in bound.items():
        uses = by_name.get(local, ())
        if not uses:
            return None
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (isinstance(parent, ast.Call) and parent.func is name_node):
                return None
            grps = _check_call(parent, kind)
            if grps is None:
                return None
            verified_wrapper_names.add(wname)
            groups.update(grps)
    for alias_name in mod_aliases:
        uses = by_name.get(alias_name, ())
        if not uses:
            return None
        for name_node in uses:
            if not isinstance(name_node.ctx, ast.Load):
                return None
            parent = parents.get(name_node)
            if not (isinstance(parent, ast.Attribute) and parent.value is name_node):
                return None
            if parent.attr.startswith("__"):
                # Reject reflective/dunder access (e.g. b.__dict__["_run"]("vcf")).
                return None
            if parent.attr not in wrapper_kinds:
                continue
            call_node = parents.get(parent)
            if not (isinstance(call_node, ast.Call) and call_node.func is parent):
                return None
            grps = _check_call(call_node, wrapper_kinds[parent.attr])
            if grps is None:
                return None
            verified_wrapper_names.add(parent.attr)
            groups.update(grps)
    if not set(wrapper_kinds).issubset(verified_wrapper_names):
        return None
    return groups


def registry_command_map(
    tree: ast.Module, argument: ast.AST | None
) -> tuple[tuple[str, str], ...] | None:
    """Resolve #804's finite CommandRegistration comprehension into ``(cli_name, module)`` pairs.

    Verifies the complete top-level ``COMMAND_MODULES = tuple(CommandRegistration(...) for ...)``
    contract with no rebinding, augmentation, mutation, or extra ``CommandRegistration`` calls.
    """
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
    # Verify COMMAND_MODULES is assigned exactly once at top level and never mutated/rebound.
    cm_assigns: list[ast.Assign | ast.AnnAssign] = []
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "COMMAND_MODULES"
        ):
            cm_assigns.append(stmt)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "COMMAND_MODULES"
            and stmt.value is not None
        ):
            cm_assigns.append(stmt)
    if len(cm_assigns) != 1:
        return None
    cm_stmt = cm_assigns[0]
    cm_target = (
        cm_stmt.targets[0] if isinstance(cm_stmt, ast.Assign) else cm_stmt.target
    )
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    # Reject any import-time / definition-time consumer of COMMAND_MODULES
    # (including ClassDef bodies, FunctionDef decorators/defaults/annotations —
    # ONLY FunctionDef.body / AsyncFunctionDef.body statements are skipped).
    def_body_nodes: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for bstmt in node.body:
                def_body_nodes.update(ast.walk(bstmt))
    for node in ast.walk(tree):
        if _is_non_name_rebind(node, "COMMAND_MODULES"):
            return None
        if isinstance(node, ast.Name) and node.id == "COMMAND_MODULES":
            if node is cm_target:
                continue
            if node not in def_body_nodes:
                return None
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                return None
            p = parents.get(node)
            if isinstance(p, (ast.AugAssign, ast.Attribute, ast.Subscript)):
                return None
    rhs = cm_stmt.value
    if not (
        isinstance(rhs, ast.Call)
        and isinstance(rhs.func, ast.Name)
        and rhs.func.id == "tuple"
        and len(rhs.args) == 1
        and not rhs.keywords
        and isinstance(rhs.args[0], ast.GeneratorExp)
    ):
        return None
    gen_node = rhs.args[0]
    # Reject any CommandRegistration(...) call outside this single verified comprehension.
    cr_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "CommandRegistration"
    ]
    if len(cr_calls) != 1 or cr_calls[0] is not gen_node.elt:
        return None
    if not (
        isinstance(gen_node.elt, ast.Call)
        and isinstance(gen_node.elt.func, ast.Name)
        and gen_node.elt.func.id == "CommandRegistration"
        and gen_node.elt.args
        and isinstance(gen_node.elt.args[0], ast.Name)
        and len(gen_node.generators) == 1
    ):
        return None
    generator = gen_node.generators[0]
    if (
        not isinstance(generator.target, ast.Name)
        or generator.target.id != gen_node.elt.args[0].id
        or generator.ifs
        or not isinstance(generator.iter, (ast.Tuple, ast.List))
    ):
        return None
    overrides: dict[str, str] = {}
    if len(gen_node.elt.args) == 2 and not gen_node.elt.keywords:
        name_expr = gen_node.elt.args[1]
        if not (
            isinstance(name_expr, ast.Call)
            and isinstance(name_expr.func, ast.Attribute)
            and name_expr.func.attr == "get"
            and isinstance(name_expr.func.value, ast.Dict)
            and len(name_expr.args) == 2
            and isinstance(name_expr.args[0], ast.Name)
            and name_expr.args[0].id == generator.target.id
            and isinstance(name_expr.args[1], ast.Name)
            and name_expr.args[1].id == generator.target.id
            and not name_expr.keywords
        ):
            return None
        for k_node, v_node in zip(
            name_expr.func.value.keys, name_expr.func.value.values, strict=True
        ):
            if not (
                isinstance(k_node, ast.Constant)
                and isinstance(k_node.value, str)
                and isinstance(v_node, ast.Constant)
                and isinstance(v_node.value, str)
            ):
                return None
            overrides[k_node.value] = v_node.value
    elif len(gen_node.elt.args) != 1 or gen_node.elt.keywords:
        return None
    pairs: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for item in generator.iter.elts:
        if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
            return None
        cli_name = overrides.get(item.value, item.value)
        if cli_name in seen_names:
            return None
        seen_names.add(cli_name)
        pairs.append((cli_name, REGISTRATION_PREFIX + item.value))
    return tuple(pairs)


def registry_targets(
    tree: ast.Module, argument: ast.AST | None
) -> tuple[str, ...] | None:
    """Resolve #804's finite CommandRegistration comprehension explicitly."""
    pairs = registry_command_map(tree, argument)
    return None if pairs is None else tuple(target for _, target in pairs)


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
        self.edges_no_registry: dict[str, set[str]] = {}
        self.import_edges_no_registry: dict[str, set[str]] = {}
        self.fixture_cache: dict[tuple[Path, bool], set[str]] = {}
        self.reach_cache: dict[tuple[str, bool], frozenset[str]] = {}
        self.unsafe: set[str] = set()
        self.scans: dict[str, FileScan | None] = {}
        self.lazy_exports: dict[str, dict[str, str]] = {}
        self.lazy_defined: dict[str, set[str]] = {}
        self.lazy_bindings: dict[str, dict[str, set[str]]] = {}
        self.registry_map: dict[str, str] = {}
        self.module_cli_groups: dict[str, frozenset[str] | None] = {}
        self.extra_cli_callers: set[str] = set()
        self._parse_fn = parse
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
                self.lazy_defined[name] = set(scan.get("lazy_defined") or ())
        self._resolve_lazy_bindings()
        for name, file in self.files.items():
            scan = self.scans[name]
            if scan is None:
                self.edges[name] = set()
                self.import_edges[name] = set()
                self.unsafe.add(name)
                continue
            imports, references = self.resolve(name, file, scan)
            self.import_edges[name] = imports
            self.edges[name] = imports | references
        self._init_lazy_cli_dispatch()

    def _init_lazy_cli_dispatch(self) -> None:
        """Prepare command-scoped registry edges when all CLI entrypoints verify lazy."""
        self.lazy_cli_verified = (
            bool(self.registry_map)
            and COMMAND_REGISTRY not in self.unsafe
            and (
                CLI_PARSER not in self.files
                or (
                    (ps := self.scans.get(CLI_PARSER)) is not None
                    and ps.get("lazy_cli_entrypoint") == "parser"
                )
            )
            and (
                CLI_MAIN not in self.files
                or (
                    (ms := self.scans.get(CLI_MAIN)) is not None
                    and ms.get("lazy_cli_entrypoint") == "main"
                )
            )
            and (
                CLI_HELPERS not in self.files
                or (
                    (hs := self.scans.get(CLI_HELPERS)) is not None
                    and hs.get("lazy_cli_entrypoint") == "cli_helpers"
                )
            )
            and (
                IN_PROCESS_CLI not in self.files
                or (
                    (ips := self.scans.get(IN_PROCESS_CLI)) is not None
                    and ips.get("lazy_cli_entrypoint") == "in_process_cli"
                )
            )
            and (
                VCF_CLI_HELPERS not in self.files
                or (
                    (vcs := self.scans.get(VCF_CLI_HELPERS)) is not None
                    and vcs.get("lazy_cli_entrypoint") == "vcf_cli_helpers"
                )
            )
        )
        if not self.lazy_cli_verified:
            self.edges_no_registry = self.edges
            self.import_edges_no_registry = self.import_edges
            return
        reg_targets = set(self.registry_map.values())
        self.edges_no_registry = {
            mod: (es - reg_targets if mod == COMMAND_REGISTRY else es)
            for mod, es in self.edges.items()
        }
        self.import_edges_no_registry = {
            mod: (es - reg_targets if mod == COMMAND_REGISTRY else es)
            for mod, es in self.import_edges.items()
        }
        # Track any symbol imported/accessed from another module so local CLI
        # wrappers are verified at every cross-module call site (fail closed on
        # star imports, escaped module bindings, or unverified external calls).
        external_uses: dict[str, dict[str, set[str] | None]] = {}
        for other_mod, scan in self.scans.items():
            if scan is None:
                continue
            for kind, value in scan["ops"]:
                if kind == "from_attr":
                    prefix, attr = value
                    canon = self._canonical_name(prefix)
                    if canon == other_mod:
                        continue
                    mod_map = external_uses.setdefault(canon, {})
                    if attr == "*":
                        mod_map[other_mod] = None
                    else:
                        bucket = mod_map.setdefault(other_mod, set())
                        if bucket is not None:
                            bucket.add(attr)
                elif kind == "bound_module":
                    target_mod, attrs = value
                    canon = self._canonical_name(target_mod)
                    if canon == other_mod:
                        continue
                    mod_map = external_uses.setdefault(canon, {})
                    if attrs is None:
                        mod_map[other_mod] = None
                    else:
                        bucket = mod_map.setdefault(other_mod, set())
                        if bucket is not None:
                            bucket.update(attrs)
        known_cmds = set(self.registry_map)
        for mod, scan in self.scans.items():
            if mod in CLI_BOUNDARY:
                continue
            if scan is None or scan.get("cli_groups") is None:
                self.module_cli_groups[mod] = None
                continue
            # Ironclad invariant (#1): EVERY resolved edge to CLI_BOUNDARY must
            # have a matching verified boundary proof from _scan_cli_groups;
            # any unrecognized boundary edge (e.g. aliased import_module) MUST
            # fail closed to ALL groups (None), never zero!
            actual_boundaries = self.edges_no_registry.get(mod, set()) & CLI_BOUNDARY
            verified_boundaries = set(scan.get("verified_cli_boundaries") or ())
            if actual_boundaries - verified_boundaries:
                self.module_cli_groups[mod] = None
                continue
            # If any ancestor conftest.py overrides pytest's `monkeypatch` fixture
            # (or failed to parse), fail closed on any module using verified
            # _vcf_cli_helpers (which may have narrowed install_cached_build_parser).
            if VCF_CLI_HELPERS in verified_boundaries:
                mod_file = self.files.get(mod)
                if mod_file is not None:
                    conftest_overridden = False
                    for parent in (mod_file.parent, *mod_file.parent.parents):
                        conftest = parent / "conftest.py"
                        if conftest.is_file():
                            cname = ".".join(
                                conftest.relative_to(self.root).with_suffix("").parts
                            )
                            cscan = self.scans.get(cname)
                            if cscan is None or cscan.get(
                                "overrides_monkeypatch_fixture"
                            ):
                                conftest_overridden = True
                                break
                        if parent == self.root:
                            break
                    if conftest_overridden:
                        self.module_cli_groups[mod] = None
                        continue
            raw_groups = scan["cli_groups"]
            if all(cmd in known_cmds for cmd in raw_groups):
                self.module_cli_groups[mod] = frozenset(raw_groups)
            else:
                self.module_cli_groups[mod] = None
        # Verify cross-module imports of any local CLI wrappers.
        for mod, scan in self.scans.items():
            if mod in CLI_BOUNDARY or scan is None:
                continue
            wrappers: dict[str, str] = scan.get("local_cli_wrappers") or {}
            if not wrappers or self.module_cli_groups.get(mod) is None:
                continue
            importers = external_uses.get(mod, {})
            for other_mod, attrs in importers.items():
                if attrs is None:
                    # Star import or escaped module binding: fail both closed.
                    self.module_cli_groups[mod] = None
                    self.module_cli_groups[other_mod] = None
                    self.extra_cli_callers.add(other_mod)
                    break
                if any(a.startswith("__") for a in attrs):
                    # Reflective/dunder access (e.g. b.__dict__["_run"]("vcf")) fails closed even with no direct wrapper call.
                    self.module_cli_groups[other_mod] = None
                    self.extra_cli_callers.add(other_mod)
                    continue
                used = {w: wrappers[w] for w in attrs if w in wrappers}
                if not used:
                    continue
                self.extra_cli_callers.add(other_mod)
                if self.module_cli_groups.get(other_mod) is None:
                    continue
                try:
                    file_path = self.files[other_mod]
                    other_tree = (
                        self._parse_fn(file_path)
                        if self._parse_fn is not None
                        else ast.parse(file_path.read_text(encoding="utf-8"))
                    )
                except (SyntaxError, ValueError, OSError):
                    self.module_cli_groups[other_mod] = None
                    continue
                extra = _verify_imported_wrapper_calls(
                    other_tree,
                    other_mod,
                    file_path.name == "__init__.py",
                    mod,
                    used,
                )
                if extra is None or not all(cmd in known_cmds for cmd in extra):
                    self.module_cli_groups[other_mod] = None
                else:
                    existing = self.module_cli_groups[other_mod]
                    assert existing is not None
                    self.module_cli_groups[other_mod] = existing | extra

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
        if fail_open_all or attr is None or attr in {"*", "__getattr__"}:
            targets: set[str] = set()
            for target_mod in table.values():
                targets.update(self.module(target_mod))
            return targets
        if attr in table:
            return self.module(table[attr])
        if attr in self.lazy_defined.get(pkg, ()):
            return set()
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
                canonical_prefix = self._canonical_name(prefix)
                if canonical_prefix in self.lazy_exports:
                    result.update(self._lazy_targets(canonical_prefix, attr))
                elif attr == "*" and (
                    mod_bindings := self.lazy_bindings.get(canonical_prefix)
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
            elif kind == "registry" and all(
                target in self.files for _, target in value
            ):
                if name == COMMAND_REGISTRY:
                    self.registry_map = dict(value)
                for _, target in value:
                    result.update(self.module(target))
            else:
                self.unsafe.add(name)
        return result, references

    @staticmethod
    def _traverse(
        edges: dict[str, set[str]], seeds: set[str] | list[str], seen: set[str]
    ) -> None:
        pending = [node for node in seeds if node not in seen]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(edges.get(current, set()) - seen)

    def reaches(self, name: str, *, imports_only: bool = False) -> frozenset[str]:
        key = (name, imports_only)
        if key in self.reach_cache:
            return self.reach_cache[key]
        full_edges = self.import_edges if imports_only else self.edges
        if not self.lazy_cli_verified or name in CLI_BOUNDARY:
            seen: set[str] = set()
            self._traverse(full_edges, [name], seen)
            self.reach_cache[key] = frozenset(seen)
            return self.reach_cache[key]
        base_edges = (
            self.import_edges_no_registry if imports_only else self.edges_no_registry
        )
        seen = set()
        self._traverse(base_edges, [name], seen)
        if COMMAND_REGISTRY not in seen:
            self.reach_cache[key] = frozenset(seen)
            return self.reach_cache[key]
        # Soundness fixpoint: expand only the CLI command groups invoked by
        # every reachable caller of CLI_BOUNDARY; fail closed to all groups if
        # any caller is unverified or invokes dynamic/help/unknown commands.
        expanded_callers: set[str] = set()
        expanded_regs: set[str] = set()
        while True:
            callers = {
                mod
                for mod in seen - CLI_BOUNDARY - expanded_callers
                if (base_edges.get(mod, set()) & CLI_BOUNDARY)
                or mod in self.extra_cli_callers
            }
            if not callers:
                if not expanded_callers:
                    self._traverse(full_edges, list(self.registry_map.values()), seen)
                break
            expanded_callers.update(callers)
            new_regs: set[str] = set()
            fail_closed = False
            for caller in callers:
                groups = self.module_cli_groups.get(caller)
                if groups is None:
                    fail_closed = True
                    break
                for cmd in groups:
                    reg_mod = self.registry_map[cmd]
                    if reg_mod not in expanded_regs:
                        new_regs.add(reg_mod)
            if fail_closed:
                self._traverse(full_edges, list(self.registry_map.values()), seen)
                break
            if not new_regs:
                break
            expanded_regs.update(new_regs)
            self._traverse(base_edges, new_regs, seen)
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
        packaged_readers = PACKAGED_ASSET_READERS.get(path)
        known_packaged_asset = bool(
            packaged_readers
            and (root / path).is_file()
            and all(reader in by_path for reader in packaged_readers)
        )
        if not known_only and (
            path in {"pyproject.toml", "pixi.toml", "pixi.lock"}
            or (
                path.startswith("src/wgsextract_cli/")
                and not path.endswith(".py")
                and not schema
                and not known_packaged_asset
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
        if packaged_readers:
            readers.update(packaged_readers)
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
        elif known_packaged_asset and packaged_readers:
            changed_modules.update(by_path[reader] for reader in packaged_readers)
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
        "src/wgsextract_cli/core/_managed_binary_paths.py",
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
