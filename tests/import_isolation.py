"""Keep one test file's fakes out of the product modules it imported (#2825).

A product module that is first imported while a test has replaced a name binds
the fake with its ``from x import name``. ``monkeypatch`` restores only ``x``, so
the module would keep the fake for every later file on the same worker.
"""

from __future__ import annotations

import ast
import sys
from collections import Counter
from collections.abc import Collection, Iterator
from pathlib import Path
from types import ModuleType

_PRODUCT = "wgsextract_cli"


def _top_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    for node in body:
        yield node
        for block in ("body", "orelse", "handlers", "finalbody"):
            if isinstance(node, (ast.If, ast.Try, ast.With)):
                for child in getattr(node, block, []):
                    if isinstance(child, ast.ExceptHandler):
                        yield from _top_level(child.body)
                    else:
                        yield from _top_level([child])


def _from_imports(module: ModuleType) -> Iterator[tuple[str, str, str]]:
    """(source module, name, local name) of the product names ``module`` takes
    with a top-level from-import and binds nowhere else."""
    if not module.__file__ or not module.__file__.endswith(".py"):
        return
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    found: list[tuple[str, str, str]] = []
    bound: Counter[str] = Counter()
    for node in _top_level(tree.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                local = alias.asname or alias.name
                bound[local] += 1
                if isinstance(node, ast.ImportFrom):
                    # Not importlib.util.resolve_name: conftest uses this file, and
                    # the CI test selector takes importlib to mean "needs everything".
                    source = node.module or ""
                    if node.level:
                        parents = (module.__package__ or "").split(".")
                        parents = parents[: len(parents) - node.level + 1]
                        source = ".".join([*parents, source]).rstrip(".")
                    found.append((source, alias.name, local))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound[node.name] += 1
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            bound.update(
                child.id
                for child in ast.walk(node)
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
            )
    for source, name, local in found:
        if source.split(".")[0] == _PRODUCT and bound[local] == 1:
            yield source, name, local


def rebind_captured_imports(already_imported: Collection[str]) -> list[str]:
    """Point the from-imports of product modules imported since
    ``already_imported`` at what their source modules hold now, and name those
    that had something else. Call it once the fakes are undone."""
    imports = [
        (module, *names)
        for key, module in list(sys.modules.items())
        if key.split(".")[0] == _PRODUCT and key not in already_imported
        for names in _from_imports(module)
    ]
    rebound: list[str] = []
    changed = True
    while changed:  # a module can re-export a name to another new module
        changed = False
        for module, source, name, local in imports:
            held = vars(module)
            origin = sys.modules.get(source)
            if origin is None or local not in held or name not in vars(origin):
                continue
            if held[local] is not vars(origin)[name]:
                setattr(module, local, vars(origin)[name])
                rebound.append(f"{module.__name__}.{local}")
                changed = True
    return rebound
