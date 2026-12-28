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
import tokenize
from collections.abc import Callable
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


def changed_lines(
    base: str, root: Path, paths: set[Path] | None = None
) -> dict[Path, ChangedLines | None]:
    """Map changed test files to affected lines; ``None`` means every line."""
    merge_base = _git("merge-base", base, "HEAD", cwd=root).strip()
    # Keep both sides of renames visible to Git, even when the hook passes
    # only the new path. Otherwise an unchanged test can look wholly added.
    diff = _git(
        *("diff", "--no-color", "--no-ext-diff"),
        *("--src-prefix=a/", "--dst-prefix=b/", "-U0", "--diff-filter=AMR"),
        *(merge_base, "--", TEST_PYTHON),
        cwd=root,
    )
    changed: dict[Path, ChangedLines | None] = {}
    current = None
    after_hunk = 0
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            path = root / line[6:]
            current = None
            if paths is None or path in paths:
                current = changed[path] = ChangedLines()
        elif current is None:
            continue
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
    for name in untracked.splitlines():
        path = root / name
        if paths is None or path in paths:
            changed[path] = None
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


def _bound_names(target: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_bound_names(elt))
    elif isinstance(target, ast.Starred):
        names.update(_bound_names(target.value))
    return names


def _param_names(args: ast.arguments) -> set[str]:
    names = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _pattern_bound_names(pattern: ast.pattern) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _is_irrefutable(pattern: ast.pattern) -> bool:
    if isinstance(pattern, ast.MatchAs):
        return pattern.pattern is None or _is_irrefutable(pattern.pattern)
    if isinstance(pattern, ast.MatchOr):
        return any(_is_irrefutable(part) for part in pattern.patterns)
    return False


def _update_walrus_taint(expr: ast.AST | None, tainted: set[str]) -> None:
    if expr is None:
        return
    for node in ast.walk(expr):
        if isinstance(node, ast.NamedExpr):
            if _uses_wall_clock(node.value, tainted):
                tainted.add(node.target.id)
            else:
                tainted.discard(node.target.id)


def _apply_assignment(target: ast.AST, value: ast.AST, tainted: set[str]) -> None:
    _update_walrus_taint(value, tainted)
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(target.elts) == len(value.elts)
        and not any(isinstance(elt, ast.Starred) for elt in target.elts)
    ):
        snapshot = set(tainted)
        pairs = [
            (_bound_names(sub_target), _uses_wall_clock(sub_value, snapshot))
            for sub_target, sub_value in zip(target.elts, value.elts, strict=True)
        ]
        for names, is_timer in pairs:
            if is_timer:
                tainted.update(names)
            else:
                tainted.difference_update(names)
        return
    names = _bound_names(target)
    if _uses_wall_clock(value, tainted):
        tainted.update(names)
    else:
        tainted.difference_update(names)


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


