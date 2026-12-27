"""CLI command-group extraction and wrapper-call verification for test selection."""

from __future__ import annotations

import ast
from collections.abc import Sequence

from scripts._ci_select_ast import (
    _DEFINITIONS,
    _IMPORTS,
    _call_argument,
    _enclosing_function,
    _index_name_uses,
    _is_build_parser_call,
    _is_lazy_true_build_parser,
    _is_non_name_rebind,
    _is_verified_patch_receiver,
    _mutated_or_rebound_names,
    _nodes_of,
    _runtime_nodes,
    _unconditional_patch_bindings,
    _unconditional_top_level_aliases,
)
from scripts._ci_select_constants import (
    _CLI_ALWAYS_ALL_BOUNDARY,
    _GLOBAL_BOOL_FLAGS,
    _GLOBAL_VALUE_FLAGS,
    _SAFE_PARSER_NON_BUILDER_EXPORTS,
    APP_PACKAGE,
    APP_PREFIX,
    CHILD_COMMAND,
    CLI_HELPERS,
    CLI_MAIN,
    CLI_PARSER,
    IN_PROCESS_CLI,
    VCF_CLI_HELPERS,
    VCF_PIPELINE_HELPERS,
    VEP_PGS_HELPERS,
)

_DYNAMIC_IMPORT_USES = _IMPORTS | frozenset({ast.Name, ast.Attribute})
_BOUNDARY_USES = _IMPORTS | frozenset({ast.Call, ast.Constant})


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
        if token in {"--version", "-V"} and idx == len(elts) - 1:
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
    tree: ast.Module,
    nodes: list[ast.AST],
    shadowed: set[str],
    *,
    mutated_rebound: tuple[set[str], dict[str, int]] | None = None,
) -> set[str]:
    """Collect unconditional, never-rebound top-level ``import pytest [as alias]`` bindings."""
    return _unconditional_top_level_aliases(
        tree, nodes, "pytest", shadowed, mutated_rebound=mutated_rebound
    )


def _pytest_monkeypatch_class_aliases(
    tree: ast.Module,
    nodes: list[ast.AST],
    shadowed: set[str],
    *,
    mutated_rebound: tuple[set[str], dict[str, int]] | None = None,
) -> set[str]:
    """Collect unconditional, never-rebound top-level ``from pytest import MonkeyPatch`` bindings."""
    rebound, import_counts = (
        mutated_rebound
        if mutated_rebound is not None
        else _mutated_or_rebound_names(nodes, shadowed)
    )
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


def _overrides_monkeypatch_fixture(
    tree: ast.Module, *, all_nodes: list[ast.AST] | None = None
) -> bool:
    """True when ``tree`` defines, aliases, or could dynamically shadow pytest's ``monkeypatch`` fixture."""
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
    suspect_decs: list[ast.Call] = []
    walk_nodes = all_nodes if all_nodes is not None else ast.walk(tree)
    for node in _nodes_of(walk_nodes, _DEFINITIONS):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "monkeypatch":
                return True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if not isinstance(dec, ast.Call):
                        continue
                    for kw in dec.keywords:
                        if kw.arg is None or (
                            kw.arg == "name"
                            and (
                                not (
                                    isinstance(kw.value, ast.Constant)
                                    and isinstance(kw.value.value, str)
                                )
                                or kw.value.value == "monkeypatch"
                            )
                        ):
                            suspect_decs.append(dec)
                            break
    if not suspect_decs:
        return False
    fixture_names = _fixture_decorator_names(tree)
    return any(
        _is_any_fixture_decorator_call(dec, fixture_names) is not None
        for dec in suspect_decs
    )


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


