"""Reject repository paths that bypass their intended CI or scratch location."""

from __future__ import annotations

import argparse
from pathlib import PurePosixPath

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


def main() -> None:
    from scripts.ci_select_tests import CI_TESTS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if problems := violations(args.paths, CI_TESTS):
        parser.exit(1, "\n".join(problems) + "\n")


if __name__ == "__main__":
    main()
