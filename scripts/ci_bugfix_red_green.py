#!/usr/bin/env python3
"""Require bug-closing PRs to include a test that fails on the merge-base and passes on head."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_bugfix_policy import (  # noqa: E402
    EXEMPT_LABEL,
    issues_phrase,
    live_decision,
)
from scripts.ci_select_tests import select_tests  # noqa: E402
from scripts.ci_test_dependencies import is_test_filename  # noqa: E402
from scripts.maintainer_git import git_bytes, git_text  # noqa: E402

MAX_TARGETS = 50
MAX_HELPER_MODULES = 5
DEFAULT_TIMEOUT_SECONDS = 120.0
OID_RE = re.compile(r"^[0-9a-f]{40}$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

VerdictClass = Literal[
    "red-green",
    "red-green-collection",
    "green-green",
    "head-failed",
    "no-head-passes",
    "no-tests",
    "parent-timeout",
]


@dataclass(frozen=True)
class TestRunResult:
    passed: frozenset[tuple[str, str]]
    failed: frozenset[tuple[str, str]]
    skipped: frozenset[tuple[str, str]]
    collection_errors: tuple[tuple[str, str, str], ...]
    exit_code: int
    timed_out: bool
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class RedGreenVerdict:
    passed: bool
    classification: VerdictClass
    summary: str
    targets: tuple[str, ...] = ()
    red_tests: tuple[str, ...] = ()
    collection_errors: tuple[str, ...] = ()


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


def changed_tests_entries(
    repo: Path, parent_sha: str, head_sha: str
) -> list[tuple[str, str]]:
    """Return `(status, posix_path)` entries changed under `tests/`."""
    raw = git_bytes(
        "diff",
        "--name-status",
        "--no-renames",
        "-z",
        parent_sha,
        head_sha,
        "--",
        "tests",
        cwd=repo,
    )
    if not raw:
        return []
    fields = raw.decode("utf-8").rstrip("\0").split("\0")
    entries: list[tuple[str, str]] = []
    for status, rel_path in zip(fields[::2], fields[1::2], strict=True):
        parts = PurePosixPath(rel_path).parts
        if not parts or parts[0] != "tests" or ".." in parts:
            raise ValueError(f"Unexpected path outside tests/: {rel_path}")
        entries.append((status, rel_path))
    return entries


def _diff_changed_lines(
    repo: Path, parent_sha: str, head_sha: str, rel_path: str
) -> set[int]:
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
    changed: set[int] = set()
    for line in diff.splitlines():
        match = HUNK_RE.match(line)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count > 0:
            changed.update(range(start, start + count))
        else:
            changed.add(max(start, 1))
            if start > 0:
                changed.add(start + 1)
    return changed


def _node_span(node: ast.stmt) -> set[int]:
    decorators = getattr(node, "decorator_list", ())
    start = min((node.lineno, *(d.lineno for d in decorators)))
    end = node.end_lineno or node.lineno
    return set(range(start, end + 1))


def touched_nodes_in_module(
    rel_path: str, source: str, changed_lines: set[int] | None
) -> list[str]:
    """Map changed line numbers in a pytest module to targeted node IDs."""
    if changed_lines is None:
        return [rel_path]
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [rel_path]
    selected: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_") and (_node_span(node) & changed_lines):
                selected.append(f"{rel_path}::{node.name}")
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            class_span = _node_span(node)
            if not (class_span & changed_lines):
                continue
            method_lines: set[int] = set()
            touched_methods: list[str] = []
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    span = _node_span(item)
                    method_lines.update(span)
                    if span & changed_lines:
                        touched_methods.append(f"{rel_path}::{node.name}::{item.name}")
            if (class_span - method_lines) & changed_lines:
                selected.append(f"{rel_path}::{node.name}")
            else:
                selected.extend(touched_methods)
    if selected:
        return list(dict.fromkeys(selected))
    return [rel_path]


def select_changed_test_targets(
    repo: Path,
    parent_sha: str,
    head_sha: str,
    head_tree: Path,
    entries: Sequence[tuple[str, str]],
) -> list[str]:
    """Select changed pytest files/functions between `parent_sha` and `head_sha`."""
    targets: list[str] = []
    helper_paths: list[str] = []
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
                lines = _diff_changed_lines(repo, parent_sha, head_sha, rel_path)
                targets.extend(touched_nodes_in_module(rel_path, source, lines))
        else:
            helper_paths.append(rel_path)
    if not targets and helper_paths:
        inferred = select_tests(helper_paths, repository=head_tree, known_only=True)
        if isinstance(inferred, list) and 0 < len(inferred) <= MAX_HELPER_MODULES:
            targets = [
                module
                for module in inferred
                if (head_tree / module).is_file()
                and is_test_filename(PurePosixPath(module).name)
            ]
    return list(dict.fromkeys(targets))[:MAX_TARGETS]


def overlay_test_changes(
    repo: Path,
    parent_tree: Path,
    head_sha: str,
    entries: Sequence[tuple[str, str]],
) -> None:
    """Copy head's `tests/` additions, modifications and deletions onto `parent_tree`."""
    for status, rel_path in entries:
        parts = PurePosixPath(rel_path).parts
        if not parts or parts[0] != "tests" or ".." in parts:
            raise ValueError(f"Refusing to overlay path outside tests/: {rel_path}")
        dest = parent_tree / Path(*parts)
        if status == "D":
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        mode = git_text("ls-tree", head_sha, "--", rel_path, cwd=repo).split(" ", 1)[0]
        blob = git_bytes("show", f"{head_sha}:{rel_path}", cwd=repo)
        if mode == "120000":
            dest.symlink_to(blob.decode("utf-8"))
        else:
            dest.write_bytes(blob)
            if mode == "100755":
                dest.chmod(0o755)