def _literal_resource_anchors(
    local: str,
    parents: dict[ast.AST, ast.AST],
    shadowed: set[str],
    by_name: dict[str, list[ast.Name]],
) -> set[str] | None:
    """Return the application packages named in ``files("...")`` calls.

    ``files`` imports its anchor, so a computed anchor, or any use other than a
    direct call with one literal, could load any command: return None.
    """
    if local in shadowed:
        return None
    anchors: set[str] = set()
    for use in by_name.get(local, ()):
        call = parents.get(use)
        if not (
            isinstance(use.ctx, ast.Load)
            and isinstance(call, ast.Call)
            and call.func is use
            and len(call.args) == 1
            and not call.keywords
            and isinstance(call.args[0], ast.Constant)
            and isinstance(anchor := call.args[0].value, str)
            and (anchor == APP_PACKAGE or anchor.startswith(APP_PREFIX))
        ):
            return None
        anchors.add(anchor)
    return anchors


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

    Returns ``([], {}, [])`` if the module has no direct interaction with
    ``CLI_BOUNDARY`` and defines no local lazy parser factory.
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
    resource_anchors: set[str] = set()
    for node in _nodes_of(nodes, _DYNAMIC_IMPORT_USES):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib" or alias.name.startswith("importlib."):
                    return None
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and (
                node.module == "importlib"
                or (node.module is not None and node.module.startswith("importlib."))
            ):
                if node.module != "importlib.resources":
                    return None
                for alias in node.names:
                    if alias.name == "as_file":
                        continue
                    if alias.name != "files":
                        return None
                    anchors = _literal_resource_anchors(
                        alias.asname or alias.name, parents, shadowed, by_name
                    )
                    if anchors is None:
                        return None
                    resource_anchors.update(anchors)
        elif isinstance(node, ast.Name) and node.id in all_dyn_names:
            return None
        elif isinstance(node, ast.Attribute) and node.attr in {
            "import_module",
            "__import__",
        }:
            return None

    bound_funcs: dict[str, str] = {}
    bound_mods: dict[str, str] = {}
    # ImportGraph also checks that each resource anchor is a known module.
    verified_boundaries: set[str] = set(resource_anchors)
    touched_boundary = False
    has_boundary_string = False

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

    for node in _nodes_of(nodes, _BOUNDARY_USES):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = CLI_HELPERS if alias.name == "cli_helpers" else alias.name
                if target in _CLI_ALWAYS_ALL_BOUNDARY or target == CHILD_COMMAND:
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
                if full in _CLI_ALWAYS_ALL_BOUNDARY or full == CHILD_COMMAND:
                    return None
                if prefix == CHILD_COMMAND:
                    touched_boundary = True
                    verified_boundaries.add(prefix)
                    if alias.name != "run_child_command" or not bind_func(
                        alias.asname or alias.name, "run_child_command"
                    ):
                        return None
                    continue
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
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if (
                name.startswith("tests.")
                and val in {"wgsextract", "wgsextract-cli", "wgsextract_cli"}
                and isinstance(parents.get(node), (ast.List, ast.Tuple))
            ) or val.startswith(APP_PREFIX):
                has_boundary_string = True

    # A local lazy parser factory can call a re-exported build_parser with no
    # boundary import, so its uses must still be validated below.
    if (
        not touched_boundary
        and not has_boundary_string
        and not local_lazy_parser_factories
    ):
        return [], {}, []

    mutated_rebound = _mutated_or_rebound_names(nodes, shadowed)
    exec_sinks = _recognized_exec_sinks(nodes, shadowed)
    pytest_aliases = _pytest_aliases(
        tree, nodes, shadowed, mutated_rebound=mutated_rebound
    )
    sys_aliases = _unconditional_top_level_aliases(
        tree, nodes, "sys", shadowed, mutated_rebound=mutated_rebound
    )
    patch_funcs, mock_mods, unittest_mods = _unconditional_patch_bindings(
        tree, nodes, shadowed, mutated_rebound=mutated_rebound
    )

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
        if kind == "run_child_command":
            # The helper runs the command itself, so its later arguments can't
            # change which group the first one names.
            group = _extract_argv_group(call.args[:1])
            return None if group is None else {group} - {""}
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
            if val == f"{CHILD_COMMAND}.run_command":
                # A test replacing the runner behind the helper starts nothing.
                touched_boundary = True
                verified_boundaries.add(CHILD_COMMAND)
            elif val == CHILD_COMMAND or val.startswith(CHILD_COMMAND + "."):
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
    if not touched_boundary and not local_lazy_parser_factories:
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