def _ts003_in_body(
    body: list[ast.stmt],
    tainted: set[str],
    method_base: set[str] | None,
    should_check: Callable[[ast.stmt], bool],
    found: list[tuple[int, str, str]],
) -> None:
    """Track wall-clock timer taint per lexical function/method scope and
    clear taint when a variable is reassigned to a non-timer expression."""
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            base = method_base if method_base is not None else tainted
            _ts003_in_body(
                stmt.body,
                base - _param_names(stmt.args),
                None,
                should_check,
                found,
            )
        elif isinstance(stmt, ast.ClassDef):
            _ts003_in_body(
                stmt.body,
                set(tainted),
                set(tainted),
                should_check,
                found,
            )
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                _apply_assignment(target, stmt.value, tainted)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                _apply_assignment(stmt.target, stmt.value, tainted)
        elif isinstance(stmt, ast.AugAssign):
            _update_walrus_taint(stmt.value, tainted)
            if _uses_wall_clock(stmt.value, tainted):
                tainted.update(_bound_names(stmt.target))
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                tainted.difference_update(_bound_names(target))
        elif isinstance(stmt, ast.Assert):
            _update_walrus_taint(stmt.test, tainted)
            if should_check(stmt) and _asserts_wall_clock_threshold(stmt, tainted):
                found.append(
                    (
                        stmt.lineno,
                        "TS003",
                        "asserts wall-clock elapsed time against a fixed threshold",
                    )
                )
        elif isinstance(stmt, ast.If):
            _update_walrus_taint(stmt.test, tainted)
            body_tainted = set(tainted)
            _ts003_in_body(stmt.body, body_tainted, method_base, should_check, found)
            else_tainted = set(tainted)
            _ts003_in_body(stmt.orelse, else_tainted, method_base, should_check, found)
            tainted.clear()
            tainted.update(body_tainted | else_tainted)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            _update_walrus_taint(stmt.iter, tainted)
            loop_tainted = set(tainted)
            _apply_assignment(stmt.target, stmt.iter, loop_tainted)
            _ts003_in_body(stmt.body, loop_tainted, method_base, should_check, found)
            else_tainted = tainted | loop_tainted
            _ts003_in_body(stmt.orelse, else_tainted, method_base, should_check, found)
            tainted.clear()
            tainted.update(loop_tainted | else_tainted)
        elif isinstance(stmt, ast.While):
            _update_walrus_taint(stmt.test, tainted)
            body_tainted = set(tainted)
            _ts003_in_body(stmt.body, body_tainted, method_base, should_check, found)
            else_tainted = tainted | body_tainted
            _ts003_in_body(stmt.orelse, else_tainted, method_base, should_check, found)
            tainted.clear()
            tainted.update(body_tainted | else_tainted)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                _update_walrus_taint(item.context_expr, tainted)
                if item.optional_vars is not None:
                    _apply_assignment(item.optional_vars, item.context_expr, tainted)
            _ts003_in_body(stmt.body, tainted, method_base, should_check, found)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            try_tainted = set(tainted)
            _ts003_in_body(stmt.body, try_tainted, method_base, should_check, found)
            merged = set(try_tainted)
            for handler in stmt.handlers:
                handler_tainted = tainted | try_tainted
                if handler.name:
                    handler_tainted.discard(handler.name)
                _ts003_in_body(
                    handler.body, handler_tainted, method_base, should_check, found
                )
                merged.update(handler_tainted)
            if stmt.orelse:
                else_tainted = set(try_tainted)
                _ts003_in_body(
                    stmt.orelse, else_tainted, method_base, should_check, found
                )
                merged.update(else_tainted)
            tainted.clear()
            tainted.update(merged)
            _ts003_in_body(stmt.finalbody, tainted, method_base, should_check, found)
        elif isinstance(stmt, ast.Match):
            _update_walrus_taint(stmt.subject, tainted)
            exhaustive = any(
                case.guard is None and _is_irrefutable(case.pattern)
                for case in stmt.cases
            )
            merged_match: set[str] = set() if exhaustive else set(tainted)
            for case in stmt.cases:
                case_tainted = set(tainted) - _pattern_bound_names(case.pattern)
                _update_walrus_taint(case.guard, case_tainted)
                _ts003_in_body(
                    case.body, case_tainted, method_base, should_check, found
                )
                merged_match.update(case_tainted)
            tainted.clear()
            tainted.update(merged_match)
        else:
            _update_walrus_taint(stmt, tainted)


def _span(node: ast.stmt | ast.expr) -> range:
    return range(node.lineno, (node.end_lineno or node.lineno) + 1)


def smells(path: Path, lines: ChangedLines | None) -> list[tuple[int, str, str]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    comments: dict[int, str] = {}
    own_line_comments: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            comments[token.start[0]] = token.string
            if not token.line[: token.start[1]].strip():
                own_line_comments.add(token.start[0])
    project = _project_aliases(tree)

    def is_added(node: ast.stmt | ast.expr) -> bool:
        return lines is None or any(n in lines.added for n in _span(node))

    def has_contract(stmt: ast.stmt) -> bool:
        above = stmt.lineno - 1
        return (
            above in own_line_comments and comments[above].startswith("# contract:")
        ) or any("# contract:" in comments.get(n, "") for n in _span(stmt))

    def is_checked_stmt(stmt: ast.stmt) -> bool:
        return (
            is_added(stmt)
            or (
                lines is not None
                and any(n in lines.after_removed_contract for n in _span(stmt))
            )
        ) and not has_contract(stmt)

    found: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and is_added(node):
            if target := _patched_private(node, project):
                found.append(
                    (node.lineno, "TS001", f"patches private internal {target}")
                )
        elif isinstance(node, ast.stmt) and is_checked_stmt(node):
            if _asserts_argv(node):
                found.append((node.lineno, "TS002", "asserts a whole tool argv"))
    _ts003_in_body(tree.body, set(), None, is_checked_stmt, found)
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="compare against")
    parser.add_argument(
        "--github", action="store_true", help="print GitHub Actions annotations"
    )
    parser.add_argument("--check", action="store_true", help="fail on findings")
    parser.add_argument(
        "files", type=Path, nargs="*", help="limit the scan to these test files"
    )
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    # A path the console can't encode must not crash the check.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        paths = {args.root / path for path in args.files} if args.files else None
        changed = changed_lines(args.base, args.root, paths)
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
