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


REGISTRY_MAX_BYTES = 1_000_000


def _bound_names(node: ast.AST) -> set[str]:
    """Names a node binds, or mentions anywhere inside an assignment target."""
    if isinstance(node, ast.Name):
        return set() if isinstance(node.ctx, ast.Load) else {node.id}
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {node.name}
    if isinstance(node, ast.alias):
        return {(node.asname or node.name).split(".")[0]}
    if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
        return {node.name} if node.name else set()
    if isinstance(node, ast.MatchMapping):
        return {node.rest} if node.rest else set()
    if isinstance(node, ast.Global | ast.Nonlocal):
        return set(node.names)
    targets: list[ast.expr]
    if isinstance(node, ast.Assign | ast.Delete):
        targets = node.targets
    elif isinstance(
        node,
        ast.AugAssign
        | ast.AnnAssign
        | ast.For
        | ast.AsyncFor
        | ast.comprehension
        | ast.NamedExpr,
    ):
        targets = [node.target]
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        targets = [node.optional_vars]
    else:
        return set()
    return {
        name.id
        for target in targets
        for name in ast.walk(target)
        if isinstance(name, ast.Name)
    }


def _registry_expression(module: ast.Module) -> ast.expr | None:
    """Return CI_TESTS's value with earlier string constants substituted.

    The only accepted binding is one top-level ``CI_TESTS = ...``. A string
    constant rebound by any other statement is dropped, so it fails closed.
    """
    binders = [node for node in ast.walk(module) if "CI_TESTS" in _bound_names(node)]
    constants: dict[str, str] = {}
    for statement in module.body:
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
            and statement.targets[0].id == "CI_TESTS"
        ):
            target = statement.targets[0]
            if any(node is not statement and node is not target for node in binders):
                return None
            value = _StringConstants(dict(constants)).visit(statement.value)
            return value if isinstance(value, ast.expr) else None
        names = {name for node in ast.walk(statement) for name in _bound_names(node)}
        if (
            isinstance(statement, ast.Assign)
            and all(isinstance(target, ast.Name) for target in statement.targets)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            constants.update(dict.fromkeys(names, statement.value.value))
        else:
            for name in names:
                constants.pop(name, None)
    return None


def literal_ci_tests(source: bytes) -> tuple[str, ...] | None:
    """Read CI_TESTS from registry source as data, or None if it isn't a literal.

    Earlier module-level string constants (such as SITE_SOURCE_TEST) are
    substituted; anything else that needs evaluation fails closed, as does
    source over REGISTRY_MAX_BYTES or not in UTF-8.
    """
    if len(source) > REGISTRY_MAX_BYTES:
        return None
    try:
        registry = _registry_expression(ast.parse(source.decode("utf-8")))
        if registry is None:
            return None
        tests = ast.literal_eval(registry)
    except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError):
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
    return literal_ci_tests(result.stdout)


def main() -> None:
    from scripts.ci_select_tests import CI_TESTS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if problems := violations(args.paths, CI_TESTS):
        parser.exit(1, "\n".join(problems) + "\n")


if __name__ == "__main__":
    main()
