"""AST utilities, lazy-export analysis, and binding/alias helpers for test selection."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from importlib.util import resolve_name


def _enclosing_function(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return cur
        cur = parents.get(cur)
    return None


def _call_argument(call: ast.Call, index: int, keyword: str) -> ast.AST | None:
    if index < len(call.args):
        return call.args[index]
    return next((arg.value for arg in call.keywords if arg.arg == keyword), None)


_DEFINITIONS = frozenset({ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef})
_IMPORTS = frozenset({ast.Import, ast.ImportFrom})
_PATTERN_BINDINGS = frozenset(
    {ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping}
)
_BINDINGS = _DEFINITIONS | _IMPORTS | _PATTERN_BINDINGS | frozenset({ast.Name, ast.arg})
_NAME_USES = _DEFINITIONS | _PATTERN_BINDINGS | frozenset({ast.Name})
_REBINDINGS = _IMPORTS | _PATTERN_BINDINGS | frozenset({ast.Name, ast.Attribute})


def _nodes_of(nodes: Iterable[ast.AST], kinds: frozenset[type]) -> list[ast.AST]:
    """The nodes of exactly these classes, in order; ``ast.parse`` makes no subclasses.

    Most nodes match none of a scan's ``isinstance`` branches, so one class
    lookup each costs far less than trying every branch.
    """
    return [node for node in nodes if type(node) in kinds]


def _fast_walk_with_parents(
    tree: ast.AST,
) -> tuple[list[ast.AST], dict[ast.AST, ast.AST]]:
    """Single-pass DFS AST walk returning ``(nodes, parents)`` without ``ast.iter_fields`` overhead."""
    nodes: list[ast.AST] = []
    parents: dict[ast.AST, ast.AST] = {}
    stack: list[ast.AST] = [tree]
    ast_cls = ast.AST
    list_cls = list
    while stack:
        node = stack.pop()
        nodes.append(node)
        d = node.__dict__
        children: list[ast.AST] = []
        for field in node._fields:
            value = d.get(field)
            if isinstance(value, ast_cls):
                parents[value] = node
                children.append(value)
            elif isinstance(value, list_cls):
                for item in value:
                    if isinstance(item, ast_cls):
                        parents[item] = node
                        children.append(item)
        if children:
            stack.extend(reversed(children))
    return nodes, parents


def _writes_type_checking(node: ast.AST) -> bool:
    """Whether a node assigns or deletes a ``TYPE_CHECKING`` attribute."""
    if type(node) is ast.Attribute:
        return node.attr == "TYPE_CHECKING" and not isinstance(node.ctx, ast.Load)
    if type(node) is not ast.Call:
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name in {"setattr", "delattr"} and any(
        isinstance(arg, ast.Constant) and arg.value == "TYPE_CHECKING"
        for arg in node.args
    )


def _runtime_nodes_and_parents(
    tree: ast.Module,
) -> tuple[list[ast.AST], dict[ast.AST, ast.AST], list[ast.AST]]:
    """Walk AST nodes reachable at runtime, skipping ``if TYPE_CHECKING:`` bodies.

    Returns ``(runtime_nodes, parents, all_nodes)`` in a single pass for files
    without ``TYPE_CHECKING`` imports.
    """
    all_nodes, all_parents = _fast_walk_with_parents(tree)
    tc_names: set[str] = set()
    typing_names: set[str] = set()
    shadowed: set[str] = set()
    for node in _nodes_of(all_nodes, _BINDINGS):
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
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                shadowed.add(node.id)
        elif isinstance(node, ast.arg):
            shadowed.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            shadowed.add(node.name)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                shadowed.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name:
                shadowed.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                shadowed.add(node.rest)
    tc_names -= shadowed
    typing_names -= shadowed
    if not tc_names and not typing_names:
        return all_nodes, all_parents, all_nodes
    if any(_writes_type_checking(node) for node in all_nodes):
        return all_nodes, all_parents, all_nodes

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
    parents: dict[ast.AST, ast.AST] = {}
    pending: list[ast.AST] = [tree]
    ast_cls = ast.AST
    list_cls = list
    while pending:
        current = pending.pop()
        nodes.append(current)
        if type(current) is ast.ImportFrom and any(
            alias.name == "*" for alias in current.names
        ):
            return all_nodes, all_parents, all_nodes
        if type(current) is ast.If and is_type_checking_guard(current.test):
            parents[current.test] = current
            pending.append(current.test)
            for stmt in reversed(current.orelse):
                parents[stmt] = current
                pending.append(stmt)
        else:
            d = current.__dict__
            children: list[ast.AST] = []
            for field in current._fields:
                value = d.get(field)
                if isinstance(value, ast_cls):
                    parents[value] = current
                    children.append(value)
                elif isinstance(value, list_cls):
                    for item in value:
                        if isinstance(item, ast_cls):
                            parents[item] = current
                            children.append(item)
            if children:
                pending.extend(reversed(children))
    return nodes, parents, all_nodes


def _runtime_nodes(tree: ast.Module) -> list[ast.AST]:
    """Walk AST nodes reachable at runtime, skipping ``if TYPE_CHECKING:`` bodies."""
    return _runtime_nodes_and_parents(tree)[0]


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
    for node in _nodes_of(nodes, _NAME_USES):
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
    for node in _nodes_of(nodes, _REBINDINGS):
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
    *,
    mutated_rebound: tuple[set[str], dict[str, int]] | None = None,
) -> set[str]:
    """Return top-level ``import <target_mod> [as alias]`` names never rebound, deleted, shadowed, or attr-written."""
    rebound, import_counts = (
        mutated_rebound
        if mutated_rebound is not None
        else _mutated_or_rebound_names(nodes, shadowed)
    )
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
    *,
    mutated_rebound: tuple[set[str], dict[str, int]] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Return unshadowed, never-rebound, never-attr-written top-level ``(patch_funcs, mock_mods, unittest_mods)``."""
    rebound, import_counts = (
        mutated_rebound
        if mutated_rebound is not None
        else _mutated_or_rebound_names(nodes, shadowed)
    )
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
