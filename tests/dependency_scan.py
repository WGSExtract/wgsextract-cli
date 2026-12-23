"""Find which external tools a command handler checks for, by reading its code.

Starting from a command's handler, follow the calls it makes (functions it
names, closures the typed-API wrapper holds, functions passed as callbacks)
through the wgsextract_cli package, and collect the string arguments of the
dependency checks. Used by tests/test_command_needs.py so the published
per-command tool lists can't drift from what the commands actually check.
"""

import ast
import functools
import inspect
import json
import sys
import textwrap
import types
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wgsextract_cli.core import tool_catalog

CHECKS = {"verify_dependencies", "env_tool", "pixi_env_tool", "require_native_tool"}
PROBES = {"get_tool_path", "which"}
# Calls that start a program: a tool named in their argv is one the command runs.
RUNNERS = {"run_command", "run_pipeline", "popen", "Popen", "run", "check_output"}
# Tools the code looks up itself rather than through the tool catalog.
EXTRA_TOOLS = ("docker", "ssh-keygen")


def tool_vocabulary() -> dict[str, str]:
    """Tool names a check can mention, mapped to the name users see.

    Pixi environment launchers such as ``pharmcat_python`` map to their
    environment (``pharmcat``), which is what ``tools check`` reports.
    """
    names = [
        *tool_catalog.MANDATORY_TOOLS,
        *tool_catalog.OPTIONAL_TOOLS,
        *tool_catalog.PIXI_TOOL_ENVS,
        *EXTRA_TOOLS,
    ]
    vocab = {name: name for name in names}
    for name, env in tool_catalog.PIXI_TOOL_ENVS.items():
        if name.endswith("_python"):
            vocab[name] = env
    return vocab


@dataclass
class Scan:
    """Tools a handler can reach, by how it reaches them.

    ``checked``: required by a dependency check on every run. ``optional``:
    checked only as an option's default (``args.aligner or "bwa"``), probed
    for, or run without a check. ``mentioned``: any tool name in the reachable
    code, such as the alternatives an option compares against.
    """

    checked: set[str] = field(default_factory=set)
    optional: set[str] = field(default_factory=set)
    mentioned: set[str] = field(default_factory=set)
    warning_keys: set[str] = field(default_factory=set)


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _resolve(node: ast.expr, scope: dict[str, Any]) -> Any:
    if isinstance(node, ast.Name):
        return scope.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _resolve(node.value, scope)
        return getattr(base, node.attr, None) if base is not None else None
    return None


@functools.cache
def _file_tree(filename: str) -> ast.Module | None:
    try:
        return ast.parse(Path(filename).read_bytes(), filename=filename)
    except (OSError, SyntaxError, ValueError):
        return None


