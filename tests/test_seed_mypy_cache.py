"""New worktrees reuse a sibling's mypy cache without trusting stale entries."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.seed_mypy_cache import seed

pytest.importorskip("mypy")

CONFIG = '[tool.mypy]\nstrict = true\nfiles = ["value.py", "reader.py"]\n'
PLATFORM = "linux"


def _git(root: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(
        ["git", *identity, "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _mypy(root: Path, *options: str) -> tuple[int, str]:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--platform",
            PLATFORM,
            "--cache-dir",
            f".mypy_cache/{PLATFORM}",
            "-v",
            *options,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr


@pytest.fixture
def worktrees(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, Path]:
    """A checked main checkout and a linked worktree without a cache."""
    main = tmp_path / "main"
    main.mkdir()
    for name, text in {
        "pyproject.toml": CONFIG,
        "value.py": "VALUE: int = 10\n",
        "reader.py": "from value import VALUE\n\nTOTAL: int = VALUE\n",
    }.items():
        (main / name).write_text(text, encoding="utf-8")
    _git(main, "init", "-q")
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "base")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", str(linked))
    options = (
        request.getfixturevalue("options") if "options" in request.fixturenames else ()
    )
    code, output = _mypy(main, *options)
    assert code == 0, output
    return main, linked


@pytest.mark.parametrize("options", [(), ("--no-fixed-format-cache",)])
def test_3112_seeded_cache_is_reused_but_never_hides_an_edit(
    worktrees: tuple[Path, Path], options: tuple[str, ...]
) -> None:
    main, linked = worktrees
    # An edit that mypy's size and modification-time shortcut can't see.
    (linked / "value.py").write_text("VALUE: str = ''\n", encoding="utf-8")
    before = (main / "value.py").stat()
    os.utime(linked / "value.py", ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (linked / "value.py").stat().st_size == before.st_size
    shutil.copytree(main / ".mypy_cache", linked / ".mypy_cache")
    assert _mypy(linked, *options)[0] == 0, "a plain copy no longer hides the edit"
    shutil.rmtree(linked / ".mypy_cache")

    assert seed(linked, [PLATFORM]) == main.resolve()
    code, output = _mypy(linked, *options)
    assert code == 1
    assert "reader.py:3: error: Incompatible types in assignment" in output
    assert "Metadata fresh for builtins" in output or (
        "Updating mtime for builtins" in output
    )
    assert _mypy(main, *options)[0] == 0


def test_3112_seeding_keeps_an_existing_cache_and_skips_other_settings(
    worktrees: tuple[Path, Path],
) -> None:
    main, linked = worktrees
    own = linked / ".mypy_cache" / PLATFORM
    own.mkdir(parents=True)
    assert seed(linked, [PLATFORM]) is None
    assert not list(own.iterdir())

    own.rmdir()
    (linked / "pyproject.toml").write_text(
        CONFIG.replace("strict = true", "strict = false"), encoding="utf-8"
    )
    assert seed(linked, [PLATFORM]) is None
    assert not own.exists()


def test_3112_a_damaged_source_cache_leaves_a_cold_check(
    worktrees: tuple[Path, Path],
) -> None:
    main, linked = worktrees
    database = next((main / ".mypy_cache" / PLATFORM).glob("*/*.db"))
    database.write_bytes(b"not a database" * 100)
    assert seed(linked, [PLATFORM]) is None
    assert not list((linked / ".mypy_cache").iterdir())
