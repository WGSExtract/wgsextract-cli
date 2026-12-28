"""Ratchet Python process-environment access sites in the CLI's src/ tree.

This is a syntactic check. It follows simple aliases in their lexical scopes
without tracking rebinding order, object attributes, calls, or imports from
other application modules.
"""

from __future__ import annotations

import ast
import json
import tokenize
from collections import defaultdict
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = Path("scripts/check_env_settings_allowlist.json")
_ENV_APIS = {"environ", "environb", "getenv", "getenvb", "putenv", "unsetenv"}
_ENV_PREFILTER_TOKENS = ("environ", "getenv", "putenv", "unsetenv", "expandvars")
_KEY_METHODS = {"get", "pop", "setdefault", "__getitem__", "__setitem__", "__delitem__"}
_FUNCTION_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_DEFINITION_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_COMPREHENSION_SCOPES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _local_names(scope: ast.AST, nodes: list[ast.AST]) -> set[str]:
    names: set[str] = set()
    if isinstance(scope, _FUNCTION_SCOPES):
        names.update(
            arg.arg
            for arg in ast.iter_child_nodes(scope.args)
            if isinstance(arg, ast.arg)
        )
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(
                alias.asname or alias.name.split(".")[0] for alias in node.names
            )
        elif isinstance(node, _DEFINITION_SCOPES):
            names.add(node.name)
        elif (
            isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
            and node.name
        ):
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _environment_bindings(
    nodes: list[ast.AST], inherited: Mapping[str, str], local_names: set[str]
) -> dict[str, str]:
    bindings = {name: api for name, api in inherited.items() if name not in local_names}
    assignments: list[tuple[str, ast.expr]] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            for name in node.names:
                if name.name == "os" or name.name.startswith("os."):
                    if not name.asname:
                        bindings["os"] = "os"
                    elif name.name in {"os", "os.path"}:
                        bindings[name.asname] = name.name
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for name in node.names:
                if node.module == "os":
                    if name.name == "*":
                        bindings.update((api, api) for api in _ENV_APIS)
                        bindings["path"] = "os.path"
                    elif name.name in _ENV_APIS:
                        bindings[name.asname or name.name] = name.name
                    elif name.name == "path":
                        bindings[name.asname or name.name] = "os.path"
                elif node.module == "os.path" and name.name in {"expandvars", "*"}:
                    bindings[name.asname or "expandvars"] = "expandvars"
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            assignments.extend(
                (target.id, node.value)
                for target in targets
                if isinstance(target, ast.Name)
            )
    while True:
        resolved = {
            name: api
            for name, value in assignments
            if name not in bindings and (api := _binding(value, bindings)) is not None
        }
        if not resolved:
            return bindings
        bindings.update(resolved)


def _scoped_environment_bindings(
    tree: ast.Module,
    nodes: list[ast.AST],
    parents: Mapping[ast.AST, ast.AST],
    constants: Mapping[str, str] | None = None,
) -> dict[ast.AST, dict[str, str]]:
    node_scopes: dict[ast.AST, ast.AST] = {tree: tree}
    scope_nodes: dict[ast.AST, list[ast.AST]] = {tree: []}
    for node in nodes[1:]:
        # AST operators and expression contexts are shared between parents.
        if isinstance(
            node, (ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.expr_context)
        ):
            continue
        parent = parents[node]
        scope = node_scopes[parent]
        # Defaults, annotations, decorators and bases use the enclosing scope.
        if isinstance(parent, _DEFINITION_SCOPES) and isinstance(node, ast.stmt):
            scope = parent
        elif isinstance(parent, ast.Lambda) and node is parent.body:
            scope = parent
        elif isinstance(parent, _COMPREHENSION_SCOPES):
            scope = parent
        elif isinstance(parent, ast.comprehension) and node is parent.iter:
            container = parents[parent]
            assert isinstance(container, _COMPREHENSION_SCOPES)
            if parent is container.generators[0]:
                scope = node_scopes[container]
        node_scopes[node] = scope
        scope_nodes.setdefault(scope, []).append(node)

    scope_bindings: dict[ast.AST, dict[str, str]] = {}
    for scope, members in scope_nodes.items():
        inherited = {}
        if scope is not tree:
            outer = node_scopes[scope]
            # Class locals aren't visible to enclosed functions or classes.
            while isinstance(outer, ast.ClassDef):
                outer = node_scopes[outer]
            inherited = scope_bindings[outer]
        local_names = _local_names(scope, members)
        if constants is not None:
            scope_bindings[scope] = (
                dict(constants)
                if scope is tree
                else {
                    name: value
                    for name, value in inherited.items()
                    if name not in local_names
                }
            )
        else:
            scope_bindings[scope] = _environment_bindings(
                members, inherited, local_names
            )
    return {node: scope_bindings[scope] for node, scope in node_scopes.items()}


