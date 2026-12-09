from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

CI_POLICY = True

HOOK = Path(__file__).resolve().parents[1] / "scripts/check_main_checkout.py"


def test_post_checkout_warns_only_on_primary_branch_checkouts(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    linked = tmp_path / "linked"

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=primary, check=True, capture_output=True)

    def after_checkout(root: Path, checkout_type: str = "1") -> tuple[int, str]:
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            cwd=root,
            env={**os.environ, "PRE_COMMIT_CHECKOUT_TYPE": checkout_type},
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode, result.stderr

    git("init", "--initial-branch=main", "--template=")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    assert after_checkout(primary) == (0, "")

    git("worktree", "add", "-b", "topic", str(linked))
    assert after_checkout(linked) == (0, "")

    git("switch", "-c", "other")
    code, warning = after_checkout(primary)
    assert code == 1
    assert "now on other, not main" in warning
    assert "git switch main" in warning
    assert after_checkout(primary, "0") == (0, "")

    git("switch", "--detach")
    code, warning = after_checkout(primary)
    assert code == 1
    assert "detached HEAD" in warning

    git("switch", "main")
    assert after_checkout(primary) == (0, "")
