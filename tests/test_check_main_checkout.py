from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_main_checkout

CI_POLICY = True

HOOK = Path(__file__).resolve().parents[1] / "scripts/check_main_checkout.py"


def test_post_checkout_warns_only_on_primary_branch_checkouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    linked = tmp_path / "linked"
    config = tmp_path / "gitconfig"
    config.touch()
    base_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env = {**base_env, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=primary, env=env, check=True, capture_output=True
        )

    def after_checkout(
        root: Path, checkout_type: str = "1", *, via_subprocess: bool = False
    ) -> tuple[int, str]:
        if via_subprocess:
            result = subprocess.run(
                [sys.executable, str(HOOK)],
                cwd=root,
                env={**env, "PRE_COMMIT_CHECKOUT_TYPE": checkout_type},
                capture_output=True,
                text=True,
                check=False,
            )
            return result.returncode, result.stderr
        with monkeypatch.context() as scoped:
            scoped.chdir(root)
            scoped.setenv("PRE_COMMIT_CHECKOUT_TYPE", checkout_type)
            capsys.readouterr()
            code = check_main_checkout.main()
            return code, capsys.readouterr().err

    git("init", "--initial-branch=main", "--template=")
    git("config", "--local", "user.name", "Test")
    git("config", "--local", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-m", "base")
    git("commit", "--allow-empty", "-m", "tip")
    git("switch", "-c", "other")
    assert after_checkout(primary) == (0, "")
    git("config", "--global", "wgsextract.mainCheckoutGuard", "true")
    assert after_checkout(primary) == (0, "")
    git("config", "--local", "wgsextract.mainCheckoutGuard", "true")

    git("worktree", "add", "-b", "topic", str(linked))
    assert after_checkout(linked) == (0, "")

    code, warning = after_checkout(primary, via_subprocess=True)
    assert code == 0
    assert "now on other, not main" in warning
    assert "git switch main" in warning
    assert after_checkout(primary, "0") == (0, "")

    git("switch", "--detach")
    code, warning = after_checkout(primary)
    assert code == 0
    assert "detached HEAD" in warning

    for name in ("rebase-merge", "rebase-apply", "BISECT_LOG"):
        marker = primary / ".git" / name
        if name == "BISECT_LOG":
            marker.touch()
            assert after_checkout(primary) == (0, "")
            marker.unlink()
        else:
            marker.mkdir()
            assert after_checkout(primary) == (0, "")
            marker.rmdir()

    git(
        "update-ref",
        "--no-deref",
        "-m",
        "rebase (start): checkout main",
        "HEAD",
        "HEAD~1",
    )
    assert after_checkout(primary) == (0, "")

    git("switch", "main")
    assert after_checkout(primary) == (0, "")
