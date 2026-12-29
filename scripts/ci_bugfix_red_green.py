#!/usr/bin/env python3
"""Check that a bug-closing PR's changed tests fail on the parent and pass on head.

The parent is the merge-base of `--base` and `--head`; in CI that is the merge
commit's first parent, the current tip of the base branch. Verdict rules live in
`scripts/ci_bugfix_verdict.py`.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import configparser
import copy
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import symtable
import sys
import tempfile
import time
import tokenize
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import TypeGuard

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_bugfix_go import (  # noqa: E402
    GO_ROOT,
    GoTestDiff,
    changed_go_cases,
    is_go_test_entry,
    is_go_test_file,
    prepare_go,
    run_go_tests,
    select_go_test_files,
)
from scripts.ci_bugfix_gui import (  # noqa: E402
    GUI_TEST_ROOTS,
    GuiTestDiff,
    changed_gui_cases,
    is_app_test_file,
    is_gui_test_file,
    load_node_test_runtime,
    prepare_gui,
    prepare_gui_parser,
    run_gui_tests,
    select_gui_test_files,
)
from scripts.ci_bugfix_policy import (  # noqa: E402
    EXEMPT_LABEL,
    check_queued_bugfix,
    issues_phrase,
    live_decision,
)
from scripts.ci_bugfix_verdict import (  # noqa: E402
    RECOVERY_HINT,
    RedGreenVerdict,
    ReplayRunResult,
    VerdictClass,
    combine_test_runs,
    evaluate_red_green,
    no_supported_tests_verdict,
    parse_junit,
    parse_junit_runner_errors,
)
from scripts.ci_select_tests import select_tests  # noqa: E402
from scripts.ci_test_dependencies import is_test_filename  # noqa: E402
from scripts.maintainer_git import git_bytes, git_text  # noqa: E402

# BUGFIX_REQUIRED_POLICY_V1: pr_ci.yml uses this marker to select trusted base
# policy code after rollout. Keep it even if the policy's CLI changes.
MAX_TARGETS = 50
MAX_HELPER_MODULES = 5
PARALLEL_MIN_FILES = 4
MAX_PARALLEL_WORKERS = 4
DEFAULT_TIMEOUT_SECONDS = 120.0
# Python tests that live outside `tests/`: the desktop app's setup, packaging and
# translation tools, its bundle wrappers, and the Windows ARM64 packages.
TOOL_TEST_ROOTS = tuple(
    PurePosixPath(root)
    for root in (
        "gui/tools/tests",
        "gui/tools/localization/tests",
        "gui/tools/packaging/tests",
        "gui/tests/wgsextract",
        "packaging/windows-arm64/tests",
    )
)
# Go and tool tests can add the missing proof when the earlier tests ran normally
# but didn't reproduce the bug. They never excuse a failure on head, a crashed or
# unreadable parent run, or a parent timeout.
FALLBACK_CLASSES: frozenset[VerdictClass] = frozenset(
    {
        "no-tests",
        "no-head-passes",
        "green-green",
        "green-green-skipped",
        "parent-skipped",
        "red-green-collection",
    }
)
BROWSER_TIMEOUT_PER_FILE_SECONDS = 90.0
MAX_BROWSER_TIMEOUT_SECONDS = 420.0
# Assertion reds in other modules must still run when one module fails to import.
PARENT_PYTEST_ARGS = ("--continue-on-collection-errors",)
# Strip outer runner/coverage/cache variables so child pytest runs only target `tree`.
_BLOCKED_PYTEST_ENV_VARS = frozenset(
    {
        "PYTEST_ADDOPTS",
        "PYTEST_CURRENT_TEST",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
        "COVERAGE_PROCESS_START",
        "COVERAGE_PROCESS_CONFIG",
        "COV_CORE_SOURCE",
        "COV_CORE_CONFIG",
        "COV_CORE_DATAFILE",
        "PYTHONPYCACHEPREFIX",
        "PYTHONSAFEPATH",
        "PYTHONSTARTUP",
    }
)
PYTEST_PLUGIN = Path(__file__).resolve().parent / "ci_bugfix_pytest_plugin.py"
OID_RE = re.compile(r"^[0-9a-f]{40}$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def resolve_commit(repo: Path, ref: str) -> str:
    sha = git_text("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo).strip()
    if not OID_RE.fullmatch(sha):
        raise ValueError(f"Expected 40-char commit SHA for {ref!r}, got {sha!r}")
    return sha


def resolve_merge_base(repo: Path, base: str, head: str) -> str:
    sha = git_text("merge-base", base, head, cwd=repo).strip()
    if not OID_RE.fullmatch(sha):
        raise ValueError(f"Expected 40-char merge-base SHA, got {sha!r}")
    return sha


def changed_paths(repo: Path, parent_sha: str, head_sha: str) -> list[str]:
    """Return every POSIX path changed between `parent_sha` and `head_sha`."""
    raw = git_bytes(
        "diff", "--name-only", "--no-renames", "-z", parent_sha, head_sha, cwd=repo
    )
    return [path for path in raw.decode("utf-8").split("\0") if path]


def _is_tool_test_entry(rel_path: str) -> bool:
    path = PurePosixPath(rel_path)
    return ".." not in path.parts and any(
        root in path.parents for root in TOOL_TEST_ROOTS
    )


def _is_test_entry(rel_path: str) -> bool:
    parts = PurePosixPath(rel_path).parts
    return ".." not in parts and (
        parts[:1] == ("tests",)
        or any(parts[: len(root.parts)] == root.parts for root in GUI_TEST_ROOTS)
    )


def _changed_entries(
    repo: Path, parent_sha: str, head_sha: str, roots: Sequence[str]
) -> list[tuple[str, str]]:
    raw = git_bytes(
        "diff",
        "--name-status",
        "--no-renames",
        "-z",
        parent_sha,
        head_sha,
        "--",
        *roots,
        cwd=repo,
    )
    if not raw:
        return []
    fields = raw.decode("utf-8").rstrip("\0").split("\0")
    return list(zip(fields[::2], fields[1::2], strict=True))


def changed_tests_entries(
    repo: Path, parent_sha: str, head_sha: str
) -> list[tuple[str, str]]:
    """Return changed files under the Python and GUI test directories."""
    entries = _changed_entries(
        repo, parent_sha, head_sha, ["tests", *(str(root) for root in GUI_TEST_ROOTS)]
    )
    for _status, rel_path in entries:
        if not _is_test_entry(rel_path):
            raise ValueError(
                f"Unexpected path outside replay test directories: {rel_path}"
            )
    return entries


def changed_go_entries(
    repo: Path, parent_sha: str, head_sha: str
) -> list[tuple[str, str]]:
    """Return changed Go daemon test files, test data and test support packages."""
    return [
        (status, path)
        for status, path in _changed_entries(repo, parent_sha, head_sha, [str(GO_ROOT)])
        if is_go_test_entry(path)
    ]


def changed_tool_entries(
    repo: Path, parent_sha: str, head_sha: str
) -> list[tuple[str, str]]:
    """Return changed files in the tool test folders, including their test data."""
    return _changed_entries(
        repo, parent_sha, head_sha, [str(root) for root in TOOL_TEST_ROOTS]
    )


def select_tool_test_files(entries: Sequence[tuple[str, str]]) -> list[str]:
    return [
        path
        for status, path in entries
        if status != "D" and is_test_filename(PurePosixPath(path).name)
    ]


def _diff_changed_lines(
    repo: Path, parent_sha: str, head_sha: str, rel_path: str
) -> tuple[set[int], set[int]]:
    """Return the removed parent lines and added head lines, respectively."""
    diff = git_text(
        "diff",
        "--no-color",
        "--no-ext-diff",
        "-U0",
        parent_sha,
        head_sha,
        "--",
        rel_path,
        cwd=repo,
    )
    removed: set[int] = set()
    added: set[int] = set()
    for line in diff.splitlines():
        match = HUNK_RE.match(line)
        if not match:
            continue
        old_start, old_count, new_start, new_count = match.groups()
        for start, count, lines in (
            (old_start, old_count, removed),
            (new_start, new_count, added),
        ):
            first = int(start)
            lines.update(range(first, first + int(count or "1")))
    return removed, added


def _node_span(node: ast.stmt) -> set[int]:
    decorators = getattr(node, "decorator_list", ())
    start = min((node.lineno, *(d.lineno for d in decorators)))
    end = node.end_lineno or node.lineno
    return set(range(start, end + 1))


def _is_test_class(node: ast.stmt) -> TypeGuard[ast.ClassDef]:
    return isinstance(node, ast.ClassDef) and (
        node.name.startswith("Test")
        # Pytest collects these whatever their name is.
        or any(ast.unparse(base).endswith("TestCase") for base in node.bases)
    )


def _used_outside(tree: ast.Module, class_node: ast.ClassDef) -> bool:
    """Return whether anything else in the module names this class.

    A subclass or an alias runs the inherited tests under another node ID.
    """
    own = {id(node) for node in ast.walk(class_node)}
    return any(
        isinstance(node, ast.Name) and node.id == class_node.name
        for node in ast.walk(tree)
        if id(node) not in own
    )


def _module_node_spans(
    rel_path: str, tree: ast.Module
) -> Iterator[tuple[str, set[int]]]:
    for node in tree.body:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            yield f"{rel_path}::{node.name}", _node_span(node)
        elif _is_test_class(node) and not _used_outside(tree, node):
            class_target = f"{rel_path}::{node.name}"
            class_span = _node_span(node)
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    span = _node_span(item)
                    class_span.difference_update(span)
                    yield f"{class_target}::{item.name}", span
            yield class_target, class_span
        elif not isinstance(node, (ast.Import, ast.ImportFrom)):
            # Module-level helpers, fixtures and base classes can affect any test in
            # the module.
            yield rel_path, _node_span(node)


def touched_nodes_in_module(
    rel_path: str,
    source: str,
    changed_lines: set[int] | None,
    *,
    deleted_targets: Sequence[str] = (),
) -> list[str]:
    """Map changed lines and surviving targets touched only in the parent to node IDs."""
    if changed_lines is None:
        return [rel_path]
    try:
        tree = ast.parse(source)
        code_lines = _code_lines(source, tree)
    except (SyntaxError, tokenize.TokenError):
        return [rel_path]
    changed_code = changed_lines & code_lines
    # Parent-only test IDs must still exist in head, where pytest runs them.
    deleted = set(deleted_targets)
    selected: dict[str, None] = {}
    if rel_path in deleted:
        return [rel_path]
    for target, span in _module_node_spans(rel_path, tree):
        if target in deleted or span & changed_code:
            selected[target] = None
    if rel_path in selected:
        return [rel_path]
    return [target for target in selected if target.rpartition("::")[0] not in selected]


def _code_lines(source: str, tree: ast.Module) -> set[int]:
    """Return lines holding code, leaving out comments, blanks and docstrings."""
    lines: set[int] = set()
    skipped = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
    }
    for token in tokenize.generate_tokens(StringIO(source).readline):
        if token.type not in skipped:
            lines.update(range(token.start[0], token.end[0] + 1))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            lines.difference_update(_node_span(node))
    return lines


@dataclass(frozen=True)
class _SameFileOverlay:
    source: bytes
    tests: tuple[str, ...]
    helpers: tuple[str, ...]


@dataclass
class _OverlayPlan:
    modules: dict[str, _SameFileOverlay] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _global_names(scope: symtable.SymbolTable) -> Iterator[str]:
    for symbol in scope.get_symbols():
        if symbol.is_global():
            yield symbol.get_name()
    for child in scope.get_children():
        yield from _global_names(child)


def _direct_calls(test: ast.FunctionDef) -> set[str]:
    if any(
        not isinstance(d, ast.Call) or ast.unparse(d.func) != "pytest.mark.parametrize"
        for d in test.decorator_list
    ):
        raise ValueError(f"unsupported decorator on {test.name}")
    calls: set[str] = set()
    pending: list[ast.AST] = list(test.body)
    while pending:
        node = pending.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.add(node.func.id)
        pending.extend(ast.iter_child_nodes(node))
    return calls


def _check_bindings(tree: ast.Module, protected: set[str]) -> None:
    # Reject even conditional bindings and local shadowing of a supposed direct call.
    top_level = set(tree.body)
    definitions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node in top_level:
            if node.name not in definitions:
                definitions.add(node.name)
                continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            name = node.id
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, ast.alias):
            name = node.asname or node.name.partition(".")[0]
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            name = node.name or ""
        elif isinstance(node, ast.MatchMapping):
            name = node.rest or ""
        else:
            continue
        if name == "*" or name in protected:
            raise ValueError(f"ambiguous binding of {name}")


def _statement_source(lines: list[str], node: ast.stmt) -> str:
    return "".join(lines[min(_node_span(node)) - 1 : node.end_lineno]).rstrip("\r\n")


def _is_plain_helper(node: ast.FunctionDef) -> bool:
    return not (
        node.name.startswith(("test_", "pytest_", "setup_", "teardown_"))
        or node.name in {"setUpModule", "tearDownModule"}
        or node.decorator_list
    )


def _helper_change(old: ast.stmt, node: ast.stmt) -> str:
    if isinstance(old, (ast.Import, ast.ImportFrom)):
        raise ValueError(f"removed or changed import at parent line {old.lineno}")
    if not (
        isinstance(node, ast.FunctionDef)
        and isinstance(old, ast.FunctionDef)
        and old.name == node.name
    ):
        raise ValueError(f"changed or removed module statement near line {node.lineno}")
    if not _is_plain_helper(node) or not _is_plain_helper(old):
        raise ValueError(f"changed existing test, fixture or hook {node.name}")
    signature = copy.copy(node)
    signature.body = old.body
    if ast.dump(signature) != ast.dump(old):
        raise ValueError(f"changed helper signature {node.name}")
    return node.name


def _checked_replay(
    parent_lines: list[str],
    head_lines: list[str],
    additions: dict[int, list[str]],
    expected: list[ast.stmt],
    inserted: set[ast.stmt],
) -> bytes:
    lines = parent_lines.copy()
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    for position, statements in reversed(additions.items()):
        lines[position:position] = statements
    replay = "".join(lines).encode()
    actual = ast.parse(replay)
    if ast.dump(actual) != ast.dump(ast.Module(body=expected, type_ignores=[])):
        raise ValueError("reconstructed module AST mismatch")
    # Compare complete source spans, including decorators. In particular the
    # helper must match the Git parent, not the fixed implementation on head.
    replay_lines = replay.decode().splitlines(keepends=True)
    for original, rebuilt in zip(expected, actual.body, strict=True):
        source = head_lines if original in inserted else parent_lines
        wanted = hashlib.sha256(_statement_source(source, original).encode()).digest()
        found = hashlib.sha256(
            _statement_source(replay_lines, rebuilt).encode()
        ).digest()
        if wanted != found:
            raise ValueError(f"source mismatch at replay line {rebuilt.lineno}")
    return replay


class _NotSameFileCandidate(ValueError):
    """Ordinary test edits do not need overlay diagnostics."""


def _same_file_overlay(before: str, after: str) -> _SameFileOverlay:
    """Insert only new tests and imports into the parent, in head statement order."""
    parent = ast.parse(before)
    head = ast.parse(after)
    existing = {n.name for n in parent.body if isinstance(n, ast.FunctionDef)}
    tests = [
        n
        for n in head.body
        if isinstance(n, ast.FunctionDef)
        and n.name.startswith("test_")
        and n.name not in existing
    ]
    if not tests:
        raise _NotSameFileCandidate("no new top-level test functions")
    parent_helpers = {
        n.name: n
        for n in parent.body
        if isinstance(n, ast.FunctionDef) and _is_plain_helper(n)
    }
    if not any(
        isinstance(n, ast.FunctionDef)
        and _is_plain_helper(n)
        and n.name in parent_helpers
        and ast.dump(n) != ast.dump(parent_helpers[n.name])
        for n in head.body
    ):
        raise _NotSameFileCandidate("no changed ordinary top-level helper")
    reserved = set(_global_names(symtable.symtable(before, "<parent>", "exec")))
    test_names = tuple(n.name for n in tests)
    if reserved.intersection(test_names):
        raise ValueError("new test rebinds an existing name")
    reserved.update(test_names)
    reserved.update(vars(builtins))
    old_lines, new_lines = (
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
    )
    expected: list[ast.stmt] = []
    additions: dict[int, list[str]] = {}
    inserted: set[ast.stmt] = set()
    helpers: set[str] = set()
    imports: set[str] = set()
    index = 0
    for node in head.body:
        old = parent.body[index] if index < len(parent.body) else None
        unchanged = old is not None and ast.dump(old) == ast.dump(node)
        if (
            old is not None
            and unchanged
            and _statement_source(old_lines, old) == _statement_source(new_lines, node)
        ):
            expected.append(old)
            index += 1
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                raise ValueError("changed future import")
            for alias in node.names:
                name = alias.asname or alias.name.partition(".")[0]
                if name == "*" or name in reserved or name in imports:
                    raise ValueError(f"import rebinds {name}")
                imports.add(name)
        elif node not in tests:
            if old is None:
                raise ValueError(f"extra module statement at line {node.lineno}")
            name = _helper_change(old, node)
            if not unchanged:
                helpers.add(name)
            expected.append(old)
            index += 1
            continue
        inserted.add(node)
        position = min(_node_span(old)) - 1 if old else len(old_lines)
        additions.setdefault(position, []).append(
            _statement_source(new_lines, node) + "\n"
        )
        expected.append(node)
    if index != len(parent.body):
        raise ValueError("removed module statements")
    if not helpers:
        raise ValueError("no changed ordinary top-level helper")
    exercised: set[str] = set()
    for test in tests:
        called = _direct_calls(test) & helpers
        if not called:
            raise ValueError(f"{test.name} does not directly call a changed helper")
        exercised.update(called)
    if helpers != exercised:
        raise ValueError("changed helper not exercised by the new tests")
    if imports - {
        n.id for test in tests for n in ast.walk(test) if isinstance(n, ast.Name)
    }:
        raise ValueError("added import not used by new tests")
    _check_bindings(parent, helpers)
    _check_bindings(head, helpers.union(test_names))
    replay = _checked_replay(old_lines, new_lines, additions, expected, inserted)
    return _SameFileOverlay(replay, test_names, tuple(sorted(helpers)))


def select_changed_test_targets(
    repo: Path,
    parent_sha: str,
    head_sha: str,
    head_tree: Path,
    entries: Sequence[tuple[str, str]],
    plan: _OverlayPlan | None = None,
) -> list[str]:
    """Select changed pytest files/functions between `parent_sha` and `head_sha`."""
    if plan is None:
        plan = _OverlayPlan()
    targets: list[str] = []
    helper_paths: list[str] = []
    candidates: dict[str, str] = {}
    sources: dict[str, str] = {}
    for status, rel_path in entries:
        if status == "D":
            continue
        name = PurePosixPath(rel_path).name
        if is_test_filename(name):
            if status == "A":
                targets.append(rel_path)
            else:
                source = git_bytes("show", f"{head_sha}:{rel_path}", cwd=repo).decode(
                    "utf-8", errors="replace"
                )
                removed, added = _diff_changed_lines(
                    repo, parent_sha, head_sha, rel_path
                )
                deleted_targets: list[str] = []
                if removed:
                    parent_source = git_bytes(
                        "show", f"{parent_sha}:{rel_path}", cwd=repo
                    ).decode("utf-8", errors="replace")
                    deleted_targets = touched_nodes_in_module(
                        rel_path, parent_source, removed
                    )
                touched = touched_nodes_in_module(
                    rel_path, source, added, deleted_targets=deleted_targets
                )
                targets.extend(touched)
                sources[rel_path] = source
                if status == "M" and name.startswith("test_") and touched == [rel_path]:
                    candidates[rel_path] = (
                        parent_source
                        if removed
                        else git_bytes(
                            "show", f"{parent_sha}:{rel_path}", cwd=repo
                        ).decode("utf-8", errors="replace")
                    )
        else:
            helper_paths.append(rel_path)
    if helper_paths:
        # Unchanged tests that use a changed helper can be the regression.
        inferred = select_tests(helper_paths, repository=head_tree, known_only=True)
        if isinstance(inferred, list) and 0 < len(inferred) <= MAX_HELPER_MODULES:
            targets.extend(
                module
                for module in inferred
                if (head_tree / module).is_file()
                and is_test_filename(PurePosixPath(module).name)
            )
    # Plan against the ordinary capped selection. Expanding one module must not
    # evict any other target or cause a helper consumer to be selected twice.
    selected = list(dict.fromkeys(targets))[:MAX_TARGETS]
    all_changed_paths: list[str] | None = None
    for path, before in candidates.items():
        after = sources[path]
        if path not in selected:
            continue
        try:
            if "\ufffd" in before or "\ufffd" in after:
                raise ValueError("non-UTF-8 source")
            overlay = _same_file_overlay(before, after)
            if len(selected) - 1 + len(overlay.tests) > MAX_TARGETS:
                raise ValueError("expanded targets would exceed the target cap")
            if all_changed_paths is None:
                all_changed_paths = changed_paths(repo, parent_sha, head_sha)
            if any(not _is_test_entry(p) for p in all_changed_paths):
                raise ValueError(
                    "non-test files changed, so the helper could be setup rather "
                    "than the fix"
                )
            # A changed shared setup file or a consumer of this module can
            # turn a fixture mismatch into a false red elsewhere in the batch.
            for status, other in entries:
                if other == path:
                    continue
                if not is_test_filename(PurePosixPath(other).name):
                    raise ValueError(f"changed test setup or helper {other}")
                if status == "A" and other in selected and other not in sources:
                    sources[other] = git_bytes(
                        "show", f"{head_sha}:{other}", cwd=repo
                    ).decode("utf-8", errors="replace")
                if re.search(
                    rf"\b{re.escape(PurePosixPath(other).stem)}\b", after
                ) or re.search(
                    rf"\b{re.escape(PurePosixPath(path).stem)}\b",
                    sources.get(other, ""),
                ):
                    raise ValueError(f"possible test dependency with {other}")
        except _NotSameFileCandidate:
            continue
        except (SyntaxError, ValueError) as exc:
            plan.notes.append(
                f"{path}: same-file overlay unavailable: {exc}; using whole file."
            )
            continue
        plan.modules[path] = overlay
        plan.notes.append(
            f"{path}: same-file overlay preserves parent {', '.join(overlay.helpers)}."
        )
        position = selected.index(path)
        selected[position : position + 1] = [
            f"{path}::{name}" for name in overlay.tests
        ]
    return selected


def overlay_test_changes(
    repo: Path,
    parent_tree: Path,
    head_sha: str,
    entries: Sequence[tuple[str, str]],
    plan: _OverlayPlan | None = None,
) -> None:
    """Replay head's test additions, modifications and deletions on the parent."""
    for status, rel_path in entries:
        if not (
            _is_test_entry(rel_path)
            or _is_tool_test_entry(rel_path)
            or is_go_test_entry(rel_path)
        ):
            raise ValueError(
                f"Refusing to overlay path outside replay test directories: {rel_path}"
            )
        dest = parent_tree / rel_path
        if status == "D":
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        mode = git_text("ls-tree", head_sha, "--", rel_path, cwd=repo).split(" ", 1)[0]
        if plan and rel_path in plan.modules:
            if mode not in {"100644", "100755"}:
                raise ValueError(f"Not a regular file: {rel_path}")
            blob = plan.modules[rel_path].source
        else:
            blob = git_bytes("show", f"{head_sha}:{rel_path}", cwd=repo)
        if mode == "120000":
            dest.symlink_to(blob.decode("utf-8"))
        else:
            dest.write_bytes(blob)
            if mode == "100755":
                dest.chmod(0o755)
    _commit_overlay(parent_tree, [path for _, path in entries])


