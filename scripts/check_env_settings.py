"""Ratchet Python process-environment access sites in the CLI's src/ tree."""

from __future__ import annotations

import ast
import json
import tokenize
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = Path("scripts/check_env_settings_allowlist.json")
_ENV_APIS = {"environ", "environb", "getenv", "getenvb", "putenv", "unsetenv"}
_KEY_METHODS = {"get", "pop", "setdefault", "__getitem__", "__setitem__", "__delitem__"}


def environment_sites(tree: ast.Module) -> Iterator[tuple[int, str]]:
    """Yield (line, API/operation/key) independent of formatting and line shifts."""
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    os_names: set[str] = set()
    aliases: dict[str, str] = {}
    constants: dict[str, ast.Constant] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            os_names.update(a.asname or a.name for a in node.names if a.name == "os")
        elif (
            isinstance(node, ast.ImportFrom) and node.module == "os" and not node.level
        ):
            aliases.update(
                (a.asname or a.name, a.name) for a in node.names if a.name in _ENV_APIS
            )
        elif (
            isinstance(node, ast.Assign)
            and parents[node] is tree
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, (str, bytes))
        ):
            constants.update(
                (t.id, node.value) for t in node.targets if isinstance(t, ast.Name)
            )

    def key(expr: ast.expr) -> str:
        return ast.unparse(
            constants.get(expr.id, expr) if isinstance(expr, ast.Name) else expr
        )

    for node in nodes:
        if not isinstance(node, (ast.Attribute, ast.Name)):
            continue
        api = None
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _ENV_APIS
            and isinstance(node.value, ast.Name)
            and node.value.id in os_names
        ):
            api = node.attr
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            api = aliases.get(node.id)
        if api is None:
            continue
        parent = parents[node]
        signature = api
        target = node
        if isinstance(parent, ast.Subscript) and parent.value is node:
            signature += f" {type(parent.ctx).__name__}[{key(parent.slice)}]"
        elif isinstance(parent, ast.Compare) and node in parent.comparators:
            index = parent.comparators.index(node)
            if isinstance(parent.ops[index], (ast.In, ast.NotIn)):
                left = parent.comparators[index - 1] if index else parent.left
                signature += f" contains {key(left)}"
        else:
            if isinstance(parent, ast.Attribute) and parent.value is node:
                signature += f".{parent.attr}"
                target, parent = parent, parents[parent]
            if isinstance(parent, ast.Call) and parent.func is target:
                signature += "()"
                if target is node or (
                    isinstance(target, ast.Attribute) and target.attr in _KEY_METHODS
                ):
                    argument = (
                        parent.args[0]
                        if parent.args
                        else next(
                            (kw.value for kw in parent.keywords if kw.arg == "key"),
                            None,
                        )
                    )
                    if argument is not None:
                        signature += f" {key(argument)}"
        yield node.lineno, signature


def source_sites(root: Path) -> Iterator[tuple[str, int, str]]:
    for path in sorted((root / "src").rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        with tokenize.open(path) as stream:
            tree = ast.parse(stream.read(), filename=relative)
        for line, site in sorted(environment_sites(tree)):
            yield relative, line, site


def find_new_environment_sites(
    root: Path, allowlist: Mapping[str, Mapping[str, int]]
) -> list[str]:
    counts: Counter[tuple[str, str]] = Counter()
    findings = []
    for path, line, site in source_sites(root):
        counts[path, site] += 1
        if counts[path, site] > allowlist.get(path, {}).get(site, 0):
            findings.append(f"{path}:{line}: new environment access: {site}")
    return findings


def main() -> int:
    allowlist = cast(
        dict[str, dict[str, int]],
        json.loads((ROOT / ALLOWLIST).read_text(encoding="utf-8")),
    )
    findings = find_new_environment_sites(ROOT, allowlist)
    if findings:
        print(
            "Use config.toml for persistent settings and flags for per-run overrides:"
        )
        print(*findings, sep="\n")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