def _binding(node: ast.AST, bindings: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return bindings.get(node.id)
    if isinstance(node, ast.Attribute):
        owner = _binding(node.value, bindings)
        if owner == "os" and node.attr in _ENV_APIS:
            return node.attr
        if owner == "os" and node.attr == "path":
            return "os.path"
        if owner == "os.path" and node.attr == "expandvars":
            return "expandvars"
    return None


def _is_child_env_expansion(
    node: ast.AST, parent: ast.AST, parents: Mapping[ast.AST, ast.AST]
) -> bool:
    return (
        isinstance(parent, ast.Dict)
        and any(
            k is None and v is node
            for k, v in zip(parent.keys, parent.values, strict=True)
        )
        and isinstance(keyword := parents[parent], ast.keyword)
        and keyword.arg == "env"
        and isinstance(parents[keyword], ast.Call)
    )


def environment_sites(tree: ast.Module) -> Iterator[tuple[int, str]]:
    """Yield (line, API/operation/key) independent of formatting and line shifts."""
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    bindings = _scoped_environment_bindings(tree, nodes, parents)
    constants: dict[str, ast.Constant] = {}
    for node in nodes:
        if (
            isinstance(node, ast.Assign)
            and parents[node] is tree
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, (str, bytes))
        ):
            constants.update(
                (t.id, node.value) for t in node.targets if isinstance(t, ast.Name)
            )

    scoped_constants = _scoped_environment_bindings(
        tree,
        nodes,
        parents,
        {name: ast.unparse(value) for name, value in constants.items()},
    )

    def key(expr: ast.expr) -> str:
        if isinstance(expr, ast.Name):
            return scoped_constants[expr].get(expr.id, expr.id)
        return ast.unparse(expr)

    for node in nodes:
        if not isinstance(node, (ast.Attribute, ast.Name)):
            continue
        api = _binding(node, bindings[node])
        if api is None or api in {"os", "os.path"}:
            continue
        parent = parents[node]
        if api in {"environ", "environb"} and _is_child_env_expansion(
            node, parent, parents
        ):
            continue
        signature = api
        target = node
        if (
            isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
            and parent.value is node
        ):
            signature += " alias"
        elif isinstance(parent, ast.Subscript) and parent.value is node:
            signature += f" {type(parent.ctx).__name__}[{key(parent.slice)}]"
        elif isinstance(parent, ast.Compare) and node in parent.comparators:
            index = parent.comparators.index(node)
            if isinstance(parent.ops[index], (ast.In, ast.NotIn)):
                left = parent.comparators[index - 1] if index else parent.left
                signature += f" contains {key(left)}"
        else:
            if isinstance(parent, ast.Attribute) and parent.value is node:
                signature += f".{parent.attr}"
                target, parent = parent, parents[parent]
            if isinstance(parent, ast.Call) and parent.func is target:
                signature += "()"
                if target is node or (
                    isinstance(target, ast.Attribute) and target.attr in _KEY_METHODS
                ):
                    argument = (
                        parent.args[0]
                        if parent.args
                        else next(
                            (kw.value for kw in parent.keywords if kw.arg == "key"),
                            None,
                        )
                    )
                    if argument is not None:
                        signature += f" {key(argument)}"
        yield node.lineno, signature


def source_sites(root: Path) -> Iterator[tuple[str, int, str]]:
    for path in sorted((root / "src").rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        with tokenize.open(path) as stream:
            source = stream.read()
        if not any(token in source for token in _ENV_PREFILTER_TOKENS):
            continue
        tree = ast.parse(source, filename=relative)
        for line, site in sorted(environment_sites(tree)):
            yield relative, line, site


def find_new_environment_sites(
    root: Path, allowlist: Mapping[str, Mapping[str, int]]
) -> list[str]:
    locations: dict[tuple[str, str], list[int]] = defaultdict(list)
    for path, line, site in source_sites(root):
        locations[path, site].append(line)
    findings = []
    for (path, site), lines in locations.items():
        allowed = allowlist.get(path, {}).get(site, 0)
        if len(lines) > allowed:
            line_list = ", ".join(map(str, lines))
            findings.append(
                f"{path}: {len(lines)} sites of {site} (allowed {allowed}) at lines {line_list}"
            )
    for path, sites in allowlist.items():
        for site, allowed in sites.items():
            observed = len(locations.get((path, site), ()))
            if observed < allowed:
                findings.append(
                    f"{path}: stale allowance for {site}: {observed} sites (allowed {allowed}); "
                    f"{'lower to ' + str(observed) if observed else 'remove the entry'}"
                )
    return findings


def main() -> int:
    allowlist = cast(
        dict[str, dict[str, int]],
        json.loads((ROOT / ALLOWLIST).read_text(encoding="utf-8")),
    )
    findings = find_new_environment_sites(ROOT, allowlist)
    if findings:
        print(
            "Use config.toml for persistent settings and flags for per-run overrides:"
        )
        print(*findings, sep="\n")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
