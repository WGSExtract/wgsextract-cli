"""Exercise both site source checks in a fixture checkout."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.ci_routing_helpers import run_router

CI_POLICY = True

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = Path("scripts/validate_site_sources.py")
PAGE = "---\ntitle: 'It''s a site: example'\n---\nBody\n"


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


def run_validator(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(root / VALIDATOR)],
        cwd=root / "site_src",
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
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
        result = run_validator(root)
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

    output = run_router(sites, "HEAD^", "--ready")
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert selected["site"] == "true"
    assert selected["cli"] == "false"
    assert selected["ci"] == "true"
    assert json.loads(selected["ci_tests"]) == [test.as_posix()]
