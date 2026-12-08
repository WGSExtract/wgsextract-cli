"""Reject repository paths that bypass their intended CI or scratch location."""

from __future__ import annotations

import argparse
import ast
import subprocess
from pathlib import PurePosixPath

CI_TEST_REGISTRY = "scripts/ci_select_tests.py"

# These pre-existing modules use other lanes intentionally. New CI policy tests
# use CI_TESTS; workflow-specific path filters may still select these modules.
_OTHER_LANE_TESTS = frozenset(
    {
        "tests/test_ci_failure_regressions.py",
        "tests/test_ci_failures.py",
        "tests/test_ci_issue_endorsement.py",
        "tests/test_ci_ledger.py",
        "tests/test_ci_lost_upstream.py",
        "tests/test_ci_main_observer.py",
        "tests/test_ci_test_cache.py",
        "tests/test_ci_windows_evidence.py",
    }
)


def violations(paths: list[str], ci_tests: tuple[str, ...]) -> list[str]:
    problems = []
    for path in sorted(set(paths)):
        file = PurePosixPath(path)
        if (
            file.parent == PurePosixPath("tests")
            and file.match("test_ci_*.py")
            and path not in ci_tests
            and path not in _OTHER_LANE_TESTS
        ):
            problems.append(
                f"{path}: register in CI_TESTS (scripts/ci_select_tests.py)"
            )
        if file.parts and file.parts[0] in {"out", "tmp", "scratch"}:
            problems.append(f"{path}: keep local outputs and scratch files untracked")
        if file.parent == PurePosixPath("."):
            if file.suffix in {".log", ".stdout", ".stderr"}:
                problems.append(f"{path}: put local run outputs under out/ or tmp/")
            if file.name.startswith(("scratch_", "scratch-")):
                problems.append(f"{path}: put scratch files under scratch/")
    return problems


class _StringConstants(ast.NodeTransformer):
    def __init__(self, constants: dict[str, str]) -> None:
        self.constants = constants

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.constants:
            return ast.copy_location(ast.Constant(self.constants[node.id]), node)
        return node


def literal_ci_tests(source: str) -> tuple[str, ...] | None:
    """Read CI_TESTS from registry source as data, or None if it isn't a literal.

    Earlier module-level string constants (such as SITE_SOURCE_TEST) are
    substituted; anything else that needs evaluation fails closed.
    """
    try:
        module = ast.parse(source)
    except SyntaxError:
        return None
    stores = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.Name)
        and node.id == "CI_TESTS"
        and isinstance(node.ctx, ast.Store)
    ]
    if len(stores) != 1:
        return None
    constants: dict[str, str] = {}
    registry: ast.expr | None = None
    for statement in module.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AugAssign | ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        names = {
            node.id
            for target in targets
            for node in ast.walk(target)
            if isinstance(node, ast.Name)
        }
        if "CI_TESTS" in names:
            if not isinstance(statement, ast.Assign) or len(targets) != 1:
                return None
            registry = _StringConstants(dict(constants)).visit(statement.value)
        elif (
            isinstance(statement, ast.Assign)
            and all(isinstance(target, ast.Name) for target in targets)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            constants.update(dict.fromkeys(names, statement.value.value))
        else:
            for name in names:
                constants.pop(name, None)
    if registry is None:
        return None
    try:
        tests = ast.literal_eval(registry)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    if not isinstance(tests, tuple | list) or not all(
        isinstance(test, str) for test in tests
    ):
        return None
    return tuple(tests)


def head_ci_tests(head: str) -> tuple[str, ...] | None:
    """Read the head commit's CI_TESTS without importing or running head code."""
    result = subprocess.run(
        ["git", "show", f"{head}:{CI_TEST_REGISTRY}"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        source = result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return literal_ci_tests(source)


def main() -> None:
    from scripts.ci_select_tests import CI_TESTS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if problems := violations(args.paths, CI_TESTS):
        parser.exit(1, "\n".join(problems) + "\n")


if __name__ == "__main__":
    main()
