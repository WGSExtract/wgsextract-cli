"""Conservative argv facts for the static CI test selector."""

from __future__ import annotations

import ast


def first_token(argv: ast.AST | None, start: int = 0) -> str:
    """Only a literal first command can constrain lazy registration."""
    if isinstance(argv, (ast.List, ast.Tuple)) and len(argv.elts) > start:
        token = argv.elts[start]
        if isinstance(token, ast.Constant) and isinstance(token.value, str):
            return token.value
    return ""


def _argv(call: ast.Call, keyword: str) -> ast.AST | None:
    if call.args:
        return call.args[0]
    return next((arg.value for arg in call.keywords if arg.arg == keyword), None)


def _direct_call(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.Call | None:
    call = parents.get(node)
    return call if isinstance(call, ast.Call) and call.func is node else None


def _forwarded_tokens(
    argv: ast.AST | None,
    call: ast.Call,
    nodes: list[ast.AST],
    parents: dict[ast.AST, ast.AST],
) -> set[str]:
    # A nested, single-call wrapper cannot export its argv contract to another
    # module. Expand it only if every use is a direct call in the same scope.
    if not isinstance(argv, ast.Name):
        return {first_token(argv)}
    statement = parents.get(call)
    wrapper = (
        parents.get(statement)
        if isinstance(statement, (ast.Return, ast.Expr))
        else None
    )
    if not (
        isinstance(wrapper, ast.FunctionDef)
        and isinstance(scope := parents.get(wrapper), ast.FunctionDef)
        and wrapper in scope.body
        and wrapper.body == [statement]
        and not wrapper.decorator_list
        and len(wrapper.args.args) == 1
        and wrapper.args.args[0].arg == argv.id
        and not wrapper.args.posonlyargs
    ):
        return {""}
    uses = [
        node for node in nodes if isinstance(node, ast.Name) and node.id == wrapper.name
    ]
    commands = set()
    for use in uses:
        caller = _direct_call(use, parents)
        enclosing: ast.AST = use
        while enclosing in parents and not isinstance(enclosing, ast.FunctionDef):
            enclosing = parents[enclosing]
        if caller is None or enclosing is not scope:
            return {""}
        commands.add(first_token(_argv(caller, argv.id)))
    return commands or {""}


def main_commands(
    binding: str,
    suffix: tuple[str, ...],
    nodes: list[ast.AST],
    parents: dict[ast.AST, ast.AST],
) -> set[str]:
    """Resolve direct main calls (including import aliases); escapes stay broad."""
    commands = set()
    saw_call = False
    for node in nodes:
        if not (
            isinstance(node, ast.Name)
            and node.id == binding
            and isinstance(node.ctx, ast.Load)
        ):
            continue
        use: ast.AST = node
        for attribute in suffix:
            parent = parents.get(use)
            if not isinstance(parent, ast.Attribute):
                return {""}
            if parent.attr != attribute:
                if parent.attr.startswith("__") or len(suffix) == 1:
                    return {""}
                break
            use = parent
        else:
            call = _direct_call(use, parents)
            if call is None:
                return {""}
            saw_call = True
            commands.update(
                _forwarded_tokens(_argv(call, "argv"), call, nodes, parents)
            )
    return commands if saw_call else {""}
