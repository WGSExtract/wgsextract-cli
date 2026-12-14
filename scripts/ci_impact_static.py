"""Resolve static callers on both sides of the tested PR tree."""

from __future__ import annotations

import ast
import subprocess
from collections import defaultdict
from functools import cache
from pathlib import Path


def module_name(path: str) -> str:
    name = path.removeprefix("src/").removesuffix(".py")
    return name.removesuffix("/__init__").replace("/", ".")


@cache
def tracked_python(root: Path, sha: str) -> dict[str, str]:
    entries = subprocess.check_output(
        ["git", "ls-tree", "-rz", sha, "--", "src", "tests", "scripts", "conftest.py"],
        cwd=root,
    )
    result = {}
    for entry in entries.split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            path = name.decode()
            if meta.split()[1] == b"blob" and path.endswith(".py"):
                result[path] = meta.split()[2].decode()
    return result


def _reads(node: ast.AST) -> set[str]:
    return {
        child.id if isinstance(child, ast.Name) else child.attr
        for child in ast.walk(node)
        if isinstance(child, (ast.Name, ast.Attribute))
        and isinstance(child.ctx, ast.Load)
    }


def changed_import_bindings(before: bytes, after: bytes) -> set[str]:
    def bindings(source: bytes) -> dict[str, list[tuple[str, str]]]:
        result: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for node in ast.parse(source).body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                prefix = (
                    "." * node.level + (node.module or "")
                    if isinstance(node, ast.ImportFrom)
                    else ""
                )
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    result[bound].append((prefix, alias.name))
        return result

    old, new = bindings(before), bindings(after)
    return {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}


def binding_readers(source: bytes, bindings: set[str]) -> set[str]:
    return {
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _reads(node) & bindings
    }


def initialization_reads(source: bytes, bindings: set[str]) -> bool:
    pending: list[ast.AST] = [ast.parse(source)]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in bindings:
                return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(
                child for child in ast.iter_child_nodes(node) if child not in node.body
            )
        else:
            pending.extend(ast.iter_child_nodes(node))
    return False


@cache
def parse_python(root: Path, blob: str) -> ast.Module:
    return ast.parse(
        subprocess.check_output(["git", "cat-file", "blob", blob], cwd=root)
    )


class StaticUsers:
    def __init__(self, root: Path, sha: str) -> None:
        self.root = root
        self.files = tracked_python(root, sha)
        self.known_modules = {module_name(path) for path in self.files}
        self.importers: dict[str, set[str]] = defaultdict(set)
        self.reads: dict[str, set[str]] = {}
        self.calls: dict[str, dict[str, set[str]]] = {}
        self.forwarded: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        self.unparsed: set[str] = set()
        for path, blob in self.files.items():
            if not path.startswith("scripts/"):
                self._add(path, blob)

    def _resolve_import(self, imported: str) -> str:
        # pytest's pythonpath includes tests/, so `from smoke_utils import ...`
        # resolves to `tests.smoke_utils`.
        first = imported.split(".", 1)[0]
        if first not in self.known_modules and f"tests.{first}" in self.known_modules:
            return f"tests.{imported}"
        return imported

    def _add(self, path: str, blob: str) -> None:
        try:
            tree = parse_python(self.root, blob)
        except (SyntaxError, ValueError):
            self.unparsed.add(path)
            return
        name = module_name(path)
        package = name if path.endswith("/__init__.py") else name.rpartition(".")[0]
        self.reads[path] = _reads(tree)
        self.calls[path] = defaultdict(set)
        for node in ast.walk(tree):
            match node:
                case ast.Import(names=aliases):
                    imports = {self._resolve_import(alias.name) for alias in aliases}
                case ast.ImportFrom(module=stem, level=level, names=aliases):
                    prefix = stem or ""
                    if level:
                        parts = package.split(".")
                        prefix = ".".join(
                            parts[: len(parts) + 1 - level]
                            + ([prefix] if prefix else [])
                        )
                    elif prefix:
                        prefix = self._resolve_import(prefix)
                    imports = {prefix, *(f"{prefix}.{alias.name}" for alias in aliases)}
                    self.reads[path].update(alias.name for alias in aliases)
                    for alias in aliases:
                        self.forwarded[(path, prefix, alias.name)].add(
                            alias.asname or alias.name
                        )
                case ast.FunctionDef(name=fn) | ast.AsyncFunctionDef(name=fn):
                    self.calls[path][fn].update(_reads(node))
                    continue
                case _:
                    continue
            for imported in imports:
                self.importers[imported].add(path)

    def symbol_users(
        self,
        path: str,
        names: set[str],
        tests: set[str],
        observed: dict[str, dict[str, list[str]]],
    ) -> set[str]:
        selected = set()
        # Re-exports do not consume the two-hop caller budget.
        pending = [(path, name, 1) for name in names]
        visited: set[tuple[str, str, int]] = set()
        while pending:
            dependency, symbol, hops = pending.pop()
            state = (dependency, symbol, hops)
            if state in visited:
                continue
            visited.add(state)
            module = module_name(dependency)
            for importer in self.importers.get(module, set()) | {dependency}:
                if symbol not in self.reads.get(importer, ()):
                    continue
                if importer in tests:
                    selected.add(importer)
                for alias in self.forwarded.get((importer, module, symbol), ()):
                    pending.append((importer, alias, hops))
                call_names = {
                    fn for fn, reads in self.calls[importer].items() if symbol in reads
                }
                for fn, users in observed.get(importer, {}).items():
                    if fn.rsplit(".", 1)[-1] in call_names:
                        selected.update(users)
                if hops:
                    pending.extend((importer, fn, hops - 1) for fn in call_names)
        return selected

    def historical_importers(self, path: str, tests: set[str]) -> set[str]:
        result = set()
        pending = [path]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if current in tests:
                result.add(current)
                continue
            pending.extend(self.importers.get(module_name(current), ()))
        return result

    def reader_importers(self, path: str, tests: set[str]) -> set[str]:
        """Follow transitive test, helper and conftest importers of an input reader."""
        result = set()
        pending = [path]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if current in tests:
                result.add(current)
            if current in {"conftest.py", "tests/conftest.py"}:
                result.update(tests)
            elif current.startswith("tests/") and current.endswith("/conftest.py"):
                prefix = current.rpartition("/")[0] + "/"
                result.update(t for t in tests if t.startswith(prefix))
            pending.extend(self.importers.get(module_name(current), ()))
        return result
