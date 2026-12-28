"""Run the routing CLI in test checkouts and detect whole-repository scans."""

import ast
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

from scripts.ci_test_dependencies import ROOT, TestInputs

_ROOT_STR = str(ROOT)
_SCAN_CALL_RE = re.compile(r"\.\s*(?:walk|rglob|glob|iglob)\s*\(|ls-files")


def stage_router(root: Path) -> Path:
    scripts = root / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in (
        "ci_certifications",
        "ci_changes",
        "ci_moves",
        "ci_macos_routes",
        "ci_optional_tools",
        "ci_repository_paths",
        "ci_scan_cache",
        "_ci_select_ast",
        "_ci_select_cli_groups",
        "_ci_select_constants",
        "_ci_select_graph",
        "_ci_select_scan",
        "_ci_select_verifiers",
        "ci_select_tests",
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


_TOP_DIRECTORIES = frozenset(c.name for c in ROOT.iterdir() if c.is_dir())


def _scan_targets(call: ast.Call) -> list[ast.AST]:
    """Return AST expressions in ``call`` that must not resolve to ``ROOT``."""
    function = call.func
    name = function.attr if isinstance(function, ast.Attribute) else ""
    receiver = function.value if isinstance(function, ast.Attribute) else None
    targets: list[ast.AST] = []
    if name == "walk" and call.args:
        targets.append(call.args[0])
    elif name == "rglob" and receiver is not None:
        targets.append(receiver)
    elif name == "glob" and receiver is not None:
        pattern = call.args[0] if call.args else None
        recursive = not (
            isinstance(pattern, ast.Constant)
            and isinstance(pattern.value, str)
            and "**" not in pattern.value
        )
        if recursive:
            targets.append(receiver)
    if call.keywords:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        if (
            name in {"glob", "iglob"}
            and (root_dir := keywords.get("root_dir")) is not None
        ):
            targets.append(root_dir)
        if (cwd := keywords.get("cwd")) is not None and any(
            isinstance(item, ast.Constant) and item.value == "ls-files"
            for item in ast.walk(call)
        ):
            targets.append(cwd)
    return targets


def scans_repository(test: Path, source: str) -> bool:
    """os.walk, rglob, recursive glob or git ls-files over the repository root.

    Known blind spots, none used in tests/ today: argument-less ``ROOT.walk()``,
    bare ``walk(ROOT)`` after ``from os import walk``, ``os.walk(str(ROOT))``,
    scans relative to the working directory, a ``ROOT`` imported from a helper,
    scans inside ``async def``, scans delegated to helper modules or scripts and
    an ``ls-files`` literal written with escapes or split across literals.
    """
    # Each scan below calls .walk/.rglob/.glob/.iglob or names ls-files, and
    # TestInputs can only resolve ROOT via .parent/.parents or an explicit path.
    if not (
        ("parent" in source or _ROOT_STR in source) and _SCAN_CALL_RE.search(source)
    ):
        return False
    tree = ast.parse(source)
    candidate_calls: list[tuple[ast.Call, list[ast.AST]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if targets := _scan_targets(node):
                candidate_calls.append((node, targets))
    if not candidate_calls:
        return False
    resolver = TestInputs(ROOT, test, tree, _TOP_DIRECTORIES)
    name_calls: list[tuple[ast.Call, list[ast.Name]]] = []
    for call, targets in candidate_calls:
        names: list[ast.Name] = []
        for target in targets:
            if resolver.value(target) == ROOT:
                return True
            if isinstance(target, ast.Name):
                names.append(target)
        if names:
            name_calls.append((call, names))
    if not name_calls:
        return False

    nodes = list(ast.walk(tree))
    functions = {node.name: node for node in nodes if isinstance(node, ast.FunctionDef)}
    root_parameters = {
        (call.func.id, parameter.arg)
        for call in nodes
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id in functions
        for parameter, argument in zip(
            functions[call.func.id].args.args, call.args, strict=False
        )
        if resolver.value(argument) == ROOT
    }
    if not root_parameters:
        return False
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}

    def scopes(call: ast.Call) -> Iterator[str]:
        """The module and each helper (by name) whose body holds ``call``."""
        yield ""
        node = parents.get(call)
        while node is not None:
            if isinstance(node, ast.FunctionDef) and functions[node.name] is node:
                yield node.name
            node = parents.get(node)

    for call, names in name_calls:
        for scope in scopes(call):
            if any((scope, target.id) in root_parameters for target in names):
                return True
    return False
