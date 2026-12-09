"""User-visible size-ratchet failures, maintenance and scan boundaries."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import check_python_size as size_guard
from scripts.ci_changes import routes
from scripts.ci_select_tests import ci_test_targets
from scripts.ci_test_dependencies import docs_test_targets, repository_guard_targets

CI_POLICY = True

CHECKER = Path(__file__).resolve().parents[1] / "scripts/check_python_size.py"


def baseline(root: Path, ceilings: dict[str, int]) -> Path:
    file = root / "scripts/python_size_baseline.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"version": 1, "files": ceilings}), encoding="utf-8")
    return file


def module(root: Path, name: str, lines: int) -> Path:
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("pass\n" * lines, encoding="utf-8")
    return file


def check(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), "--root", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@pytest.mark.parametrize("name", ["src/new.py", "scripts/new.py", "tests/new.py"])
def test_2300_unlisted_modules_fail_above_800_lines(tmp_path: Path, name: str) -> None:
    baseline(tmp_path, {})
    module(tmp_path, name, 800)
    assert check(tmp_path).returncode == 0

    module(tmp_path, name, 801)
    result = check(tmp_path)
    assert result.returncode == 1
    assert f"{name}: python_size_exceeded: 801 lines, ceiling 800" in result.stdout


@pytest.mark.parametrize(
    ("name", "ceiling"), [("src/existing.py", 920), ("tests/legacy.py", 1320)]
)
def test_2300_listed_modules_cannot_grow_past_their_ratchet(
    tmp_path: Path, name: str, ceiling: int
) -> None:
    baseline(tmp_path, {name: ceiling})
    module(tmp_path, name, ceiling)
    assert check(tmp_path).returncode == 0

    module(tmp_path, name, ceiling + 1)
    result = check(tmp_path)
    assert result.returncode == 1
    assert f"{name}: python_size_exceeded" in result.stdout
    assert f"ceiling {ceiling}" in result.stdout


def test_2300_refresh_lowers_budgets_and_retires_entries_at_800_lines(
    tmp_path: Path,
) -> None:
    file = baseline(
        tmp_path,
        {"src/reduced.py": 900, "tests/split.py": 900, "scripts/deleted.py": 1100},
    )
    module(tmp_path, "src/reduced.py", 850)
    module(tmp_path, "tests/split.py", 800)
    stale = check(tmp_path)
    assert stale.returncode == 0
    assert "scripts/deleted.py: python_size_stale_baseline" in stale.stdout
    assert "unrelated ceilings" in stale.stdout
    result = check(tmp_path, "--refresh")
    assert result.returncode == 0, result.stdout
    assert json.loads(file.read_text(encoding="utf-8"))["files"] == {
        "src/reduced.py": 850
    }

    module(tmp_path, "src/reduced.py", 851)
    assert check(tmp_path).returncode == 1


def test_2240_stale_baseline_warning_does_not_mask_exceeded_ceiling(
    tmp_path: Path,
) -> None:
    baseline(tmp_path, {"scripts/deleted.py": 1100, "src/large.py": 1100})
    module(tmp_path, "src/large.py", 1101)
    result = check(tmp_path)
    assert result.returncode == 1
    assert "scripts/deleted.py: python_size_stale_baseline" in result.stdout
    assert "src/large.py: python_size_exceeded" in result.stdout


@pytest.mark.parametrize(
    ("name", "lines"), [("src/existing.py", 851), ("scripts/new.py", 801)]
)
def test_2300_refresh_cannot_raise_a_ratchet_or_add_an_entry(
    tmp_path: Path, name: str, lines: int
) -> None:
    file = baseline(tmp_path, {"src/existing.py": 850, "tests/shrunk.py": 900})
    original = file.read_bytes()
    module(tmp_path, "src/existing.py", 850)
    module(tmp_path, "tests/shrunk.py", 800)
    module(tmp_path, name, lines)
    assert check(tmp_path, "--refresh").returncode == 1
    assert file.read_bytes() == original


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
def test_2300_size_check_counts_last_lines_and_ignores_outside_scopes(
    tmp_path: Path, ending: bytes
) -> None:
    baseline(tmp_path, {})
    module(tmp_path, "gui/tool.py", 1500)
    module(tmp_path, "out/capture.py", 1500)
    module(tmp_path, "scratch/experiment.py", 1500)
    for folder in (
        ".env",
        ".env.local",
        ".venv",
        ".tox",
        ".nox",
        "env",
        "venv",
        "ENV",
        "env.bak",
        "venv.bak",
    ):
        module(tmp_path, f"scripts/{folder}/lib/third_party.py", 1500)
    file = module(tmp_path, "src/portable.py", 0)
    file.write_bytes((b"pass" + ending) * 799 + b"pass")
    assert check(tmp_path).returncode == 0
    nested = module(tmp_path, "src/scratch/real_module.py", 801)
    result = check(tmp_path)
    assert result.returncode == 1
    assert "src/scratch/real_module.py: python_size_exceeded" in result.stdout
    nested.unlink()
    file.write_bytes(file.read_bytes() + ending + b"pass")
    result = check(tmp_path)
    assert result.returncode == 1
    assert "src/portable.py: python_size_exceeded: 801 lines" in result.stdout


@pytest.mark.parametrize(
    "content",
    [
        "{",
        '{"version": 2, "files": {}}',
        '{"version": 1, "files": {"../outside.py": 900}}',
        '{"version": 1, "files": {"src/anything.py": true}}',
        '{"version": 1, "files": {"src/anything.py": 800}}',
    ],
)
def test_826_malformed_size_baselines_fail_instead_of_disabling_the_guard(
    tmp_path: Path, content: str
) -> None:
    baseline(tmp_path, {}).write_text(content, encoding="utf-8")
    result = check(tmp_path)
    assert result.returncode == 2
    assert "python_size_invalid_baseline" in result.stderr


@pytest.mark.parametrize(
    "path",
    [
        "scripts/check_python_size.py",
        "scripts/python_size_baseline.json",
        "tests/test_ci_landing.py",
        "tests/test_ci_required.py",
        "tests/test_workflow_readiness.py",
        "tests/test_workflow_paths.py",
    ],
)
def test_826_split_policy_and_size_guard_changes_keep_real_ci_coverage(
    path: str,
) -> None:
    assert not routes([path])["cli"]
    assert {
        "tests/test_ci_landing.py",
        "tests/test_ci_required.py",
        "tests/test_workflow_readiness.py",
        "tests/test_workflow_paths.py",
        "tests/test_python_size.py",
    } <= set(ci_test_targets([path]))


def test_826_split_policy_readers_remain_in_the_documentation_lane() -> None:
    selected = set(
        docs_test_targets(["scripts/ci_changes.py", ".github/workflows/pr_ci.yml"])
    )
    assert {
        "tests/test_ci_landing.py",
        "tests/test_ci_required.py",
        "tests/test_workflow_readiness.py",
        "tests/test_workflow_paths.py",
    } <= selected


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("baselined", [False, True])
def test_826_unreadable_subtrees_fail_without_rewriting_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    refresh: bool,
    baselined: bool,
) -> None:
    name = "src/private/large.py"
    file = baseline(tmp_path, {name: 900} if baselined else {})
    original = file.read_bytes()
    module(tmp_path, name, 901)
    blocked = tmp_path / "src/private"
    real_scandir = os.scandir

    def unreadable(path: int | str | os.PathLike[str]) -> Iterator[os.DirEntry[str]]:
        if not isinstance(path, int) and Path(path) == blocked:
            raise PermissionError(f"unreadable_subtree: {blocked}")
        return real_scandir(path)

    with monkeypatch.context() as boundary:
        boundary.setattr(os, "scandir", unreadable)
        flags = ["--root", str(tmp_path), *(["--refresh"] if refresh else [])]
        assert size_guard.main(flags) == 2
        assert "unreadable_subtree" in capsys.readouterr().err
    assert file.read_bytes() == original


@pytest.mark.parametrize(
    "path",
    [
        "gui/app/web/packagers/tauri/src/main.rs",
        "gui/app/web/src/client/view.ts",
        "gui/app/shared/config.ts",
    ],
)
def test_826_policy_fixture_paths_select_only_repository_guards(path: str) -> None:
    # Only the repository-wide scans (#2425) run; fixture mentions add nothing.
    assert not routes([path])["cli"]
    assert docs_test_targets([path]) == repository_guard_targets([path])
