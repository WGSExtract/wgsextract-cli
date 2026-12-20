"""Exercise both site source checks in a fixture checkout."""

from __future__ import annotations

import importlib
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from tests.ci_routing_helpers import stage_router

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


def _run_staged_router(root: Path, base: str, *args: str) -> str:
    """Run staged ``scripts/ci_changes.py`` as a subprocess without ``PYTHONPATH``."""
    script = stage_router(root)
    return subprocess.check_output(
        [
            sys.executable,
            str(script),
            "--base",
            base,
            "--head",
            "HEAD",
            *args,
        ],
        cwd=root,
        env=_env_without_pythonpath(),
        text=True,
        encoding="utf-8",
    )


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
    for relative in (
        "site_src/index.md",
        "site_src/install.md",
        "gui/site_src/index.md",
        "gui/site_src/docs.md",
        "gui/site_src/wgsextract.md",
        "docs/installation.md",
    ):
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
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


@pytest.mark.parametrize(
    ("relative", "claim"),
    [
        ("site_src/install.md", "WGS Extract CLI v{version} uses Pixi"),
        ("docs/installation.md", "Published v{version} `install_windows.bat`"),
        ("gui/site_src/docs.md", "Current app and CLI: v{version}"),
        ("gui/site_src/wgsextract.md", "WGSExtract CLI v{version}"),
        ("site_src/index.md", "releases/tag/v{version}"),
        ("gui/site_src/index.md", "releases/download/v{version}"),
        ("gui/site_src/index.md", "WGSExtract_{version}_x64-setup.exe"),
        ("gui/site_src/index.md", ">v{version}</a>, bundling"),
        ("gui/site_src/wgsextract.md", "[v{version} release notes]"),
    ],
)
def test_2787_site_validation_rejects_stale_published_versions(
    sites: Path, relative: str, claim: str
) -> None:
    home = (sites / "site_src/index.md").read_text(encoding="utf-8")
    anchor = re.search(r"The current release is \[v(\d+\.\d+\.\d+)\]", home)
    assert anchor is not None
    current = claim.format(version=anchor[1])
    stale = claim.format(version="0.0.1")
    path = sites / relative
    text = path.read_text(encoding="utf-8")
    assert current in text
    path.write_text(text.replace(current, stale, 1), encoding="utf-8")

    result = run_validator(sites)

    assert result.returncode == 1
    assert relative in result.stderr
    assert (
        f"published version v0.0.1 disagrees with site_src/index.md current release v{anchor[1]}"
        in result.stderr
    )
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("duplicate", [False, True])
def test_2787_site_validation_requires_one_published_pin(
    sites: Path, duplicate: bool
) -> None:
    path = sites / "site_src/index.md"
    text = path.read_text(encoding="utf-8")
    anchor = re.search(r"The current release is \[v(\d+\.\d+\.\d+)\]", text)
    assert anchor is not None
    text = (
        text + "\n" + anchor[0]
        if duplicate
        else text.replace(anchor[0], "Release notes")
    )
    path.write_text(text, encoding="utf-8")

    result = run_validator(sites)

    assert result.returncode == 1
    assert "site_src/index.md" in result.stderr
    assert "expected one current-release marker" in result.stderr


def test_2787_site_validation_keeps_published_pin_independent_of_candidate(
    sites: Path,
) -> None:
    (sites / "pyproject.toml").write_text(
        '[project]\nversion = "99.0.0"\n', encoding="utf-8"
    )

    result = run_validator(sites)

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

    output = _run_staged_router(sites, "HEAD^", "--ready")
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert selected["site"] == "true"
    assert selected["cli"] == "false"
    assert selected["ci"] == "true"
    assert json.loads(selected["ci_tests"]) == [test.as_posix()]


@pytest.mark.parametrize(
    ("relative", "marker", "diagnostic"),
    [
        (
            "docs/installation.md",
            "| Published v",
            "expected one published Windows installer marker",
        ),
        (
            "gui/site_src/docs.md",
            "### Current app and CLI: v",
            "expected one current app and CLI marker",
        ),
    ],
)
@pytest.mark.parametrize("duplicate", [False, True])
def test_2787_validator_rejects_missing_or_duplicate_promotion_marker(
    sites: Path, duplicate: bool, relative: str, marker: str, diagnostic: str
) -> None:
    path = sites / relative
    text = path.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if marker in line)
    path.write_text(
        text + "\n" + row if duplicate else text.replace(row, ""), encoding="utf-8"
    )

    result = run_validator(sites, in_process=False)

    assert result.returncode == 1
    assert relative in result.stderr
    assert diagnostic in result.stderr
    assert "Traceback" not in result.stderr


def test_2787_validator_public_entrypoint_rejects_stale_fixture(sites: Path) -> None:
    path = sites / "docs/installation.md"
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\nPublished v0.0.1 Windows installer\n")

    result = run_validator(sites, in_process=False)

    assert result.returncode == 1
    assert "docs/installation.md" in result.stderr
    assert "published version v0.0.1 disagrees" in result.stderr
    assert "Traceback" not in result.stderr


def test_2787_validator_accepts_explicit_historical_release_link(sites: Path) -> None:
    path = sites / "site_src/install.md"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            "\nSince v0.16.1, see [v0.16.1 release notes]"
            "(https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.16.1).\n"
        )

    result = run_validator(sites)

    assert result.returncode == 0, result.stderr
