"""Exercise cleanup against a disposable repository, never this checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def clean_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "scripts" / "clean_outputs.py",
        repo / "scripts" / "clean_outputs.py",
    )
    # A synthetic name avoids declaring the real source tree as a test input.
    for folder in (
        repo / "out" / "foo",
        repo / "tmp",
        repo / "source-files",
        tmp_path / "x",
    ):
        folder.mkdir(parents=True)
        (folder / "keep.txt").write_text("local edits", encoding="utf-8")
    return repo


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(repo / "scripts" / "clean_outputs.py"), *args],
        cwd=repo.parent,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_preserved(repo: Path) -> None:
    for folder in (
        repo / "out" / "foo",
        repo / "tmp",
        repo / "source-files",
        repo.parent / "x",
    ):
        assert (folder / "keep.txt").read_text(encoding="utf-8") == "local edits"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "target",
    [
        "source-files",
        ".",
        "..",
        "../x",
        os.path.join("out", "..", "source-files"),
        "out/../../x",
        "out-other",
        "missing",
    ],
)
def test_clean_outputs_refuses_non_output_targets_before_any_deletion(
    clean_repo: Path, target: str, dry_run: bool
) -> None:
    args = ["--dry-run"] if dry_run else []
    result = _run(clean_repo, *args, "out/foo", target)
    _assert_preserved(clean_repo)
    assert result.returncode != 0
    assert "refusing" in result.stderr
    assert "out/" in result.stderr and "tmp/" in result.stderr


@pytest.mark.parametrize("target", ["source-files", ".", "../x"])
def test_clean_outputs_refuses_absolute_non_output_targets(
    clean_repo: Path, target: str
) -> None:
    result = _run(clean_repo, "out/foo", str((clean_repo / target).resolve()))
    _assert_preserved(clean_repo)
    assert result.returncode != 0
    assert "refusing" in result.stderr


@pytest.mark.parametrize("target", ["out/link", "out/link/child", "out/link/child/.."])
def test_clean_outputs_refuses_symlink_escape(clean_repo: Path, target: str) -> None:
    (clean_repo / "source-files" / "child").mkdir()
    (clean_repo / "out" / "link").symlink_to(
        clean_repo / "source-files", target_is_directory=True
    )
    result = _run(clean_repo, "tmp", target)
    _assert_preserved(clean_repo)
    assert result.returncode != 0
    assert "refusing" in result.stderr


def test_clean_outputs_does_not_authorize_redirected_output_root(
    clean_repo: Path,
) -> None:
    shutil.rmtree(clean_repo / "out")
    (clean_repo / "out").symlink_to(
        clean_repo / "source-files", target_is_directory=True
    )
    result = _run(clean_repo, "tmp", "out")
    assert (clean_repo / "source-files" / "keep.txt").read_text() == "local edits"
    assert (clean_repo / "tmp" / "keep.txt").read_text() == "local edits"
    assert result.returncode != 0
    assert "refusing" in result.stderr


@pytest.mark.parametrize("target", ["out/foo", "out", "tmp", "out/foo/../foo"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_clean_outputs_allows_output_roots_and_descendants(
    clean_repo: Path, target: str, dry_run: bool
) -> None:
    selected = (clean_repo / target).resolve()
    args = ["--dry-run"] if dry_run else []
    result = _run(clean_repo, *args, target)
    assert result.returncode == 0, result.stderr
    assert selected.exists() == dry_run
    assert (clean_repo / "source-files" / "keep.txt").read_text() == "local edits"
    assert (clean_repo.parent / "x" / "keep.txt").read_text() == "local edits"
    assert ("would remove" if dry_run else "removing") in result.stdout


def test_clean_outputs_allows_absolute_output_path(clean_repo: Path) -> None:
    result = _run(clean_repo, str(clean_repo / "out" / "foo"))
    assert result.returncode == 0, result.stderr
    assert not (clean_repo / "out" / "foo").exists()
    assert (clean_repo / "source-files" / "keep.txt").read_text() == "local edits"


@pytest.mark.parametrize("dry_run", [False, True])
def test_clean_outputs_default_targets_unchanged(
    clean_repo: Path, dry_run: bool
) -> None:
    result = _run(clean_repo, *(["--dry-run"] if dry_run else []))
    assert result.returncode == 0, result.stderr
    assert (clean_repo / "out").exists() == dry_run
    assert (clean_repo / "tmp").exists() == dry_run
    assert (clean_repo / "source-files" / "keep.txt").read_text() == "local edits"


def test_clean_outputs_skips_missing_output_directory(clean_repo: Path) -> None:
    result = _run(clean_repo, "out/missing")
    assert result.returncode == 0, result.stderr
    assert "does not exist" in result.stdout
    _assert_preserved(clean_repo)


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
@pytest.mark.parametrize(
    "form", ["case", "drive-relative", "root-relative", "extended", "unc"]
)
def test_clean_outputs_refuses_windows_non_output_paths(
    clean_repo: Path, form: str
) -> None:
    outside = clean_repo.parent / "x"
    targets = {
        "case": str(clean_repo / "SOURCE-FILES"),
        "drive-relative": outside.drive + "x",
        "root-relative": str(outside)[len(outside.drive) :],
        "extended": "\\\\?\\" + str(outside),
        "unc": "\\\\localhost\\" + outside.drive.rstrip(":") + "$" + str(outside)[2:],
    }
    result = _run(clean_repo, "out/foo", targets[form])
    _assert_preserved(clean_repo)
    assert result.returncode != 0
    assert "refusing" in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive paths")
def test_clean_outputs_allows_windows_output_case_variant(clean_repo: Path) -> None:
    result = _run(clean_repo, "OUT/FOO")
    assert result.returncode == 0, result.stderr
    assert not (clean_repo / "out" / "foo").exists()
    assert (clean_repo / "source-files" / "keep.txt").read_text() == "local edits"
