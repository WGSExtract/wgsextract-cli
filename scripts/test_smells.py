#!/usr/bin/env python3
"""Flag change-detector patterns in test lines added since a base revision.

Untracked test files count as wholly added.

Advisory by default; --check fails on findings. See "Write tests" in
docs/developer_setup.md.

  TS001  monkeypatching a private project internal (a ``_name``)
  TS002  asserting a whole tool argv list
  TS003  asserting wall-clock elapsed time against a fixed threshold

Mark an argv or timing assert whose contract requires it with a
``# contract: <why>`` comment to silence TS002/TS003.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts.maintainer_git import git_text
else:
    from maintainer_git import git_text

ROOT = Path(__file__).resolve().parents[1]
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
TEST_PYTHON = ":(glob)tests/**/*.py"
TOOLS = {
    "bcftools",
    "bgzip",
    "bwa",
    "bwa-mem2",
    "bwa-mem3",
    "clair3",
    "docker",
    "fastvep",
    "gatk",
    "glimpse2",
    "java",
    "minimap2",
    "pbrun",
    "pharmcat",
    "pixi",
    "plink2",
    "podman",
    "run_clair3.sh",
    "run_deepvariant",
    "sambamba",
    "samblaster",
    "samtools",
    "tabix",
    "vep-rs",
}
ARGV_ASSERTS = {
    "assertEqual",
    "assertListEqual",
    "assert_any_call",
    "assert_called_once_with",
    "assert_called_with",
}
WALL_CLOCK_FUNCS = {
    "perf_counter",
    "perf_counter_ns",
    "monotonic",
    "monotonic_ns",
    "time",
    "time_ns",
}


def _git(*args: str, cwd: Path) -> str:
    # quotePath=false keeps non-ASCII paths unquoted in diff headers and ls-files;
    # surrogateescape round-trips POSIX names that are not valid UTF-8.
    return git_text(
        "-c",
        "core.quotePath=false",
        *args,
        cwd=cwd,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="surrogateescape",
    )


@dataclass
class ChangedLines:
    added: set[int] = field(default_factory=set)
    after_removed_contract: set[int] = field(default_factory=set)


def changed_lines(base: str, root: Path) -> dict[Path, ChangedLines | None]:
    """Map changed test files to affected lines; ``None`` means every line."""
    merge_base = _git("merge-base", base, "HEAD", cwd=root).strip()
    diff = _git(
        *("diff", "--no-color", "--no-ext-diff"),
        *("--src-prefix=a/", "--dst-prefix=b/", "-U0", "--diff-filter=AMR"),
        *(merge_base, "--", TEST_PYTHON),
        cwd=root,
    )
    changed: dict[Path, ChangedLines | None] = {}
    current = ChangedLines()
    after_hunk = 0
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = ChangedLines()
            changed[root / line[6:]] = current
        elif match := HUNK_RE.match(line):
            start, count = int(match[1]), int(match[2] or 1)
            current.added.update(range(start, start + count))
            after_hunk = start + max(count, 1)
        elif line.startswith("-") and not line.startswith("--- "):
            # Only a final removed comment can have exempted the next old line.
            if line[1:].lstrip().startswith("# contract:"):
                current.after_removed_contract.add(after_hunk)
            else:
                current.after_removed_contract.discard(after_hunk)
    untracked = _git(
        "ls-files", "--others", "--exclude-standard", "--", TEST_PYTHON, cwd=root
    )
    changed.update((root / name, None) for name in untracked.splitlines())
    return changed


def _project_aliases(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "wgsextract_cli"
        ):
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            names.update(
                alias.asname or alias.name.split(".")[0]
                for alias in node.names
                if alias.name.startswith("wgsextract_cli")
            )
    return names


def _string(node: ast.AST) -> str | None:
    return (
        node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        else None
    )


def _patched_private(call: ast.Call, project: set[str]) -> str | None:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if not call.args:
        return None
    if name == "setattr" or (name == "object" and len(call.args) > 1):
        target = _string(call.args[0])
        if target is not None:
            owner, _, attr = target.rpartition(".")
        elif len(call.args) > 1:
            owner, attr = ast.unparse(call.args[0]), _string(call.args[1]) or ""
        else:
            return None
    elif name == "patch":
        owner, _, attr = (_string(call.args[0]) or "").rpartition(".")
    else:
        return None
    is_project = owner.startswith("wgsextract_cli") or owner.split(".")[0] in project
    private = attr.startswith("_") and not attr.startswith("__")
    return f"{owner}.{attr}" if is_project and private else None


def _is_argv(node: ast.AST) -> bool:
    if not isinstance(node, ast.List) or len(node.elts) < 2:
        return False
    first = _string(node.elts[0]) or ""
    return first.rsplit("/", 1)[-1] in TOOLS


def _asserts_argv(stmt: ast.stmt) -> bool:
    """True when an assert compares, or a mock/unittest assert checks, an argv."""
    if isinstance(stmt, ast.Assert):
        return any(
            isinstance(node, ast.Compare)
            and any(
                isinstance(op, (ast.Eq, ast.NotEq))
                and (_is_argv(left) or _is_argv(right))
                for left, op, right in zip(
                    (node.left, *node.comparators[:-1]),
                    node.ops,
                    node.comparators,
                    strict=True,
                )
            )
            for node in ast.walk(stmt.test)
        )
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        return (
            isinstance(func, ast.Attribute)
            and func.attr in ARGV_ASSERTS
            and any(_is_argv(arg) for arg in stmt.value.args)
        )
    return False


def _is_wall_clock_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name in WALL_CLOCK_FUNCS


def _wall_clock_vars(tree: ast.Module) -> set[str]:
    """Collect variable names derived from wall-clock timers (t0, elapsed, etc.)."""
    tainted: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = node.value
            if value is None:
                continue
            is_timer = any(
                _is_wall_clock_call(sub)
                or (isinstance(sub, ast.Name) and sub.id in tainted)
                for sub in ast.walk(value)
            )
            if not is_timer:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in tainted:
                    tainted.add(target.id)
                    changed = True
    return tainted


def _is_numeric_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return not isinstance(node.value, bool)
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.UAdd, ast.USub))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    )


def _uses_wall_clock(node: ast.AST, timer_vars: set[str]) -> bool:
    return any(
        _is_wall_clock_call(sub) or (isinstance(sub, ast.Name) and sub.id in timer_vars)
        for sub in ast.walk(node)
    )


def _asserts_wall_clock_threshold(stmt: ast.stmt, timer_vars: set[str]) -> bool:
    """True when an assert compares a wall-clock measurement against a fixed number."""
    if not isinstance(stmt, ast.Assert):
        return False
    for node in ast.walk(stmt.test):
        if not isinstance(node, ast.Compare):
            continue
        for left, op, right in zip(
            (node.left, *node.comparators[:-1]),
            node.ops,
            node.comparators,
            strict=True,
        ):
            if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                continue
            if (_uses_wall_clock(left, timer_vars) and _is_numeric_constant(right)) or (
                _uses_wall_clock(right, timer_vars) and _is_numeric_constant(left)
            ):
                return True
    return False


def _span(node: ast.stmt | ast.expr) -> range:
    return range(node.lineno, (node.end_lineno or node.lineno) + 1)


def smells(path: Path, lines: ChangedLines | None) -> list[tuple[int, str, str]]:
    source = path.read_text(encoding="utf-8")
    text = source.splitlines()
    tree = ast.parse(source)
    project = _project_aliases(tree)
    timer_vars = _wall_clock_vars(tree)

    def is_added(node: ast.stmt | ast.expr) -> bool:
        return lines is None or any(n in lines.added for n in _span(node))

    def has_contract(stmt: ast.stmt) -> bool:
        own = text[stmt.lineno - 1 : stmt.end_lineno]
        above = text[stmt.lineno - 2].strip() if stmt.lineno > 1 else ""
        return above.startswith("# contract:") or any("# contract:" in s for s in own)

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and is_added(node):
            if target := _patched_private(node, project):
                found.append(
                    (node.lineno, "TS001", f"patches private internal {target}")
                )
        elif isinstance(node, ast.stmt) and (
            is_added(node)
            or (
                lines is not None
                and any(n in lines.after_removed_contract for n in _span(node))
            )
        ):
            if _asserts_argv(node) and not has_contract(node):
                found.append((node.lineno, "TS002", "asserts a whole tool argv"))
            if _asserts_wall_clock_threshold(node, timer_vars) and not has_contract(
                node
            ):
                found.append(
                    (
                        node.lineno,
                        "TS003",
                        "asserts wall-clock elapsed time against a fixed threshold",
                    )
                )
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="compare against")
    parser.add_argument(
        "--github", action="store_true", help="print GitHub Actions annotations"
    )
    parser.add_argument("--check", action="store_true", help="fail on findings")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    # A path the console can't encode must not crash the check.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        changed = changed_lines(args.base, args.root)
    except subprocess.CalledProcessError as exc:
        print(
            f"test-smells: could not determine changed test lines: {exc.stderr.strip()}"
        )
        return int(args.check)
    total = 0
    annotation = "error" if args.check else "warning"
    for path, lines in sorted(changed.items()):
        rel = path.relative_to(args.root).as_posix()
        try:
            found = smells(path, lines)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            print(f"test-smells: skipped {rel}: {exc}")
            continue
        for line, code, message in found:
            total += 1
            if args.github:
                print(f"::{annotation} file={rel},line={line},title={code}::{message}")
            else:
                print(f"{rel}:{line}: {code} {message}")
    if total:
        print(
            f"test-smells: {total} finding(s); "
            "see 'Write tests' in docs/developer_setup.md"
        )
    return int(args.check and total > 0)


if __name__ == "__main__":
    sys.exit(main())
