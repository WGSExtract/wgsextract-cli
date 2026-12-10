"""Read test routing declarations as source data, without importing tests."""

from __future__ import annotations

import ast

MARKER_MAX_BYTES = 1_000_000


def _bound_names(node: ast.AST) -> set[str]:
    """Names a node binds, or mentions anywhere inside an assignment target."""
    if isinstance(node, ast.Name):
        return set() if isinstance(node.ctx, ast.Load) else {node.id}
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {node.name}
    if isinstance(node, ast.alias):
        return {(node.asname or node.name).split(".")[0]}
    if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
        return {node.name} if node.name else set()
    if isinstance(node, ast.MatchMapping):
        return {node.rest} if node.rest else set()
    if isinstance(node, ast.Global | ast.Nonlocal):
        return set(node.names)
    targets: list[ast.expr]
    if isinstance(node, ast.Assign | ast.Delete):
        targets = node.targets
    elif isinstance(
        node,
        ast.AugAssign
        | ast.AnnAssign
        | ast.For
        | ast.AsyncFor
        | ast.comprehension
        | ast.NamedExpr,
    ):
        targets = [node.target]
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        targets = [node.optional_vars]
    else:
        return set()
    return {
        name.id
        for target in targets
        for name in ast.walk(target)
        if isinstance(name, ast.Name)
    }


def has_test_marker(source: bytes, marker: str) -> bool:
    """Recognize one literal top-level assignment without executing test code."""
    if len(source) > MARKER_MAX_BYTES or marker.encode() not in source:
        return False
    try:
        module = ast.parse(source.decode("utf-8"))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    for statement in module.body:
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(target := statement.targets[0], ast.Name)
            and target.id == marker
            and isinstance(statement.value, ast.Constant)
            and statement.value.value is True
        ):
            return not any(
                marker in _bound_names(node)
                for node in ast.walk(module)
                if node is not statement and node is not target
            )
    return False
