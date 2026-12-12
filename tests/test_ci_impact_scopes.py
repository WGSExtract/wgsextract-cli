"""Scope regressions for the decisive selector pilot (#1339)."""

import subprocess
from collections.abc import Callable
from pathlib import Path
from runpy import run_path
from typing import cast

from coverage import Coverage

from scripts.ci_impact_diff import git_blob, impact_diff
from scripts.ci_impact_observations import read_observations
from scripts.ci_impact_scopes import changed_scopes, module_scopes, shadow_candidates
from scripts.ci_impact_static import StaticUsers

CI_POLICY = True


def test_nested_edit_does_not_select_the_enclosing_function() -> None:
    before = b"""\
def outer():
    def inner():
        return 1
    return inner()

def other():
    return 3
"""
    after = b"# Insert lines before the definitions.\n\n" + before.replace(
        b"        return 1", b"        return 2"
    )

    changed = changed_scopes(module_scopes(before), module_scopes(after))

    assert not changed.initialization
    assert changed.functions == {"outer.<locals>.inner"}


def test_changed_default_is_not_just_a_function_body_edit() -> None:
    before = b"def transform(value=1):\n    return value * 2\n"
    after = before.replace(b"value=1", b"value=3")

    changed = changed_scopes(module_scopes(before), module_scopes(after))

    assert changed.initialization
    assert not changed.functions


def test_conditional_definitions_are_not_assumed_to_have_one_body() -> None:
    before = b"""\
if enabled:
    def transform():
        return 1
else:
    def transform():
        return 2
"""
    after = before.replace(b"return 1", b"return 3")

    changed = changed_scopes(module_scopes(before), module_scopes(after))

    assert changed.initialization
    assert not changed.functions


def test_plain_new_function_selects_callers_not_all_module_users() -> None:
    before = b"def previous():\n    return 1\n"
    after = before + b"\ndef new():\n    return 2\n"

    changed = changed_scopes(module_scopes(before), module_scopes(after))

    assert not changed.initialization
    assert changed.functions == {"new"}


def test_body_only_tight_selection_includes_primary_and_declared_contracts() -> None:
    path = "src/wgsextract_cli/core/atomic_output.py"
    candidates = {
        "tests/test_atomic_output.py",
        "tests/test_indexed_publication.py",
        "tests/test_observed.py",
        "tests/test_static_caller.py",
        "tests/test_unrelated_command.py",
    }
    before = b"def commit():\n    return 1\n"
    after = before.replace(b"return 1", b"return 2")

    result = shadow_candidates(
        {"tests/test_observed.py", "tests/test_static_caller.py"},
        {path: {"tests/test_unrelated_command.py"}},
        {path: changed_scopes(module_scopes(before), module_scopes(after))},
        candidates,
        {path: {"tests/test_indexed_publication.py"}},
    )

    assert "tests/test_unrelated_command.py" in result["decisive"]
    assert set(result["tight"]) == {
        "tests/test_atomic_output.py",
        "tests/test_indexed_publication.py",
        "tests/test_observed.py",
        "tests/test_static_caller.py",
    }


def test_tight_keeps_class_layout_and_import_time_consumers() -> None:
    old = b"from dataclasses import dataclass\n@dataclass\nclass Item:\n    name: str\n"
    new = old + b"    ready: bool = True\n"
    path = "src/wgsextract_cli/item.py"
    owner = "tests/test_cli_consumer.py"
    result = shadow_candidates(
        [],
        {path: [owner]},
        {path: changed_scopes(module_scopes(old), module_scopes(new))},
        [owner],
        {},
    )
    assert result == {"decisive": [owner], "tight": [owner]}


def test_new_postponed_annotations_do_not_trigger_module_initialization() -> None:
    old = b"from __future__ import annotations\n"
    new = old + b"\ndef layered() -> MissingType:\n    return None\n"
    assert not changed_scopes(module_scopes(old), module_scopes(new)).initialization


