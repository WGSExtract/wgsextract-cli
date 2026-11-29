"""The site build publishes generated references without committed copies."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_1531_site_build_publishes_live_references_and_cli_cards(
    tmp_path: Path,
) -> None:
    subprocess.run(
        [sys.executable, "scripts/build_site.py", "--output", str(tmp_path)],
        cwd=ROOT,
        check=True,
    )
    pages = {
        name: (tmp_path / f"{name}.html").read_text(encoding="utf-8")
        for name in (
            "api",
            "commands",
            "configuration",
            "certification",
            "cli",
            "reference",
        )
    }
    assert "<table>" in pages["api"] and "MicroarrayParams" in pages["api"]
    assert "<code>vcf snp</code>" in pages["commands"]
    assert "<code>server_max_jobs</code>" in pages["configuration"]
    assert "docs/hardware.md#threads-and-memory" in pages["configuration"]
    assert 'id="journeys"' in pages["cli"] and 'href="commands.html"' in pages["cli"]
    assert "<code>vcf compare</code>" in pages["certification"]
    assert '<tr id="command-vcf-compare">' in pages["certification"]
    assert "issues/1295#issuecomment-" in pages["certification"]
    for name in ("api", "commands", "configuration", "certification"):
        assert f'href="{name}.html"' in pages["reference"]


@pytest.mark.parametrize(
    ("page", "toml", "error"),
    [
        ("---\ntitle: 'It''s a site: example'\n---\nBody\n", 'CLI = "Command"', ""),
        ("# No front matter\n", 'CLI = "Command"', "page.md:1"),
        ("---\ntitle: Missing close\n", 'CLI = "Command"', "closing"),
        ("---\ntitle: Unquoted: value\n---\n", 'CLI = "Command"', "page.md:2"),
        ("---\ntitle: Page\n---\n", "CLI = [\n", "abbr.toml: invalid TOML"),
    ],
)
def test_1707_site_source_gate_reports_invalid_sources(
    tmp_path: Path, page: str, toml: str, error: str
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    validator = scripts / "validate_site_sources.py"
    shutil.copyfile(ROOT / "scripts" / validator.name, validator)
    source = tmp_path / "site_src"
    source.mkdir()
    (source / "page.md").write_text(page, encoding="utf-8")
    (source / "abbr.toml").write_text(toml, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(validator)], text=True, capture_output=True, check=False
    )

    if error:
        assert result.returncode == 1
        assert error in result.stderr
        assert "Traceback" not in result.stderr
    else:
        assert result.returncode == 0, result.stderr