@functools.cache
def _file_top_defs(filename: str) -> dict[tuple[int, str], ast.AST] | None:
    tree = _file_tree(filename)
    if tree is None:
        return None
    defs: dict[tuple[int, str], ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs[(node.lineno, node.name)] = node
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    defs[(member.lineno, member.name)] = member
    return defs


@functools.cache
def _file_nested_defs(filename: str) -> dict[tuple[int, str], list[ast.AST]] | None:
    tree = _file_tree(filename)
    if tree is None:
        return None
    defs: dict[tuple[int, str], list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.setdefault((node.lineno, node.name), []).append(node)
        elif isinstance(node, ast.Lambda):
            defs.setdefault((node.lineno, "<lambda>"), []).append(node)
    return defs


@functools.cache
def _definition(func: Callable[..., Any]) -> ast.AST | None:
    code = getattr(func, "__code__", None)
    if code is not None:
        key = (code.co_firstlineno, code.co_name)
        top = _file_top_defs(code.co_filename)
        if top is not None:
            if (match := top.get(key)) is not None:
                return match
            nested = _file_nested_defs(code.co_filename)
            if nested is not None:
                matches = nested.get(key)
                if matches is not None and len(matches) == 1:
                    return matches[0]
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, SyntaxError, TypeError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return node
    return None


def _defaults(expr: ast.AST) -> set[str]:
    """Literals that are only a fallback: the ``"bwa"`` of ``args.aligner or "bwa"``."""
    return {
        value.value
        for node in ast.walk(expr)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)
        for value in node.values[1:]
        if isinstance(value, ast.Constant) and isinstance(value.value, str)
        and not isinstance(node.values[0], ast.Constant)
    }  # fmt: skip


def _strings(
    expr: ast.AST,
    func: types.FunctionType,
    assignments: Mapping[str, list[ast.expr]],
    depth: int = 0,
    defaults: set[str] | None = None,
) -> set[str]:
    """String values an expression can take: literals, globals, local assignments.

    Fallback literals (see ``_defaults``) are added to ``defaults`` too.
    """
    found: set[str] = set()
    scope = func.__globals__
    if defaults is not None:
        defaults |= _defaults(expr)
    for node in ast.walk(expr):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
        elif isinstance(node, ast.Name):
            value = scope.get(node.id)
            if isinstance(value, str):
                found.add(value)
            elif isinstance(value, (list, tuple)):
                found.update(v for v in value if isinstance(v, str))
            elif depth < 2:
                for assigned in assignments.get(node.id) or ():
                    found |= _strings(assigned, func, assignments, depth + 1, defaults)
    return found


def _params(definition: ast.AST) -> list[str]:
    if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return [a.arg for a in definition.args.args]
    return []


def _code_has_name(code: types.CodeType, name: str) -> bool:
    if name in code.co_names:
        return True
    return any(
        _code_has_name(const, name)
        for const in code.co_consts
        if isinstance(const, types.CodeType)
    )


@functools.cache
def _forwarded_param(func: types.FunctionType) -> int | None:
    """Index of the parameter ``func`` hands to verify_dependencies, if any."""
    if not func.__module__.startswith("wgsextract_cli"):
        return None
    if not _code_has_name(func.__code__, "verify_dependencies"):
        return None
    definition = _definition(func)
    if definition is None:
        return None
    params = _params(definition)
    for node in ast.walk(definition):
        if not (
            isinstance(node, ast.Call)
            and _call_name(node) == "verify_dependencies"
            and node.args
        ):
            continue
        # verify_dependencies(tools) or verify_dependencies([tool])
        arg = node.args[0]
        names = arg.elts if isinstance(arg, (ast.List, ast.Tuple)) else [arg]
        for name in names:
            if isinstance(name, ast.Name) and name.id in params:
                return params.index(name.id)
    return None


def _argument(
    node: ast.Call, target: types.FunctionType, index: int
) -> ast.expr | None:
    if index < len(node.args):
        return node.args[index]
    definition = _definition(target)
    name = _params(definition)[index] if definition is not None else None
    return next((k.value for k in node.keywords if k.arg == name), None)


def _function_scan(func: types.FunctionType) -> tuple[Scan, list[types.FunctionType]]:
    """Direct observations and the functions this definition may invoke."""
    raw = Scan()
    targets = [
        cell.cell_contents
        for cell in func.__closure__ or ()
        if isinstance(cell.cell_contents, types.FunctionType)
    ]
    body = _definition(func)
    if body is None:
        return raw, targets
    nodes = list(ast.walk(body))
    assignments: dict[str, list[ast.expr]] = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            for name in {t.id for t in node.targets if isinstance(t, ast.Name)}:
                assignments.setdefault(name, []).append(node.value)

    def check(expr: ast.AST) -> None:
        defaults: set[str] = set()
        found = _strings(expr, func, assignments, 0, defaults)
        raw.checked |= found - defaults
        raw.optional |= defaults

    scope = func.__globals__
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            raw.mentioned.add(node.value)
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if node.args:
            if name in CHECKS:
                check(node.args[0])
            elif name in PROBES | RUNNERS:
                raw.optional |= _strings(node.args[0], func, assignments)
            elif name == "print_warning":
                raw.warning_keys |= _strings(node.args[0], func, assignments)
        target = _resolve(node.func, scope)
        if isinstance(target, types.FunctionType) and target.__module__.startswith(
            "wgsextract_cli"
        ):
            targets.append(target)
            index = _forwarded_param(target)
            if index is not None:
                expr = _argument(node, target, index)
                if expr is not None:
                    check(expr)
        for arg in node.args:
            callback = _resolve(arg, scope)
            if isinstance(
                callback, types.FunctionType
            ) and callback.__module__.startswith("wgsextract_cli"):
                targets.append(callback)
    return raw, targets


def _scan(
    handler: Callable[..., Any],
    lookup: Callable[[types.FunctionType], tuple[Scan, list[types.FunctionType]]],
    vocab: Mapping[str, str],
) -> Scan:
    raw = Scan()
    seen: set[Any] = set()
    queue: list[Any] = [handler]
    while queue:
        item = queue.pop()
        if item in seen:
            continue
        seen.add(item)
        func = inspect.unwrap(item)
        if isinstance(func, functools.partial):
            func = func.func
        if not isinstance(func, types.FunctionType) or not func.__module__.startswith(
            "wgsextract_cli"
        ):
            continue
        if func is not item:
            if func in seen:
                continue
            seen.add(func)
        direct, targets = lookup(func)
        raw.checked.update(direct.checked)
        raw.optional.update(direct.optional)
        raw.mentioned.update(direct.mentioned)
        raw.warning_keys.update(direct.warning_keys)
        for target in targets:
            if target not in seen:
                queue.append(target)

    def names(raw_names: set[str]) -> set[str]:
        return {vocab[t] for t in raw_names if t in vocab}

    checked = names(raw.checked)
    return Scan(
        checked, names(raw.optional) - checked, names(raw.mentioned), raw.warning_keys
    )


def scan_handlers(handlers: Mapping[str, Callable[..., Any]]) -> dict[str, Scan]:
    """Reuse direct observations, but walk each handler's dependencies independently."""
    lookup = functools.cache(_function_scan)
    vocab = tool_vocabulary()
    return {path: _scan(handler, lookup, vocab) for path, handler in handlers.items()}


def write_command_scans(output: Path) -> None:
    """Scan every runnable command's handler into ``output`` as JSON."""
    from wgsextract_cli.cli import help as cli_help
    from wgsextract_cli.cli import parser

    entries = cli_help.command_index(parser.build_parser()[0])
    scans = scan_handlers(
        {entry.path: entry.parser._defaults["func"] for entry in entries}
    )
    output.write_text(
        json.dumps(
            {
                path: {name: sorted(values) for name, values in vars(scan).items()}
                for path, scan in scans.items()
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    write_command_scans(Path(sys.argv[1]))
