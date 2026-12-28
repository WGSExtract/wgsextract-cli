"""Copy-on-use Git histories for the bugfix replay tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from tests.vep_pgs_helpers import atomic_fixture_cache

_GIT_CONFIG = (
    "git",
    "-c",
    "user.name=CI Test",
    "-c",
    "user.email=ci@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=.git/no-hooks",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
)


def write_files(repo: Path, files: Mapping[str, str | None]) -> None:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")


def commit(repo: Path, message: str) -> str:
    subprocess.run([*_GIT_CONFIG, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*_GIT_CONFIG, "commit", "-qm", message], cwd=repo, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, encoding="utf-8"
    ).strip()


def copy_fixture_repo(
    cache_dir: Path,
    destination: Path,
    base_files: Mapping[str, str],
    *,
    head_files: Mapping[str, str | None] | None = None,
) -> tuple[Path, str, str]:
    """Copy a committed fixture so index, refs and worktrees stay private to the test."""
    key = json.dumps(
        [dict(base_files), None if head_files is None else dict(head_files)],
        sort_keys=True,
    ).encode()

    def build(staging: Path) -> None:
        repo = staging / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "--template="], cwd=repo, check=True)
        write_files(repo, base_files)
        base = commit(repo, "fixture base")
        head = base
        if head_files is not None:
            write_files(repo, head_files)
            head = commit(repo, "fixture head")
        (staging / "commits").write_text(f"{base}\n{head}\n", encoding="utf-8")

    template = atomic_fixture_cache(
        cache_dir,
        key,
        source_files=(Path(__file__),),
        tools=(),
        names=("repo", "commits"),
        build=build,
    )
    base, head = (template / "commits").read_text(encoding="utf-8").splitlines()
    shutil.copytree(template / "repo", destination)
    return destination, base, head
