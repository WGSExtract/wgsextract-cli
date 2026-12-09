"""Warn after a branch checkout takes the primary worktree off main."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    )


def main_checkout_warning(root: Path) -> str | None:
    dirs = _git(
        root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    )
    dirs.check_returncode()
    git_dir, common_dir = map(Path, dirs.stdout.splitlines())
    if git_dir.resolve() != common_dir.resolve():
        return None
    head = _git(root, "symbolic-ref", "--quiet", "HEAD")
    if head.returncode == 1:
        branch = "detached HEAD"
    else:
        head.check_returncode()
        branch = head.stdout.rstrip("\n").removeprefix("refs/heads/")
    if branch != "main":
        return (
            f"The main checkout is now on {branch}, not main. "
            "The checkout already happened: run `git switch main` here "
            "and use a linked worktree for other branches."
        )
    return None


def main() -> int:
    if os.environ.get("PRE_COMMIT_CHECKOUT_TYPE") == "0":
        return 0
    if warning := main_checkout_warning(Path.cwd()):
        print(warning, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