def _commit_overlay(tree: Path, paths: Sequence[str]) -> None:
    """Commit the overlay in its disposable worktree, so HEAD matches the files.

    Head's checkout is clean. A test that compares its own checkout with
    `git show HEAD` would otherwise fail on the parent because of the overlay.
    """
    git = ("git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false")
    identity = ("-c", "user.name=Bugfix replay", "-c", "user.email=ci@example.invalid")
    for command in (
        [*git, "add", "-A", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"],
        [*git, *identity, "commit", "-q", "--allow-empty", "-m", "Replay test changes"],
    ):
        completed = subprocess.run(
            command,
            cwd=tree,
            input="\0".join(f":(literal){path}" for path in paths),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if completed.returncode:
            raise RuntimeError(
                f"Could not commit the replayed tests: {completed.stderr.strip()}"
            )


@contextmanager
def detached_worktree(repo: Path, commit: str, directory: Path) -> Iterator[Path]:
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(directory), commit],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    original_error: BaseException | None = None
    try:
        yield directory
    except BaseException as error:
        original_error = error
        raise
    finally:
        try:
            removed = subprocess.run(
                ["git", "worktree", "remove", "--force", str(directory)],
                cwd=repo,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if removed.returncode != 0:
                raise RuntimeError(
                    f"Could not remove replay worktree {directory}: {removed.stderr.strip()}"
                )
            registered = subprocess.check_output(
                ["git", "worktree", "list", "--porcelain", "-z"], cwd=repo
            )
            if os.fsencode(
                f"worktree {directory.resolve().as_posix()}"
            ) in registered.split(b"\0"):
                raise RuntimeError(f"Replay worktree remains registered: {directory}")
        except Exception as error:
            if original_error is None:
                raise
            print(f"Replay worktree cleanup failed: {error}", file=sys.stderr)


def _has_pyproject_pytest_table(pyproject: Path) -> bool:
    """Return whether `pyproject.toml` defines a pytest config table."""
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return True
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return False
    tool_pytest = tool.get("pytest")
    if not isinstance(tool_pytest, dict):
        return False
    if any(key != "ini_options" for key in tool_pytest):
        return True
    return isinstance(tool_pytest.get("ini_options"), dict)


def _pytest_config_path(tree: Path, basetemp: Path) -> Path:
    """Return `tree`'s own pytest config, or an empty ini that blocks ancestor lookup."""
    # Match pytest 9.2's CONFIG_LOADERS_BY_NAME discovery precedence.
    for name in ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini"):
        candidate = tree / name
        if candidate.is_file():
            return candidate
    pyproject = tree / "pyproject.toml"
    if pyproject.is_file() and _has_pyproject_pytest_table(pyproject):
        return pyproject
    for filename, section in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        candidate = tree / filename
        if candidate.is_file():
            parser = configparser.ConfigParser()
            try:
                parser.read(candidate, encoding="utf-8")
            except (OSError, configparser.Error):
                return candidate
            if parser.has_section(section):
                return candidate
    basetemp.parent.mkdir(parents=True, exist_ok=True)
    empty_ini = basetemp.parent / f"{basetemp.name}-empty.ini"
    empty_ini.write_text("", encoding="utf-8")
    return empty_ini


def _is_windows_ntstatus_crash(exit_code: int) -> bool:
    """Return whether `exit_code` is a Windows NTSTATUS crash code (0xC0000000..0xEFFFFFFF)."""
    return (
        0xC0000000 <= exit_code <= 0xEFFFFFFF or -0x40000000 <= exit_code <= -0x10000000
    )


def _pytest_env(
    tree: Path,
    pycache_prefix: Path,
    plugin_dir: Path,
    extra_paths: Sequence[Path] = (),
) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if (
            key.upper() if sys.platform == "win32" else key
        ) in _BLOCKED_PYTEST_ENV_VARS:
            del env[key]
    env["PYTHONPATH"] = os.pathsep.join(
        str(path)
        for path in (plugin_dir, tree / "src", tree, tree / "tests", *extra_paths)
    )
    # A private empty pycache prefix makes Python ignore any pre-existing stale
    # in-tree `.pyc` files without mutating `<tree>/__pycache__`.
    env["PYTHONPYCACHEPREFIX"] = str(pycache_prefix)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_pytest(
    tree: Path,
    targets: Sequence[str],
    *,
    junit_path: Path,
    basetemp: Path,
    python_executable: str = sys.executable,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    extra_args: Sequence[str] = (),
    call_only: bool = False,
    assertions_only: bool = False,
    import_paths: Sequence[str] = (),
) -> ReplayRunResult:
    # Pytest builds node IDs relative to rootdir, but cwd follows symlinks.
    tree = tree.resolve()
    basetemp_resolved = basetemp.resolve()
    basetemp_resolved.parent.mkdir(parents=True, exist_ok=True)
    config_path = _pytest_config_path(tree, basetemp_resolved)
    parallel_args = _parallel_pytest_args(tree, targets, extra_args, python_executable)
    base_command = [
        python_executable,
        "-m",
        "pytest",
        "-q",
        "--no-header",
        "-p",
        "no:cacheprovider",
        "-c",
        str(config_path),
        f"--rootdir={tree}",
        # rootdir controls node IDs; confcutdir also bounds ancestor collection.
        f"--confcutdir={tree}",
        f"--basetemp={basetemp}",
        f"--junitxml={junit_path}",
        "-p",
        PYTEST_PLUGIN.stem,
    ]
    exit_code = -1
    timed_out = False
    stdout = ""
    stderr = ""
    used_xdist = "-n" in parallel_args
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(
        prefix=f"{basetemp_resolved.name}-pycache-",
        dir=basetemp_resolved.parent,
        ignore_cleanup_errors=True,
    ) as pycache_dir:
        # Import only the plugin from this checkout, never the scripts beside it.
        plugin_dir = Path(pycache_dir) / "bugfix-plugin"
        plugin_dir.mkdir()
        shutil.copy(PYTEST_PLUGIN, plugin_dir)
        completion_path = plugin_dir / "completion.json"
        base_command.append(f"--bugfix-report={completion_path}")
        command = [*base_command, *parallel_args, *extra_args, *targets]
        env = _pytest_env(
            tree,
            Path(pycache_dir),
            plugin_dir,
            [tree / path for path in import_paths],
        )
        original_collection_errors: tuple[tuple[str, str, str], ...] = ()
        excluded_modules: set[str] = set()
        for replay in range(2):
            for attempt in range(2):
                if attempt == 0 and replay == 0:
                    attempt_timeout = timeout
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    attempt_timeout = remaining
                junit_path.unlink(missing_ok=True)
                completion_path.unlink(missing_ok=True)
                exit_code, timed_out, stdout, stderr = _exec_pytest(
                    command, cwd=tree, env=env, timeout=attempt_timeout
                )
                if not (
                    attempt == 0
                    and sys.platform == "win32"
                    and not timed_out
                    and not junit_path.is_file()
                    and _is_windows_ntstatus_crash(exit_code)
                ):
                    break
            passed, failed, skipped, collection_errors = parse_junit(
                junit_path, call_only=call_only, assertions_only=assertions_only
            )
            startup_error = (
                used_xdist
                and not timed_out
                and _is_xdist_startup_error(exit_code, junit_path, stdout, stderr)
            )
            collection_mismatch = (
                used_xdist
                and not timed_out
                and not startup_error
                and _is_xdist_collection_mismatch(
                    passed, failed, skipped, stdout, stderr
                )
            )
            if startup_error or collection_mismatch:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    junit_path.unlink(missing_ok=True)
                    completion_path.unlink(missing_ok=True)
                    retry_prefix = _DISABLE_XDIST_ARGS if startup_error else ()
                    serial_command = [
                        *base_command,
                        *retry_prefix,
                        *extra_args,
                        *targets,
                    ]
                    exit_code, timed_out, stdout, stderr = _exec_pytest(
                        serial_command, cwd=tree, env=env, timeout=remaining
                    )
                    passed, failed, skipped, collection_errors = parse_junit(
                        junit_path,
                        call_only=call_only,
                        assertions_only=assertions_only,
                    )
                    used_xdist = False
                    parallel_args = retry_prefix
            # A module skipped while collecting has no class name: no test ran.
            ran_a_skip = any(classname for classname, _ in skipped)
            if replay or timed_out or passed or failed or ran_a_skip:
                break
            if parse_junit_runner_errors(junit_path, stdout=stdout, stderr=stderr):
                break
            if not all(arg in extra_args for arg in PARENT_PYTEST_ARGS):
                break
            # A node ID in a module that can't load, or that skips itself while
            # loading, makes pytest abort before any other tests run, even with
            # --continue-on-collection-errors.
            unloadable = {
                name
                for classname, name, message in collection_errors
                if not classname and message == "collection failure"
            } | {name for _, name in skipped}
            collapsed = {
                target.partition("::")[0]
                for target in targets
                if "::" in target
                and target.partition("::")[0].removesuffix(".py").replace("/", ".")
                in unloadable
            }
            if not collapsed or deadline - time.monotonic() <= 0:
                break
            original_collection_errors = collection_errors
            excluded_modules = {
                path.removesuffix(".py").replace("/", ".") for path in collapsed
            }
            targets = list(
                dict.fromkeys(
                    target.partition("::")[0]
                    if target.partition("::")[0] in collapsed
                    else target
                    for target in targets
                )
            )
            command = [*base_command, *parallel_args, *extra_args, *targets]
            # Only test-body failures in the remaining selection can supply red.
            call_only = True
        if excluded_modules:
            # If an import is flaky and succeeds on replay, whole-file collection
            # can run unselected cases. None of that module's results are evidence.
            def eligible(case: tuple[str, str]) -> bool:
                return not any(
                    case[0] == module or case[0].startswith(module + ".")
                    for module in excluded_modules
                )

            passed = frozenset(case for case in passed if eligible(case))
            failed = frozenset(case for case in failed if eligible(case))
            skipped = frozenset(case for case in skipped if eligible(case))
            collection_errors = tuple(
                dict.fromkeys(
                    (
                        *original_collection_errors,
                        *(error for error in collection_errors if eligible(error[:2])),
                    )
                )
            )
        early_stop = _early_stop(completion_path, exit_code, stderr or stdout)
    runner_errors = parse_junit_runner_errors(
        junit_path,
        stdout=stdout if used_xdist and exit_code != 0 else "",
        stderr=stderr if used_xdist and exit_code != 0 else "",
    )
    if not runner_errors and not timed_out and early_stop:
        runner_errors = (early_stop,)
    return ReplayRunResult(
        passed=passed,
        failed=failed,
        skipped=skipped,
        collection_errors=collection_errors,
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        runner_errors=runner_errors,
    )


def _early_stop(completion_path: Path, exit_code: int, output: str) -> str | None:
    """Describe a pytest run that ended before all of its tests finished.

    An exit code can't show this: `pytest.exit` accepts any code, including the
    ones for passed and failed runs.
    """
    try:
        report = json.loads(completion_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        tail = " | ".join(line for line in output.splitlines()[-5:] if line.strip())
        return f"pytest died without finishing (exit {exit_code}): {tail}"
    if (
        report["exit_code"] == exit_code
        and not report["aborted"]
        and (
            # Pytest stopped by itself before the first test, for example because
            # of import errors, which are reported separately.
            (exit_code != 0 and not report["started"])
            or (exit_code in (0, 1, 5) and not report["unfinished"])
        )
    ):
        return None
    return f"pytest stopped early with exit {exit_code}"


_XDIST_MODULES = ("xdist", "xdist.plugin", "xdist.newhooks", "execnet")
_DISABLE_XDIST_ARGS = ("-p", "no:xdist", "-p", "no:xdist.looponfail")
_XDIST_STARTUP_ERROR_RE = re.compile(
    r'Error (?:importing|while loading) plugin "xdist[^"]*"'
    r'|Error while loading plugin "pytest11"\.[\s\S]*(?:xdist[/\\]|No module named \'(?:xdist|execnet)\')'
    r"|unrecognized arguments:[^\n]*(?:^|\s)(?:-n|--dist)\b",
    re.MULTILINE,
)


def _exec_pytest(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, bool, str, str]:
    from scripts.ci_bugfix_gui import (
        _decode_partial,
        _spawn_node,
        _terminate_process_group,
    )

    process = _spawn_node(list(command), cwd, env=env)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return process.returncode, False, stdout, stderr
    except subprocess.TimeoutExpired as exc:
        _terminate_process_group(process)
        try:
            stdout, stderr = process.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            stdout, stderr = _decode_partial(exc.stdout), _decode_partial(exc.stderr)
        return -1, True, stdout, stderr
    finally:
        if process.poll() is None:
            _terminate_process_group(process)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _is_xdist_startup_error(
    exit_code: int,
    junit_path: Path,
    stdout: str,
    stderr: str,
) -> bool:
    if exit_code not in (3, 4) or junit_path.is_file():
        return False
    return bool(_XDIST_STARTUP_ERROR_RE.search(f"{stdout}\n{stderr}"))


def _is_xdist_collection_mismatch(
    passed: frozenset[tuple[str, str]],
    failed: frozenset[tuple[str, str]],
    skipped: frozenset[tuple[str, str]],
    stdout: str,
    stderr: str,
) -> bool:
    return (
        not passed
        and not failed
        and not skipped
        and "Different tests were collected between" in f"{stdout}\n{stderr}"
    )


def _split_addopts(value: object) -> list[str]:
    if isinstance(value, str):
        try:
            return shlex.split(value)
        except ValueError:
            return value.split()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return []


def _ini_addopts(path: Path, section: str) -> list[str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return []
    if not parser.has_section(section):
        return []
    return _split_addopts(parser.get(section, "addopts", fallback=""))


def _tree_pytest_addopts(tree: Path) -> list[str]:
    """Return `addopts` tokens from `tree`'s active pytest config, if any."""
    for name in ("pytest.toml", ".pytest.toml"):
        candidate = tree / name
        if candidate.is_file():
            try:
                data = tomllib.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                return []
            table = data.get("pytest")
            return (
                _split_addopts(table.get("addopts")) if isinstance(table, dict) else []
            )
    for name in ("pytest.ini", ".pytest.ini"):
        candidate = tree / name
        if candidate.is_file():
            return _ini_addopts(candidate, "pytest")
    pyproject = tree / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return []
        tool = data.get("tool")
        if isinstance(tool, dict):
            tool_pytest = tool.get("pytest")
            if isinstance(tool_pytest, dict):
                if "addopts" in tool_pytest:
                    return _split_addopts(tool_pytest.get("addopts"))
                ini_options = tool_pytest.get("ini_options")
                if isinstance(ini_options, dict):
                    return _split_addopts(ini_options.get("addopts"))
                if any(key != "ini_options" for key in tool_pytest):
                    return []
    for filename, section in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        candidate = tree / filename
        if candidate.is_file():
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read(candidate, encoding="utf-8")
            except (OSError, configparser.Error):
                return []
            if parser.has_section(section):
                return _split_addopts(parser.get(section, "addopts", fallback=""))
    return []


def _extra_args_control_xdist(extra_args: Sequence[str]) -> bool:
    """Return whether caller-supplied pytest args already configure or disable xdist."""
    for index, arg in enumerate(extra_args):
        if (
            arg.startswith("-n")
            or arg == "--numprocesses"
            or arg.startswith("--numprocesses=")
            or arg == "--dist"
            or arg.startswith("--dist=")
            or arg == "--tx"
            or arg.startswith("--tx=")
            or arg == "-d"
            or arg == "-pno:xdist"
        ):
            return True
        if (
            arg == "-p"
            and index + 1 < len(extra_args)
            and extra_args[index + 1] == "no:xdist"
        ):
            return True
    return False


def _python_has_xdist(python_executable: str) -> bool:
    """Return whether `python_executable` can import the `pytest-xdist` plugin."""
    if python_executable == sys.executable:
        try:
            importlib.import_module("xdist")
            importlib.import_module("xdist.plugin")
            importlib.import_module("xdist.newhooks")
            importlib.import_module("execnet")
        except Exception:
            return False
        return True
    probe = "import xdist, xdist.plugin, xdist.newhooks, execnet"
    try:
        completed = subprocess.run(
            [python_executable, "-c", probe],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _args_override_config(args: Sequence[str]) -> bool:
    """Return whether pytest args specify an explicit config file."""
    return any(
        arg.startswith("-c")
        or arg == "--config-file"
        or arg.startswith("--config-file=")
        for arg in args
    )


def _parallel_pytest_args(
    tree: Path,
    targets: Sequence[str],
    extra_args: Sequence[str],
    python_executable: str,
) -> tuple[str, ...]:
    """Return pytest-xdist flags for multi-file replays, or serial/disable flags."""
    env_addopts = _split_addopts(os.environ.get("PYTEST_ADDOPTS", ""))
    if (
        _extra_args_control_xdist(extra_args)
        or _extra_args_control_xdist(env_addopts)
        or _args_override_config(extra_args)
        or _args_override_config(env_addopts)
        or _extra_args_control_xdist(_tree_pytest_addopts(tree))
    ):
        return ()
    distinct_files = {target.partition("::")[0] for target in targets if target}
    if len(distinct_files) < PARALLEL_MIN_FILES:
        return ()
    workers = min(len(distinct_files), os.cpu_count() or 1, MAX_PARALLEL_WORKERS)
    if workers < 2:
        return ()
    if not _python_has_xdist(python_executable):
        return _DISABLE_XDIST_ARGS
    return (
        "-p",
        "xdist",
        "-n",
        str(workers),
        "--dist",
        "loadgroup",
        "--max-worker-restart=0",
    )


def _is_clean_head(repo: Path, head_sha: str) -> bool:
    try:
        current = resolve_commit(repo, "HEAD")
    except (subprocess.CalledProcessError, ValueError):
        return False
    return (
        current == head_sha and not git_text("status", "--porcelain", cwd=repo).strip()
    )


def plan_changed_tests(
    repo: Path,
    parent_sha: str,
    head_sha: str,
    head_tree: Path,
    bug_issues: Sequence[int],
    plan: _OverlayPlan | None = None,
) -> tuple[list[tuple[str, str]], list[str], RedGreenVerdict | None]:
    """Return changed test entries, replay targets and any early failure verdict."""
    entries = changed_tests_entries(repo, parent_sha, head_sha)
    python_targets = select_changed_test_targets(
        repo,
        parent_sha,
        head_sha,
        head_tree,
        [(status, path) for status, path in entries if path.startswith("tests/")],
        plan,
    )
    targets = python_targets + select_gui_test_files(entries)[:MAX_TARGETS]
    if not targets:
        return (
            entries,
            [],
            no_supported_tests_verdict(
                changed_paths(repo, parent_sha, head_sha), bug_issues
            ),
        )
    return entries, targets, None


def _gui_rename_sources(
    repo: Path,
    parent_sha: str,
    head_sha: str,
    gui_targets: Sequence[str],
) -> list[str]:
    """Return parent paths renamed into `gui_targets` (including from outside GUI test dirs)."""
    raw = git_bytes(
        "diff",
        "--name-status",
        "--diff-filter=R",
        "-M",
        "-z",
        parent_sha,
        head_sha,
        cwd=repo,
    )
    if not raw:
        return []
    fields = raw.decode("utf-8").rstrip("\0").split("\0")
    target_set = set(gui_targets)
    sources: list[str] = []
    for index in range(0, len(fields), 3):
        _status, old_path, new_path = fields[index : index + 3]
        if new_path in target_set:
            sources.append(old_path)
    return sources


def _gui_test_diffs(
    repo: Path,
    parent_sha: str,
    head_sha: str,
    entries: Sequence[tuple[str, str]],
    gui_targets: Sequence[str],
) -> list[GuiTestDiff]:
    diffs: list[GuiTestDiff] = []
    target_set = set(gui_targets)
    seen_before: set[str] = set()
    for status, path in entries:
        if path in target_set:
            before = ""
            if status != "A":
                before = git_bytes("show", f"{parent_sha}:{path}", cwd=repo).decode(
                    "utf-8", errors="replace"
                )
                seen_before.add(path)
            after = git_bytes("show", f"{head_sha}:{path}", cwd=repo).decode(
                "utf-8", errors="replace"
            )
            diffs.append(GuiTestDiff(file=path, before=before, after=after))
        elif status != "A" and is_gui_test_file(path):
            # Deleted/renamed-away or overflow New UI test files supply parent
            # cases for cross-file move and rename matching.
            before = git_bytes("show", f"{parent_sha}:{path}", cwd=repo).decode(
                "utf-8", errors="replace"
            )
            seen_before.add(path)
            diffs.append(GuiTestDiff(file=path, before=before, after=None))
    for old_path in _gui_rename_sources(repo, parent_sha, head_sha, gui_targets):
        if old_path not in seen_before:
            before = git_bytes("show", f"{parent_sha}:{old_path}", cwd=repo).decode(
                "utf-8", errors="replace"
            )
            seen_before.add(old_path)
            diffs.append(GuiTestDiff(file=old_path, before=before, after=None))
    return diffs


def verify_red_green(
    *,
    repo: Path,
    base: str,
    head: str,
    python_executable: str = sys.executable,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    bug_issues: Sequence[int] = (),
) -> RedGreenVerdict:
    """Run the changed tests on head and on the parent, then classify the result."""
    head_sha = resolve_commit(repo, head)
    parent_sha = resolve_merge_base(repo, base, head_sha)
    with tempfile.TemporaryDirectory(
        prefix="bugfix-red-green-", ignore_cleanup_errors=True
    ) as tmp_name:
        tmp = Path(tmp_name)
        plan = _OverlayPlan()
        head_context = (
            nullcontext(repo)
            if _is_clean_head(repo, head_sha)
            else detached_worktree(repo, head_sha, tmp / "head")
        )
        with head_context as head_tree:
            verdict = _run_verification_with_head(
                plan=plan,
                repo=repo,
                head_tree=head_tree,
                parent_sha=parent_sha,
                head_sha=head_sha,
                tmp=tmp,
                python_executable=python_executable,
                timeout=timeout,
                bug_issues=bug_issues,
            )
        notes = list(plan.notes)
        if verdict.passed:
            for path, overlay in plan.modules.items():
                module = path.removesuffix(".py").replace("/", ".")
                if any(
                    case.partition("::")[0] == module
                    or case.partition("::")[0].endswith("." + module)
                    for case in verdict.red_tests
                ):
                    notes.append(
                        f"{path}: same-file red came from parent helper(s) "
                        f"{', '.join(overlay.helpers)}."
                    )
        return replace(verdict, summary=" ".join([verdict.summary, *notes]))


def _head_run_failed(run: ReplayRunResult) -> bool:
    return bool(
        run.timed_out
        or run.collection_errors
        or run.failed
        or run.runner_errors
        or run.exit_code not in (0, 5)
    )


def gui_timeout_seconds(timeout: float, gui_targets: Sequence[str]) -> float:
    """Return the per-side timeout budget for GUI test targets."""
    if timeout < DEFAULT_TIMEOUT_SECONDS:
        return timeout
    browser_count = sum(1 for path in gui_targets if path.endswith(".browser.mjs"))
    if browser_count <= 0:
        return timeout
    return max(
        timeout,
        min(
            MAX_BROWSER_TIMEOUT_SECONDS,
            BROWSER_TIMEOUT_PER_FILE_SECONDS * browser_count,
        ),
    )


def _go_test_diffs(
    repo: Path, parent_sha: str, head_sha: str, entries: Sequence[tuple[str, str]]
) -> list[GoTestDiff]:
    def source(commit: str, path: str) -> str:
        return git_bytes("show", f"{commit}:{path}", cwd=repo).decode(
            "utf-8", errors="replace"
        )

    return [
        GoTestDiff(
            file=path,
            before="" if status == "A" else source(parent_sha, path),
            after=None if status == "D" else source(head_sha, path),
        )
        for status, path in entries
        if is_go_test_file(path)
    ]


def _replayed_entries(
    repo: Path, parent_sha: str, head_sha: str
) -> list[tuple[str, str]]:
    """Return every changed test file, whichever runner it belongs to."""
    return [
        *changed_tests_entries(repo, parent_sha, head_sha),
        *changed_go_entries(repo, parent_sha, head_sha),
        *changed_tool_entries(repo, parent_sha, head_sha),
    ]


def _run_go_verification(
    *,
    repo: Path,
    parent_sha: str,
    head_sha: str,
    tmp: Path,
    timeout: float,
    bug_issues: Sequence[int],
) -> RedGreenVerdict:
    go_entries = changed_go_entries(repo, parent_sha, head_sha)
    with detached_worktree(repo, parent_sha, tmp / "parent-go") as parent_tree:
        # Pick the cases with the trusted parent's module before head code runs.
        cases = changed_go_cases(
            parent_tree, _go_test_diffs(repo, parent_sha, head_sha, go_entries)
        )
        targets = [
            f"{GO_ROOT}/{package}::{test}"
            for package, tests in cases.packages.items()
            for test in tests
        ]
        if not targets:
            detail = (
                f"changed Go tests don't build on this runner ({', '.join(cases.excluded[:3])})"
                if cases.excluded
                else "no Go test function was added or edited"
            )
            return RedGreenVerdict(
                outcome="fail",
                classification="no-tests",
                summary=f"PR closes {issues_phrase(bug_issues)}, but {detail}.",
            )
        with detached_worktree(repo, head_sha, tmp / "head-go") as head_tree:
            prepare_go(head_tree, cases)
            head_run = combine_test_runs(
                run_go_tests(head_tree, "head", cases, timeout)
            )
        parent_run: ReplayRunResult | None = None
        if head_run.passed_cleanly:
            overlay_test_changes(
                repo,
                parent_tree,
                head_sha,
                _replayed_entries(repo, parent_sha, head_sha),
            )
            prepare_go(parent_tree, cases)
            parent_run = combine_test_runs(
                run_go_tests(parent_tree, "parent", cases, timeout)
            )
    return evaluate_red_green(
        head_run,
        parent_run,
        targets=targets,
        parent_sha=parent_sha,
        bug_issues=bug_issues,
    )


def _run_tool_verification(
    *,
    repo: Path,
    parent_sha: str,
    head_sha: str,
    tmp: Path,
    python_executable: str,
    timeout: float,
    bug_issues: Sequence[int],
) -> RedGreenVerdict:
    """Replay changed Python tests from the tool test folders.

    As in the Go replay, only a failed assertion in the test itself counts on the
    parent.
    """
    entries = changed_tool_entries(repo, parent_sha, head_sha)
    test_files = set(select_tool_test_files(entries))

    def run(tree: Path, side: str, *, parent: bool) -> ReplayRunResult:
        return run_pytest(
            tree,
            targets,
            junit_path=tmp / f"{side}-tools.xml",
            basetemp=tmp / f"{side}-tools-tmp",
            python_executable=python_executable,
            timeout=timeout,
            # These suites normally run one file at a time and can share ports.
            extra_args=(*_DISABLE_XDIST_ARGS, *(PARENT_PYTEST_ARGS if parent else ())),
            assertions_only=parent,
            # The desktop app runs its tool tests from `gui/`.
            import_paths=("gui",),
        )

    with detached_worktree(repo, head_sha, tmp / "head-tools") as head_tree:
        targets = select_changed_test_targets(
            repo,
            parent_sha,
            head_sha,
            head_tree,
            [(status, path) for status, path in entries if path in test_files],
        )
        if not targets:
            return RedGreenVerdict(
                outcome="fail",
                classification="no-tests",
                summary=(
                    f"PR closes {issues_phrase(bug_issues)}, but no tool test was "
                    "added or edited."
                ),
            )
        head_run = run(head_tree, "head", parent=False)
    parent_run: ReplayRunResult | None = None
    if head_run.passed_cleanly:
        with detached_worktree(repo, parent_sha, tmp / "parent-tools") as parent_tree:
            overlay_test_changes(
                repo,
                parent_tree,
                head_sha,
                _replayed_entries(repo, parent_sha, head_sha),
            )
            parent_run = run(parent_tree, "parent", parent=True)
    return evaluate_red_green(
        head_run,
        parent_run,
        targets=targets,
        parent_sha=parent_sha,
        bug_issues=bug_issues,
    )


def _run_verification_with_head(
    *,
    plan: _OverlayPlan,
    repo: Path,
    head_tree: Path,
    parent_sha: str,
    head_sha: str,
    tmp: Path,
    python_executable: str,
    timeout: float,
    bug_issues: Sequence[int],
) -> RedGreenVerdict:
    verdict = _run_python_and_gui_verification(
        plan=plan,
        repo=repo,
        head_tree=head_tree,
        parent_sha=parent_sha,
        head_sha=head_sha,
        tmp=tmp,
        python_executable=python_executable,
        timeout=timeout,
        bug_issues=bug_issues,
    )
    if verdict.classification in FALLBACK_CLASSES and select_go_test_files(
        changed_go_entries(repo, parent_sha, head_sha)
    ):
        verdict = _add_fallback_verdict(
            verdict,
            "Go tests",
            _run_go_verification(
                repo=repo,
                parent_sha=parent_sha,
                head_sha=head_sha,
                tmp=tmp,
                timeout=timeout,
                bug_issues=bug_issues,
            ),
        )
    if verdict.classification in FALLBACK_CLASSES and select_tool_test_files(
        changed_tool_entries(repo, parent_sha, head_sha)
    ):
        verdict = _add_fallback_verdict(
            verdict,
            "Tool tests",
            _run_tool_verification(
                repo=repo,
                parent_sha=parent_sha,
                head_sha=head_sha,
                tmp=tmp,
                python_executable=python_executable,
                timeout=timeout,
                bug_issues=bug_issues,
            ),
        )
    return verdict


def _add_fallback_verdict(
    earlier: RedGreenVerdict, label: str, latest: RedGreenVerdict
) -> RedGreenVerdict:
    if latest.passed or not earlier.targets:
        return latest
    # A failure on head, a crash or a timeout stops any later fallback.
    decisive = latest if latest.classification not in FALLBACK_CLASSES else earlier
    return replace(
        decisive,
        summary=f"{earlier.summary} {label}: {latest.summary}",
        targets=(*earlier.targets, *latest.targets),
    )


def _run_python_and_gui_verification(
    *,
    plan: _OverlayPlan,
    repo: Path,
    head_tree: Path,
    parent_sha: str,
    head_sha: str,
    tmp: Path,
    python_executable: str,
    timeout: float,
    bug_issues: Sequence[int],
) -> RedGreenVerdict:
    entries, targets, failure = plan_changed_tests(
        repo, parent_sha, head_sha, head_tree, bug_issues, plan
    )
    if failure is not None:
        return failure
    python_targets = [path for path in targets if path.startswith("tests/")]
    gui_targets = [path for path in targets if is_gui_test_file(path)]

    python_head: ReplayRunResult | None = None
    python_parent: ReplayRunResult | None = None
    if python_targets:
        python_head = run_pytest(
            head_tree,
            python_targets,
            junit_path=tmp / "head.xml",
            basetemp=tmp / "head-tmp",
            python_executable=python_executable,
            timeout=timeout,
        )
        if _head_run_failed(python_head):
            return evaluate_red_green(
                python_head,
                None,
                targets=python_targets,
                parent_sha=parent_sha,
                bug_issues=bug_issues,
            )
        if python_head.passed_cleanly:
            with detached_worktree(
                repo, parent_sha, tmp / "parent-python"
            ) as parent_tree:
                overlay_test_changes(
                    repo,
                    parent_tree,
                    head_sha,
                    [
                        (status, path)
                        for status, path in entries
                        if _is_test_entry(path)
                    ],
                    plan,
                )
                python_parent = run_pytest(
                    parent_tree,
                    python_targets,
                    junit_path=tmp / "parent.xml",
                    basetemp=tmp / "parent-tmp",
                    python_executable=python_executable,
                    timeout=timeout,
                    extra_args=PARENT_PYTEST_ARGS,
                    call_only=bool(plan.modules),
                )
            python_verdict = evaluate_red_green(
                python_head,
                python_parent,
                targets=python_targets,
                parent_sha=parent_sha,
                bug_issues=bug_issues,
            )
            if python_verdict.passed or not gui_targets:
                return python_verdict
        elif not gui_targets:
            return evaluate_red_green(
                python_head,
                None,
                targets=python_targets,
                parent_sha=parent_sha,
                bug_issues=bug_issues,
            )

    # Compute changed GUI cases on the trusted parent tree before any PR-controlled
    # build or dependency installation runs, and always replay GUI tests in a
    # disposable head worktree so `--repo` is never mutated.
    with detached_worktree(repo, parent_sha, tmp / "parent-gui") as parent_tree:
        prepare_gui_parser(parent_tree)
        gui_cases = changed_gui_cases(
            parent_tree,
            _gui_test_diffs(repo, parent_sha, head_sha, entries, gui_targets),
        )
        active_gui_targets = [path for path, cases in gui_cases.items() if cases]
        gui_timeout = gui_timeout_seconds(timeout, active_gui_targets)
        if active_gui_targets:
            gui_head_ctx = (
                detached_worktree(repo, head_sha, tmp / "head-gui")
                if head_tree == repo
                else nullcontext(head_tree)
            )
            with gui_head_ctx as gui_head_tree:
                # Both sides run the head's tests and flags so a changed flag
                # cannot supply the parent's red.
                gui_runtime = load_node_test_runtime(gui_head_tree, active_gui_targets)
                prepare_gui(gui_head_tree, active_gui_targets)
                gui_head = combine_test_runs(
                    run_gui_tests(
                        gui_head_tree,
                        "head",
                        gui_cases,
                        gui_timeout,
                        runtime=gui_runtime,
                    )
                )
        else:
            gui_head = combine_test_runs(())
        combined_head = combine_test_runs(
            [run for run in (python_head, gui_head) if run is not None]
        )
        if _head_run_failed(gui_head):
            return evaluate_red_green(
                combined_head,
                None,
                targets=targets,
                parent_sha=parent_sha,
                bug_issues=bug_issues,
            )
        if not active_gui_targets or not gui_head.passed_cleanly:
            if not combined_head.passed_cleanly:
                return evaluate_red_green(
                    combined_head,
                    None,
                    targets=targets,
                    parent_sha=parent_sha,
                    bug_issues=bug_issues,
                )
            return evaluate_red_green(
                combined_head,
                python_parent,
                targets=targets,
                parent_sha=parent_sha,
                bug_issues=bug_issues,
            )
        overlay_test_changes(
            repo,
            parent_tree,
            head_sha,
            [(status, path) for status, path in entries if _is_test_entry(path)],
        )
        prepare_gui(parent_tree, active_gui_targets)
        gui_parent = combine_test_runs(
            run_gui_tests(
                parent_tree, "parent", gui_cases, gui_timeout, runtime=gui_runtime
            )
        )
    return evaluate_red_green(
        combined_head,
        combine_test_runs(
            [run for run in (python_parent, gui_parent) if run is not None]
        ),
        targets=targets,
        parent_sha=parent_sha,
        bug_issues=bug_issues,
    )


def _write_outputs(path: Path | None, values: dict[str, str]) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as stream:
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def _append_summary(path: Path | None, line: str) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line.rstrip() + "\n")


def _parse_bug_issues_arg(raw: str) -> list[int]:
    if not raw.strip():
        return []
    parsed: object = json.loads(raw)
    if not isinstance(parsed, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) for item in parsed
    ):
        raise ValueError("--bug-issues must be a JSON list of integers")
    return list(parsed)


def _report_verdict(verdict: RedGreenVerdict, summary: Path | None) -> int:
    line = f"Bugfix red->green ({verdict.classification}): {verdict.summary}"
    if not verdict.passed:
        line = f"{line} {RECOVERY_HINT}"
    print(line if verdict.passed else f"::error::{line}")
    _append_summary(summary, line)
    return 0 if verdict.passed else 1


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    classify_cmd = subparsers.add_parser("classify")
    classify_cmd.add_argument("--event", type=Path, required=True)
    classify_cmd.add_argument("--repository", required=True)
    classify_cmd.add_argument("--output", type=Path)
    classify_cmd.add_argument("--summary", type=Path)
    classify_cmd.add_argument("--expect-policy")
    classify_cmd.add_argument("--queue", action="store_true")

    preflight_cmd = subparsers.add_parser("preflight")
    preflight_cmd.add_argument("--bug-issues", required=True)
    preflight_cmd.add_argument("--base", required=True)
    preflight_cmd.add_argument("--head", required=True)
    preflight_cmd.add_argument("--repo", type=Path, default=Path.cwd())
    preflight_cmd.add_argument("--summary", type=Path)

    verify_cmd = subparsers.add_parser("verify")
    verify_cmd.add_argument("--base", required=True)
    verify_cmd.add_argument("--head", required=True)
    verify_cmd.add_argument("--repo", type=Path, default=Path.cwd())
    verify_cmd.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    verify_cmd.add_argument("--bug-issues", default="[]")
    verify_cmd.add_argument("--summary", type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "classify":
            decision = (
                check_queued_bugfix(args.event, args.repository)
                if args.queue
                else live_decision(args.event, args.repository)
            )
            if decision.error:
                raise ValueError(decision.error)
            fingerprint = decision.fingerprint()
            if args.expect_policy is not None and args.expect_policy != fingerprint:
                raise ValueError(
                    "Live bugfix policy changed during this run. Re-run all checks."
                )
            _write_outputs(
                args.output,
                {
                    "fingerprint": fingerprint,
                    "required": str(decision.required).lower(),
                    "status": decision.status,
                    "bug_issues": json.dumps(list(decision.bug_issues)),
                },
            )
            if decision.status == "exempt":
                _append_summary(
                    args.summary,
                    f"Bugfix red->green: exempt for {issues_phrase(decision.bug_issues)} "
                    f"(`{EXEMPT_LABEL}`): {decision.reason}",
                )
            elif decision.required:
                _append_summary(
                    args.summary,
                    f"Bugfix red->green: applies to {issues_phrase(decision.bug_issues)} "
                    f"(status={decision.status}).",
                )
            print(
                f"bugfix_red_green={str(decision.required).lower()} "
                f"status={decision.status} bug_issues={list(decision.bug_issues)}"
            )
            return 0

        if args.command == "preflight":
            bug_issues = _parse_bug_issues_arg(args.bug_issues)
            if not bug_issues:
                raise ValueError(
                    "Bugfix preflight requires the bug issue(s) from routing"
                )
            repo = args.repo.resolve()
            head_sha = resolve_commit(repo, args.head)
            parent_sha = resolve_merge_base(repo, args.base, head_sha)
            plan = _OverlayPlan()
            _entries, targets, failure = plan_changed_tests(
                repo, parent_sha, head_sha, repo, bug_issues, plan
            )
            for note in plan.notes:
                print(note)
            go_targets = select_go_test_files(
                changed_go_entries(repo, parent_sha, head_sha)
            )
            tool_targets = select_tool_test_files(
                changed_tool_entries(repo, parent_sha, head_sha)
            )
            if failure is not None and not go_targets and not tool_targets:
                return _report_verdict(failure, args.summary)
            # Keep the preflight CLI usable with workflows on either side of rollout.
            if output := os.environ.get("GITHUB_OUTPUT"):
                _write_outputs(
                    Path(output),
                    {
                        "python": str(
                            bool(tool_targets)
                            or any(path.startswith("tests/") for path in targets)
                        ).lower(),
                        "gui": str(
                            any(is_gui_test_file(path) for path in targets)
                        ).lower(),
                        "app": str(
                            any(is_app_test_file(path) for path in targets)
                        ).lower(),
                        "browser": str(
                            any(path.endswith(".browser.mjs") for path in targets)
                        ).lower(),
                        "go": str(bool(go_targets)).lower(),
                    },
                )
            targets = [*targets, *go_targets, *tool_targets]
            print(f"Selected {len(targets)} changed test target(s):")
            for target in targets:
                print(f"  - {target}")
            return 0

        bug_issues = _parse_bug_issues_arg(args.bug_issues)
        verdict = verify_red_green(
            repo=args.repo.resolve(),
            base=args.base,
            head=args.head,
            timeout=args.timeout,
            bug_issues=bug_issues,
        )
        return _report_verdict(verdict, args.summary)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"::error::Bugfix red->green check error: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    import signal

    def interrupted(signum: int, frame: object) -> None:
        raise KeyboardInterrupt(f"Received signal {signum}")

    previous = {}
    try:
        for name in ("SIGTERM", "SIGHUP"):
            sig = getattr(signal, name, None)
            if sig is not None and signal.getsignal(sig) != signal.SIG_IGN:
                previous[sig] = signal.signal(sig, interrupted)
        return _main(argv)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(main())
