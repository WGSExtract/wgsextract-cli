"""Exercise both site source checks in a fixture checkout."""

from __future__ import annotations

import functools
import importlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

CI_POLICY = True

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = Path("scripts/validate_site_sources.py")
PAGE = "---\ntitle: 'It''s a site: example'\n---\nBody\n"
_STAGED_MODULE_KEYS = (
    "scripts",
    "scripts.site_source_validation",
    "site_source_validation",
)


def _env_without_pythonpath() -> dict[str, str]:
    """Return a child environment stripped of ``PYTHONPATH`` for staged script runs."""
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


def _isolate_ci_caches(mp: pytest.MonkeyPatch) -> Any:
    """Replace process-global CI scanner caches for the duration of ``mp``."""
    from scripts import (
        ci_changes,
        ci_moves,
        ci_select_tests,
        ci_test_dependencies,
    )

    def _fresh_cache(fn: Any) -> Any:
        return functools.lru_cache(maxsize=None)(fn.__wrapped__)

    fresh_marked = _fresh_cache(ci_test_dependencies.marked_test_modules)
    fresh_inputs = _fresh_cache(ci_test_dependencies.test_inputs)
    fresh_graph = _fresh_cache(ci_select_tests.import_graph)
    fresh_ctx = _fresh_cache(ci_select_tests.selection_context)
    fresh_globs = _fresh_cache(ci_select_tests._glob_inputs)

    mp.setattr(ci_test_dependencies, "marked_test_modules", fresh_marked)
    mp.setattr(ci_select_tests, "marked_test_modules", fresh_marked)
    mp.setattr(ci_test_dependencies, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "test_inputs", fresh_inputs)
    mp.setattr(ci_moves, "test_inputs", fresh_inputs)
    mp.setattr(ci_changes, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "import_graph", fresh_graph)
    mp.setattr(ci_moves, "import_graph", fresh_graph)
    mp.setattr(ci_select_tests, "selection_context", fresh_ctx)
    mp.setattr(ci_moves, "selection_context", fresh_ctx)
    mp.setattr(ci_select_tests, "_glob_inputs", fresh_globs)
    mp.setattr(ci_changes, "_TEST_INPUT_INDEX", {})
    return ci_changes


def _run_router_in_process(root: Path, base: str, *args: str) -> str:
    """Run ``scripts.ci_changes.main`` in-process against synthetic ``root``."""
    argv = [
        str(root / "scripts" / "ci_changes.py"),
        "--base",
        base,
        "--head",
        "HEAD",
        *args,
    ]
    stdout_buf = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(root)
        mp.setattr(sys, "argv", argv)
        ci_changes = _isolate_ci_caches(mp)
        for name in (
            "ci_path",
            "ci_policy_tests",
            "ci_test_targets",
            "docs_test_targets",
            "documentation_targets",
            "os_selection",
            "package_smoke_required",
            "queue_test_targets",
            "ready_optional_tests",
            "ready_test_selection",
            "repository_guard_targets",
            "routed_suites",
            "routes",
            "select_moves",
            "select_tests",
            "structural_test_targets",
        ):
            orig = getattr(ci_changes, name)
            mp.setattr(ci_changes, name, functools.partial(orig, repository=root))
        try:
            with redirect_stdout(stdout_buf):
                ci_changes.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                raise subprocess.CalledProcessError(code, argv) from None
    return stdout_buf.getvalue()


@pytest.fixture
def sites(tmp_path: Path) -> Path:
    for path in (
        Path("scripts/site_source_validation.py"),
        VALIDATOR,
        Path("gui") / VALIDATOR,
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, tmp_path / path)
    (tmp_path / "scripts" / "__init__.py").touch()

    for root in (tmp_path, tmp_path / "gui"):
        source = root / "site_src"
        source.mkdir()
        (source / "page.md").write_text(PAGE, encoding="utf-8")
    (tmp_path / "site_src" / "abbr.toml").write_text(
        'CLI = "Command"\n', encoding="utf-8"
    )
    return tmp_path


