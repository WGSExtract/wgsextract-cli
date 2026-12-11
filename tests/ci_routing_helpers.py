"""Run the routing CLI in test checkouts and detect whole-repository scans."""

import ast
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

from scripts.ci_test_dependencies import ROOT, TestInputs


def stage_router(root: Path) -> Path:
    scripts = root / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in (
        "ci_certifications",
        "ci_changes",
        "ci_moves",
        "ci_optional_tools",
        "ci_repository_paths",
        "ci_scan_cache",
        "ci_select_tests",
        "ci_selector_argv",
        "ci_test_dependencies",
        "ci_test_markers",
        "ci_test_tiers",
        "maintainer_git",
    ):
        path = f"{name}.py"
        shutil.copyfile(ROOT / "scripts" / path, scripts / path)
    return scripts / "ci_changes.py"


def run_router(root: Path, base: str, *args: str) -> str:
    script = stage_router(root)
    return subprocess.check_output(
        [
            sys.executable,
            str(script),
            "--base",
            base,
            "--head",
            "HEAD",
            *args,
        ],
        cwd=root,
        text=True,
        encoding="utf-8",
    )


def scans_repository(test: Path, source: str) -> bool:
    """os.walk, rglob, recursive glob or git ls-files over the repository root.

    Known blind spots, none used in tests/ today: argument-less ``ROOT.walk()``,
    bare ``walk(ROOT)`` after ``from os import walk``, ``os.walk(str(ROOT))``,
    scans relative to the working directory, a ``ROOT`` imported from a helper,
    scans inside ``async def``, scans delegated to helper modules or scripts and
    an ``ls-files`` literal written with escapes or split across literals.
    """
    # Each scan below names walk/glob or the ls-files literal: skip the parse.
    if not any(token in source for token in ("walk", "glob", "ls-files")):
        return False
    tree = ast.parse(source)
    top_directories = frozenset(c.name for c in ROOT.iterdir() if c.is_dir())
    resolver = TestInputs(ROOT, test, tree, top_directories)
    nodes = list(ast.walk(tree))
    functions = {node.name: node for node in nodes if isinstance(node, ast.FunctionDef)}
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    # Helper parameters that some call in the module binds to the repository root.
    root_parameters = {
        (call.func.id, parameter.arg)
        for call in calls
        if isinstance(call.func, ast.Name) and call.func.id in functions
        for parameter, argument in zip(
            functions[call.func.id].args.args, call.args, strict=False
        )
        if resolver.value(argument) == ROOT
    }
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}

    def scopes(call: ast.Call) -> Iterator[str]:
        """The module and each helper (by name) whose body holds ``call``."""
        yield ""
        node = parents.get(call)
        while node is not None:
            if isinstance(node, ast.FunctionDef) and functions[node.name] is node:
                yield node.name
            node = parents.get(node)

    for call in calls:
        function = call.func
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        name = function.attr if isinstance(function, ast.Attribute) else ""
        receiver = function.value if isinstance(function, ast.Attribute) else None
        pattern = call.args[0] if call.args else None
        recursive = not (
            isinstance(pattern, ast.Constant)
            and isinstance(pattern.value, str)
            and "**" not in pattern.value
        )
        for scope in scopes(call):

            def is_root(value: ast.AST | None, scope: str = scope) -> bool:
                if isinstance(value, ast.Name) and (scope, value.id) in root_parameters:
                    return True
                return value is not None and resolver.value(value) == ROOT

            if (
                (name == "walk" and is_root(pattern))
                or (name == "rglob" and is_root(receiver))
                or (name == "glob" and recursive and is_root(receiver))
                or (name in {"glob", "iglob"} and is_root(keywords.get("root_dir")))
                or (
                    is_root(keywords.get("cwd"))
                    and any(
                        isinstance(item, ast.Constant) and item.value == "ls-files"
                        for item in ast.walk(call)
                    )
                )
            ):
                return True
    return False
