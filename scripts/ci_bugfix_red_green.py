#!/usr/bin/env python3
"""Check that a bug-closing PR's changed tests fail on the parent and pass on head.

The parent is the merge-base of `--base` and `--head`; in CI that is the merge
commit's first parent, the current tip of the base branch. Verdict rules live in
`scripts/ci_bugfix_verdict.py`.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from io import StringIO
from pathlib import Path, PurePosixPath

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_bugfix_policy import (  # noqa: E402
    EXEMPT_LABEL,
    issues_phrase,
    live_decision,
)
from scripts.ci_bugfix_verdict import (  # noqa: E402
    PytestRunResult,
    RedGreenVerdict,
    evaluate_red_green,
    no_product_change_verdict,
    no_python_tests_verdict,
    parse_junit,
)
from scripts.ci_select_tests import select_tests  # noqa: E402
from scripts.ci_test_dependencies import is_test_filename  # noqa: E402
from scripts.maintainer_git import git_bytes, git_text  # noqa: E402

MAX_TARGETS = 50
MAX_HELPER_MODULES = 5
DEFAULT_TIMEOUT_SECONDS = 120.0
# Assertion reds in other modules must still run when one module fails to import.
PARENT_PYTEST_ARGS = ("--continue-on-collection-errors",)
OID_RE = re.compile(r"^[0-9a-f]{40}$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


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
        code_lines = _code_lines(source, tree)
    except (SyntaxError, tokenize.TokenError):
        return [rel_path]
    selected: list[str] = []
    for node in tree.body:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            if _node_span(node) & changed_lines:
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
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        elif _node_span(node) & changed_lines & code_lines:
            # A changed helper, fixture, parameter list or other module-level
            # statement can strengthen any test in the module.
            return [rel_path]
    if selected:
        return list(dict.fromkeys(selected))
    return [rel_path]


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


def targets_widened(entries: Sequence[tuple[str, str]], targets: Sequence[str]) -> bool:
    """Return whether a modified test module or a helper consumer runs whole."""
    added = {rel_path for status, rel_path in entries if status == "A"}
    return any("::" not in target and target not in added for target in targets)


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


def run_pytest(
    tree: Path,
    targets: Sequence[str],
    *,
    junit_path: Path,
    basetemp: Path,
    python_executable: str = sys.executable,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    extra_args: Sequence[str] = (),
) -> PytestRunResult:
    # Pytest builds node IDs relative to rootdir, but cwd follows symlinks.
    tree = tree.resolve()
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
    return PytestRunResult(
        passed=passed,
        failed=failed,
        skipped=skipped,
        collection_errors=collection_errors,
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
    )


def _is_clean_head(repo: Path, head_sha: str) -> bool:
    try:
        current = resolve_commit(repo, "HEAD")
    except (subprocess.CalledProcessError, ValueError):
        return False
    return (
        current == head_sha and not git_text("status", "--porcelain", cwd=repo).strip()
    )


def neutral_before_tests(
    repo: Path,
    parent_sha: str,
    head_sha: str,
    head_tree: Path,
    bug_issues: Sequence[int],
) -> tuple[list[tuple[str, str]], list[str], RedGreenVerdict | None]:
    """Return changed `tests/` entries, pytest targets and any neutral verdict."""
    paths = changed_paths(repo, parent_sha, head_sha)
    neutral = no_product_change_verdict(paths)
    if neutral is not None:
        return [], [], neutral
    entries = changed_tests_entries(repo, parent_sha, head_sha)
    targets = select_changed_test_targets(
        repo, parent_sha, head_sha, head_tree, entries
    )
    if not targets:
        return entries, [], no_python_tests_verdict(paths, bug_issues)
    return entries, targets, None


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
    with tempfile.TemporaryDirectory(prefix="bugfix-red-green-") as tmp_name:
        tmp = Path(tmp_name)
        if _is_clean_head(repo, head_sha):
            return _run_verification_with_head(
                repo=repo,
                head_tree=repo,
                parent_sha=parent_sha,
                head_sha=head_sha,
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
    tmp: Path,
    python_executable: str,
    timeout: float,
    bug_issues: Sequence[int],
) -> RedGreenVerdict:
    entries, targets, neutral = neutral_before_tests(
        repo, parent_sha, head_sha, head_tree, bug_issues
    )
    if neutral is not None:
        return neutral
    widened = targets_widened(entries, targets)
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
            widened=widened,
        )
    with detached_worktree(repo, parent_sha, tmp / "parent") as parent_tree:
        overlay_test_changes(repo, parent_tree, head_sha, entries)
        parent_run = run_pytest(
            parent_tree,
            targets,
            junit_path=tmp / "parent.xml",
            basetemp=tmp / "parent-tmp",
            python_executable=python_executable,
            timeout=timeout,
            extra_args=PARENT_PYTEST_ARGS,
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
                    f"Bugfix red->green: applies to {issues_phrase(decision.bug_issues)} "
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
            _entries, targets, neutral = neutral_before_tests(
                repo, parent_sha, head_sha, repo, decision.bug_issues
            )
            if neutral is not None:
                _write_outputs(
                    args.output,
                    {
                        "run_tests": "false",
                        "bug_issues": json.dumps(list(decision.bug_issues)),
                    },
                )
                note = (
                    f"Bugfix red->green ({neutral.classification}): {neutral.summary}"
                )
                print(note)
                _append_summary(args.summary, note)
                return 0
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
        line = f"Bugfix red->green ({verdict.classification}): {verdict.summary}"
        print(f"{prefix}{line}")
        _append_summary(args.summary, line)
        return 0 if verdict.passed else 1
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"::error::Bugfix red->green check error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