@contextmanager
def detached_worktree(repo: Path, commit: str, directory: Path) -> Iterator[Path]:
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(directory), commit],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    try:
        yield directory
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(directory)],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )


def parse_junit(
    junit_path: Path,
) -> tuple[
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
    tuple[tuple[str, str, str], ...],
]:
    if not junit_path.is_file():
        return frozenset(), frozenset(), frozenset(), ()
    root = ET.parse(junit_path).getroot()
    passed: set[tuple[str, str]] = set()
    failed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    collection_errors: list[tuple[str, str, str]] = []
    for case in root.iter("testcase"):
        classname = case.attrib.get("classname", "")
        name = case.attrib.get("name", "")
        key = (classname, name)
        error = case.find("error")
        failure = case.find("failure")
        skip = case.find("skipped")
        if error is not None:
            message = error.attrib.get("message", "") or (error.text or "")
            if classname == "" or "collection" in message.casefold():
                collection_errors.append((classname, name, message.strip()))
            else:
                failed.add(key)
        elif failure is not None:
            failed.add(key)
        elif skip is not None:
            skipped.add(key)
        else:
            passed.add(key)
    return (
        frozenset(passed),
        frozenset(failed),
        frozenset(skipped),
        tuple(collection_errors),
    )


def run_pytest(
    tree: Path,
    targets: Sequence[str],
    *,
    junit_path: Path,
    basetemp: Path,
    python_executable: str = sys.executable,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    extra_args: Sequence[str] = (),
) -> TestRunResult:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        (str(tree / "src"), str(tree), str(tree / "tests"))
    )
    command = [
        python_executable,
        "-m",
        "pytest",
        "-q",
        "--no-header",
        f"--rootdir={tree}",
        f"--basetemp={basetemp}",
        f"--junitxml={junit_path}",
        *extra_args,
        *targets,
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
        exit_code = completed.returncode
        timed_out = False
        stdout = completed.stdout
        stderr = completed.stderr
    except subprocess.TimeoutExpired as exc:
        exit_code = -1
        timed_out = True
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
    passed, failed, skipped, collection_errors = parse_junit(junit_path)
    return TestRunResult(
        passed=passed,
        failed=failed,
        skipped=skipped,
        collection_errors=collection_errors,
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
    )


def _format_case(case: tuple[str, str]) -> str:
    classname, name = case
    return f"{classname}::{name}" if classname else name


def evaluate_red_green(
    head_run: TestRunResult,
    parent_run: TestRunResult | None,
    *,
    targets: Sequence[str],
    parent_sha: str,
    bug_issues: Sequence[int] = (),
) -> RedGreenVerdict:
    target_tuple = tuple(targets)
    if head_run.timed_out:
        return RedGreenVerdict(
            passed=False,
            classification="head-failed",
            summary="Changed tests timed out on HEAD.",
            targets=target_tuple,
        )
    if (
        head_run.collection_errors
        or head_run.failed
        or head_run.exit_code not in (0, 5)
    ):
        return RedGreenVerdict(
            passed=False,
            classification="head-failed",
            summary=(
                "Changed tests did not pass cleanly on HEAD "
                f"(exit {head_run.exit_code}, failed={len(head_run.failed)}, "
                f"collection_errors={len(head_run.collection_errors)})."
            ),
            targets=target_tuple,
        )
    if not head_run.passed:
        return RedGreenVerdict(
            passed=False,
            classification="no-head-passes",
            summary=(
                f"PR closes {issues_phrase(bug_issues)}, but no changed test "
                "ran and passed on HEAD (all skipped or uncollected). Add a "
                "runnable regression test or apply the "
                f"'{EXEMPT_LABEL}' label with a 'No-regression-test: <reason>' "
                "line in the PR body."
            ),
            targets=target_tuple,
        )
    assert parent_run is not None
    red_cases = sorted(head_run.passed & parent_run.failed)
    if red_cases:
        formatted = tuple(_format_case(case) for case in red_cases)
        return RedGreenVerdict(
            passed=True,
            classification="red-green",
            summary=(
                f"Red->green verified against merge-base {parent_sha[:12]}: "
                f"{len(formatted)} test(s) failed on merge-base and passed on HEAD "
                f"({', '.join(formatted[:5])})."
            ),
            targets=target_tuple,
            red_tests=formatted,
        )
    if parent_run.collection_errors:
        errors = tuple(
            f"{name}: {msg.splitlines()[0]}" if msg else name
            for _, name, msg in parent_run.collection_errors
        )
        return RedGreenVerdict(
            passed=True,
            classification="red-green-collection",
            summary=(
                f"Red->green verified via collection/import error on merge-base "
                f"{parent_sha[:12]} while {len(head_run.passed)} test(s) passed "
                f"on HEAD ({'; '.join(errors[:3])})."
            ),
            targets=target_tuple,
            collection_errors=errors,
        )
    if parent_run.timed_out:
        return RedGreenVerdict(
            passed=False,
            classification="parent-timeout",
            summary=(
                f"Changed tests timed out on merge-base {parent_sha[:12]} "
                "before any failure was recorded."
            ),
            targets=target_tuple,
        )
    return RedGreenVerdict(
        passed=False,
        classification="green-green",
        summary=(
            f"PR closes {issues_phrase(bug_issues)}, but all "
            f"{len(head_run.passed)} changed test(s) that passed on HEAD also "
            f"passed on merge-base {parent_sha[:12]}. Add or strengthen a test "
            "that reproduces the bug on the merge-base, or apply the "
            f"'{EXEMPT_LABEL}' label with a 'No-regression-test: <reason>' "
            "line in the PR body."
        ),
        targets=target_tuple,
    )


def _is_clean_head(repo: Path, head_sha: str) -> bool:
    try:
        current = resolve_commit(repo, "HEAD")
    except (subprocess.CalledProcessError, ValueError):
        return False
    return (
        current == head_sha and not git_text("status", "--porcelain", cwd=repo).strip()
    )


def verify_red_green(
    *,
    repo: Path,
    base: str,
    head: str,
    python_executable: str = sys.executable,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    bug_issues: Sequence[int] = (),
) -> RedGreenVerdict:
    """Verify at least one changed test fails on merge-base and passes on head."""
    head_sha = resolve_commit(repo, head)
    parent_sha = resolve_merge_base(repo, base, head_sha)
    entries = changed_tests_entries(repo, parent_sha, head_sha)
    with tempfile.TemporaryDirectory(prefix="bugfix-red-green-") as tmp_name:
        tmp = Path(tmp_name)
        if _is_clean_head(repo, head_sha):
            return _run_verification_with_head(
                repo=repo,
                head_tree=repo,
                parent_sha=parent_sha,
                head_sha=head_sha,
                entries=entries,
                tmp=tmp,
                python_executable=python_executable,
                timeout=timeout,
                bug_issues=bug_issues,
            )
        with detached_worktree(repo, head_sha, tmp / "head") as head_tree:
            return _run_verification_with_head(
                repo=repo,
                head_tree=head_tree,
                parent_sha=parent_sha,
                head_sha=head_sha,
                entries=entries,
                tmp=tmp,
                python_executable=python_executable,
                timeout=timeout,
                bug_issues=bug_issues,
            )


def _run_verification_with_head(
    *,
    repo: Path,
    head_tree: Path,
    parent_sha: str,
    head_sha: str,
    entries: Sequence[tuple[str, str]],
    tmp: Path,
    python_executable: str,
    timeout: float,
    bug_issues: Sequence[int],
) -> RedGreenVerdict:
    targets = select_changed_test_targets(
        repo, parent_sha, head_sha, head_tree, entries
    )
    if not targets:
        return RedGreenVerdict(
            passed=False,
            classification="no-tests",
            summary=(
                f"PR closes {issues_phrase(bug_issues)} without adding or "
                "changing any Python test under tests/. Add a regression test "
                "that fails on the merge-base and passes on HEAD, or apply the "
                f"'{EXEMPT_LABEL}' label with a 'No-regression-test: <reason>' "
                "line in the PR body."
            ),
        )
    head_run = run_pytest(
        head_tree,
        targets,
        junit_path=tmp / "head.xml",
        basetemp=tmp / "head-tmp",
        python_executable=python_executable,
        timeout=timeout,
    )
    if (
        head_run.timed_out
        or head_run.collection_errors
        or head_run.failed
        or head_run.exit_code not in (0, 5)
        or not head_run.passed
    ):
        return evaluate_red_green(
            head_run,
            None,
            targets=targets,
            parent_sha=parent_sha,
            bug_issues=bug_issues,
        )
    with detached_worktree(repo, parent_sha, tmp / "parent") as parent_tree:
        overlay_test_changes(repo, parent_tree, head_sha, entries)
        parent_extra = ("--maxfail=1",) if not head_run.skipped else ()
        parent_run = run_pytest(
            parent_tree,
            targets,
            junit_path=tmp / "parent.xml",
            basetemp=tmp / "parent-tmp",
            python_executable=python_executable,
            timeout=timeout,
            extra_args=parent_extra,
        )
    return evaluate_red_green(
        head_run,
        parent_run,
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    classify_cmd = subparsers.add_parser("classify")
    classify_cmd.add_argument("--event", type=Path, required=True)
    classify_cmd.add_argument("--repository", required=True)
    classify_cmd.add_argument("--output", type=Path)
    classify_cmd.add_argument("--summary", type=Path)

    preflight_cmd = subparsers.add_parser("preflight")
    preflight_cmd.add_argument("--event", type=Path, required=True)
    preflight_cmd.add_argument("--repository", required=True)
    preflight_cmd.add_argument("--base", required=True)
    preflight_cmd.add_argument("--head", required=True)
    preflight_cmd.add_argument("--repo", type=Path, default=Path.cwd())
    preflight_cmd.add_argument("--output", type=Path)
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
            decision = live_decision(args.event, args.repository)
            _write_outputs(
                args.output,
                {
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
                    f"Bugfix red->green: required for {issues_phrase(decision.bug_issues)} "
                    f"(status={decision.status}).",
                )
            print(
                f"bugfix_red_green={str(decision.required).lower()} "
                f"status={decision.status} bug_issues={list(decision.bug_issues)}"
            )
            return 0

        if args.command == "preflight":
            decision = live_decision(args.event, args.repository)
            if decision.status in {"skip-draft", "not-applicable", "exempt"}:
                _write_outputs(
                    args.output,
                    {
                        "run_tests": "false",
                        "bug_issues": json.dumps(list(decision.bug_issues)),
                    },
                )
                note = (
                    f"Bugfix red->green: exempt ({decision.reason})"
                    if decision.status == "exempt"
                    else f"Bugfix red->green: skipped ({decision.status})"
                )
                print(note)
                _append_summary(args.summary, note)
                return 0
            if decision.status == "error-missing-reason":
                message = decision.error or "Missing no-regression-test reason."
                print(f"::error::{message}")
                _append_summary(args.summary, f"Bugfix red->green failed: {message}")
                return 1
            repo = args.repo.resolve()
            head_sha = resolve_commit(repo, args.head)
            parent_sha = resolve_merge_base(repo, args.base, head_sha)
            entries = changed_tests_entries(repo, parent_sha, head_sha)
            targets = select_changed_test_targets(
                repo, parent_sha, head_sha, repo, entries
            )
            if not targets:
                message = (
                    f"PR closes {issues_phrase(decision.bug_issues)} without "
                    "adding or changing any Python test under tests/. Add a "
                    "regression test that fails on the merge-base and passes on "
                    f"HEAD, or apply the '{EXEMPT_LABEL}' label with a "
                    "'No-regression-test: <reason>' line in the PR body."
                )
                print(f"::error::{message}")
                _append_summary(args.summary, f"Bugfix red->green failed: {message}")
                return 1
            _write_outputs(
                args.output,
                {
                    "run_tests": "true",
                    "bug_issues": json.dumps(list(decision.bug_issues)),
                },
            )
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
        prefix = "" if verdict.passed else "::error::"
        print(f"{prefix}{verdict.summary}")
        _append_summary(args.summary, verdict.summary)
        return 0 if verdict.passed else 1
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"::error::Bugfix red->green check error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
