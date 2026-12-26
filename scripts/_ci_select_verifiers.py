"""AST verifiers for lazy CLI entrypoints and test CLI helper modules."""

from __future__ import annotations

import ast

from scripts._ci_select_ast import (
    _enclosing_function,
    _index_name_uses,
    _is_argv_passthrough_expr,
    _is_build_parser_call,
    _is_lazy_true_build_parser,
    _is_non_name_rebind,
    _mutated_or_rebound_names,
    _unconditional_top_level_aliases,
)
from scripts._ci_select_constants import (
    APP_PACKAGE,
    APP_PREFIX,
    CLI_MAIN,
    CLI_PARSER,
    COMMAND_REGISTRY,
)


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


# (module, name) for each allowed import, kept out of the source below so the
# selector does not read this module as a script that imports the application.
_CHILD_COMMAND_IMPORTS = {
    ("subprocess", None),
    ("sys", None),
    ("collections.abc", "Sequence"),
    (f"{APP_PREFIX}core", "online_only"),
    (f"{APP_PREFIX}core.config", "config_args"),
    (f"{APP_PREFIX}core.utils", "run_command"),
    (f"{APP_PREFIX}core.workspace_activity", "forward_workspace_admission"),
}
_CHILD_COMMAND_FUNCTION = f"""
def run_child_command(
    group: str, args: Sequence[str], *, keep_awake: bool | None = None
) -> subprocess.CompletedProcess[str]:
    return run_command(
        forward_workspace_admission(
            [
                sys.executable,
                "-m",
                "{CLI_MAIN}",
                *config_args(keep_awake=keep_awake),
                group,
                *args,
                *online_only.child_args(),
            ]
        ),
        capture_output=True,
    )
"""


def _is_verified_child_command(tree: ast.Module) -> bool:
    """Verify core.child_command only runs the group named by its first argument.

    The helper builds the command line and runs it, so no caller can change the
    group after naming it. Only docstrings may differ from the source above.
    """
    imports: set[tuple[str, str | None]] = set()
    body = tree.body[ast.get_docstring(tree, clean=False) is not None :]
    if not body or not isinstance(body[-1], ast.FunctionDef):
        return False
    for stmt in body[:-1]:
        if isinstance(stmt, ast.Import):
            module = None
        elif isinstance(stmt, ast.ImportFrom) and stmt.module and not stmt.level:
            module = stmt.module
        else:
            return False
        for alias in stmt.names:
            if alias.asname is not None:
                return False
            imports.add((module, alias.name) if module else (alias.name, None))
    if imports != _CHILD_COMMAND_IMPORTS:
        return False
    # Parse again so the caller's shared tree is not modified.
    function = ast.parse(ast.unparse(body[-1])).body[0]
    assert isinstance(function, ast.FunctionDef)
    if ast.get_docstring(function, clean=False) is not None:
        del function.body[0]
    return ast.dump(function) == ast.dump(ast.parse(_CHILD_COMMAND_FUNCTION).body[0])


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
