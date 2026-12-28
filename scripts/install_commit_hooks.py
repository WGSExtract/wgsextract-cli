"""Install pre-commit launchers shared by all worktrees of this clone."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK_TYPES = ("pre-commit", "commit-msg")


def main() -> None:
    launcher = (ROOT / "scripts/run_commit_hook.sh").read_text(encoding="utf-8")
    # Let pre-commit handle core.hooksPath and migrate existing user hooks.
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pre_commit",
            "install",
            *(arg for hook in HOOK_TYPES for arg in ("--hook-type", hook)),
        ],
        cwd=ROOT,
        check=True,
    )
    hook_dir = ROOT / subprocess.check_output(
        ["git", "rev-parse", "--git-path", "hooks"], cwd=ROOT, text=True
    ).rstrip("\n")
    for hook_type in HOOK_TYPES:
        # Keep the executable mode from pre-commit and use LF on Windows too.
        (hook_dir / hook_type).write_bytes(launcher.encode("utf-8"))


if __name__ == "__main__":
    main()
