"""The PR router rejects local artifacts and CI tests that miss their lane."""

import subprocess
from pathlib import Path

import pytest

from tests.ci_routing_helpers import run_router
from tests.test_ci_changes import empty_routing_checkout as empty_routing_checkout


@pytest.mark.parametrize(
    ("path", "diagnostic"),
    [
        ("scratch_trial.py", "under scratch/"),
        ("capture.stdout", "under out/ or tmp/"),
        ("out/fixture.json", "untracked"),
        ("tests/test_ci_missing_policy.py", "register in CI_TESTS"),
    ],
)
def test_2068_pr_router_refuses_misplaced_new_files_but_allows_removal(
    empty_routing_checkout: Path,
    capfd: pytest.CaptureFixture[str],
    path: str,
    diagnostic: str,
) -> None:
    root = empty_routing_checkout
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", path], cwd=root, check=True)
    commit = [
        "git",
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
    ]
    subprocess.run([*commit, "add fixture"], cwd=root, check=True)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_router(root, "HEAD^")
    assert error.value.returncode == 1
    stderr = capfd.readouterr().err
    assert f"{path}:" in stderr
    assert diagnostic in stderr
    subprocess.run(["git", "rm", "--", path], cwd=root, check=True)
    subprocess.run([*commit, "remove fixture"], cwd=root, check=True)
    assert "routed=true" in run_router(root, "HEAD^").splitlines()