def test_repeated_function_execution_records_both_contexts(tmp_path: Path) -> None:
    source = tmp_path / "module.py"
    source.write_text(
        "def run():\n"
        "    def nested():\n"
        "        return 1\n"
        "    return nested\n"
        "\n"
        "def inline(): return 3\n",
        encoding="utf-8",
    )
    traced = Coverage(config_file=False, data_file=None, include=[str(source)])
    traced.set_option("run:core", "ctrace")
    with traced.collect():
        module = run_path(str(source))
        traced.switch_context("tests/test_first.py::test_first[one|two]|setup")
        outer = cast("Callable[[], Callable[[], int]]", module["run"])
        inner = outer()
        assert inner() == 1
        traced.switch_context("tests/test_second.py::test_second|run")
        assert inner() == 1
        assert module["inline"]() == 3
    observed = read_observations(
        traced.get_data(),
        tmp_path,
        {"module.py", "tests/test_first.py", "tests/test_second.py"},
    )

    assert observed["functions"]["module.py"] == {
        "inline": ["tests/test_second.py"],
        "run": ["tests/test_first.py"],
        "run.<locals>.nested": ["tests/test_first.py", "tests/test_second.py"],
    }


def test_diff_preserves_deleted_and_renamed_inputs_across_diverged_branches(
    tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "CI test")
    moved = "old path.py"
    removed = "removed.py"
    original = b"def moved():\n    return 123\n"
    (tmp_path / moved).write_bytes(original)
    (tmp_path / removed).write_text("REMOVED = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "merge base")
    base = git("rev-parse", "HEAD")
    git("switch", "--quiet", "-c", "topic")
    git("mv", moved, "new path.py")
    git("rm", "--quiet", removed)
    git("commit", "-qm", "move and remove")
    topic = git("rev-parse", "HEAD")
    git("switch", "--quiet", "main")
    (tmp_path / moved).write_bytes(b"OTHER_BRANCH = True\n")
    git("commit", "-qam", "edit on main")

    diff = impact_diff(tmp_path, "main", "topic")

    assert diff.base == base
    assert diff.head == topic
    assert {(change.before, change.after) for change in diff.changes} == {
        (moved, "new path.py"),
        (removed, None),
    }
    assert git_blob(tmp_path, diff.base, moved) == original


def test_2649_read_observations_attributes_pytest_current_test_contexts(
    tmp_path: Path,
) -> None:
    source = tmp_path / "module.py"
    source.write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    traced = Coverage(config_file=False, data_file=None, include=[str(source)])
    traced.set_option("run:core", "ctrace")
    with traced.collect():
        module = run_path(str(source))
        traced.switch_context("tests/test_sub.py::test_cli[a (b)] (call)")
        assert module["alpha"]() == 1
        traced.switch_context("tests/test_setup.py::test_fixture (setup)")
        assert module["beta"]() == 2
        traced.switch_context("tests/test_bad.py::test_ignored (invalid)")
        assert module["beta"]() == 2
    observed = read_observations(
        traced.get_data(),
        tmp_path,
        {
            "module.py",
            "tests/test_sub.py",
            "tests/test_setup.py",
            "tests/test_bad.py",
        },
    )

    assert observed["functions"]["module.py"] == {
        "alpha": ["tests/test_sub.py"],
        "beta": ["tests/test_setup.py"],
    }
    assert observed["observed_tests"] == ["tests/test_setup.py", "tests/test_sub.py"]


def test_2649_static_users_resolves_bare_tests_imports(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "CI test")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "smoke_utils.py").write_text(
        "def run_cli(args):\n    return args\n", encoding="utf-8"
    )
    (tests_dir / "test_bare_importer.py").write_text(
        "from smoke_utils import run_cli\n\ndef test_cli():\n    run_cli([])\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-qm", "Add bare tests import")
    sha = git("rev-parse", "HEAD")

    users = StaticUsers(tmp_path, sha)
    assert users.historical_importers(
        "tests/smoke_utils.py", {"tests/test_bare_importer.py"}
    ) == {"tests/test_bare_importer.py"}
