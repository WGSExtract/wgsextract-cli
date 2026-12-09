"""Reject repository paths that bypass their intended CI or scratch location."""

from __future__ import annotations

import argparse
import subprocess
from collections.abc import Collection
from pathlib import PurePosixPath

from scripts.ci_test_markers import has_test_marker

# These pre-existing modules use other lanes intentionally. New CI policy tests
# use a CI_POLICY marker; workflow-specific path filters may still select these modules.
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


def violations(paths: list[str], ci_tests: Collection[str]) -> list[str]:
    problems = []
    for path in sorted(set(paths)):
        file = PurePosixPath(path)
        if (
            file.parent == PurePosixPath("tests")
            and file.match("test_ci_*.py")
            and path not in ci_tests
            and path not in _OTHER_LANE_TESTS
        ):
            problems.append(f"{path}: declare CI_POLICY = True at module level")
        if file.parts and file.parts[0] in {"out", "tmp", "scratch"}:
            problems.append(f"{path}: keep local outputs and scratch files untracked")
        if file.parent == PurePosixPath("."):
            if file.suffix in {".log", ".stdout", ".stderr"}:
                problems.append(f"{path}: put local run outputs under out/ or tmp/")
            if file.name.startswith(("scratch_", "scratch-")):
                problems.append(f"{path}: put scratch files under scratch/")
    return problems


def git_ci_policy_tests(ref: str, paths: Collection[str]) -> frozenset[str]:
    """Read only changed test blobs from Git, never import PR code."""
    marked = set()
    for path in paths:
        file = PurePosixPath(path)
        if not file.is_relative_to("tests") or file.suffix != ".py":
            continue
        result = subprocess.run(
            ["git", "show", f"{ref}:{path}"], capture_output=True, check=False
        )
        if result.returncode == 0 and has_test_marker(result.stdout, "CI_POLICY"):
            marked.add(path)
    return frozenset(marked)


def main() -> None:
    from scripts.ci_select_tests import ci_policy_tests

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if problems := violations(args.paths, ci_policy_tests()):
        parser.exit(1, "\n".join(problems) + "\n")


if __name__ == "__main__":
    main()