def run_validator(
    root: Path, *, in_process: bool = True
) -> subprocess.CompletedProcess[str]:
    script = root / VALIDATOR
    argv = [sys.executable, str(script)]
    if not in_process:
        return subprocess.run(
            argv,
            cwd=root / "site_src",
            env=_env_without_pythonpath(),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    saved_modules = {
        key: sys.modules[key] for key in _STAGED_MODULE_KEYS if key in sys.modules
    }
    returncode = 0
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(root / "site_src")
        mp.setattr(sys, "argv", [str(script)])
        mp.setattr(sys, "path", [str(script.parent), *sys.path])
        for key in _STAGED_MODULE_KEYS:
            sys.modules.pop(key, None)
        importlib.invalidate_caches()
        try:
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                try:
                    runpy.run_path(str(script), run_name="__main__")
                except SystemExit as exc:
                    if exc.code is None:
                        returncode = 0
                    elif isinstance(exc.code, int):
                        returncode = exc.code
                    else:
                        stderr_buf.write(f"{exc.code}\n")
                        returncode = 1
        finally:
            for key in _STAGED_MODULE_KEYS:
                if key in saved_modules:
                    sys.modules[key] = saved_modules[key]
                else:
                    sys.modules.pop(key, None)
    return subprocess.CompletedProcess(
        argv, returncode, stdout_buf.getvalue(), stderr_buf.getvalue()
    )


@pytest.mark.parametrize(
    ("page", "error"),
    [
        (PAGE, ""),
        ("# No front matter\n", "page.md:1"),
        ("---\ntitle: Missing close\n", "closing front matter delimiter"),
        ("---\ntitle: Unquoted: value\n---\n", "quote front matter values"),
    ],
)
def test_1707_both_site_source_gates_report_invalid_markdown(
    sites: Path, page: str, error: str
) -> None:
    for root in (sites, sites / "gui"):
        (root / "site_src" / "page.md").write_text(page, encoding="utf-8")
        # Keep one real subprocess smoke check for the CLI script entrypoint;
        # the desktop entrypoint is subprocess-tested by test_1781_desktop_validation_still_runs_as_module.
        use_in_process = not (error == "" and root == sites)
        result = run_validator(root, in_process=use_in_process)
        if error:
            assert result.returncode == 1
            assert error in result.stderr
            assert "Traceback" not in result.stderr
        else:
            assert result.returncode == 0, result.stderr


def test_1781_site_checks_keep_distinct_indentation_diagnostics(sites: Path) -> None:
    desktop = sites / "gui"
    for root in (sites, desktop):
        (root / "site_src" / "page.md").write_text(
            "---\n  bad key: two: parts\ntitle: 'unclosed\n---\n", encoding="utf-8"
        )

    cli_result = run_validator(sites)
    gui_result = run_validator(desktop)
    assert cli_result.returncode == gui_result.returncode == 1
    assert "simple top-level key/value lines" in cli_result.stderr
    assert "invalid front matter key 'bad key'" in cli_result.stderr
    assert "nested mappings" in cli_result.stderr
    assert "single-quoted YAML value" in cli_result.stderr
    assert "front matter must be top-level" in gui_result.stderr
    assert "invalid front matter key" not in gui_result.stderr
    assert "nested mappings" not in gui_result.stderr
    assert "unterminated single-quoted value" in gui_result.stderr


def test_1781_invalid_abbreviation_toml_only_fails_cli_check(sites: Path) -> None:
    desktop = sites / "gui"
    for root in (sites, desktop):
        (root / "site_src" / "abbr.toml").write_text("CLI = [\n", encoding="utf-8")

    cli_result = run_validator(sites)
    gui_result = run_validator(desktop)
    assert cli_result.returncode == 1
    assert "abbr.toml: invalid TOML" in cli_result.stderr
    assert gui_result.returncode == 0, gui_result.stderr


def test_1781_desktop_validation_still_runs_as_module(sites: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.validate_site_sources"],
        cwd=sites / "gui",
        env=_env_without_pythonpath(),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_1781_shared_site_validator_runs_pages_and_policy_not_product_suites(
    sites: Path,
) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=CI",
                "-c",
                "user.email=ci@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "gc.auto=0",
                "-c",
                "maintenance.auto=false",
                *args,
            ],
            cwd=sites,
            check=True,
        )

    test = Path("tests") / Path(__file__).name
    (sites / test).parent.mkdir()
    (sites / test).touch()
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "base")
    validator = sites / "scripts/site_source_validation.py"
    with validator.open("a", encoding="utf-8") as stream:
        stream.write("\n# Validator edit\n")
    git("add", str(validator))
    git("commit", "-qm", "Change validator")

    output = _run_router_in_process(sites, "HEAD^", "--ready")
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert selected["site"] == "true"
    assert selected["cli"] == "false"
    assert selected["ci"] == "true"
    assert json.loads(selected["ci_tests"]) == [test.as_posix()]
