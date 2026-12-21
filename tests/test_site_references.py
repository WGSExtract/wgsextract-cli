"""The site build publishes generated references without committed copies."""

import re
from pathlib import Path

import pytest

from scripts.build_site import built_pages, write_site
from scripts.site_links import check_links

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def site_pages() -> dict[str, str]:
    return dict(built_pages())


def test_1531_site_build_publishes_live_references_and_cli_cards(
    site_pages: dict[str, str],
) -> None:
    pages = {
        "api": site_pages["reference/api.html"],
        "commands": site_pages["commands/index.html"],
        "configuration": site_pages["reference/configuration.html"],
        "certification": site_pages["reference/certification.html"],
        "cli": site_pages["guides/command-line.html"],
        "reference": site_pages["guides/reference.html"],
    }
    assert "<table>" in pages["api"] and "MicroarrayMakeParams" in pages["api"]
    assert "<code>call small</code>" in pages["commands"]
    assert "<code>dev fake-data</code>" in pages["commands"]
    assert "<code>dev benchmark</code>" in pages["commands"]
    assert (
        "<code>dev</code>: Developer-only test data and benchmarking." in pages["cli"]
    )
    assert "<code>server_max_jobs</code>" in pages["configuration"]
    assert "docs/hardware.md#threads-and-memory" in pages["configuration"]
    assert (
        'id="journeys"' in pages["cli"]
        and 'href="../commands/index.html"' in pages["cli"]
    )
    assert "<code>vcf compare</code>" in pages["certification"]
    assert '<tr id="command-vcf-compare">' in pages["certification"]
    assert "issues/1295#issuecomment-" in pages["certification"]
    assert 'href="../commands/index.html"' in pages["reference"]
    for name in ("api", "configuration", "certification"):
        assert f'href="../reference/{name}.html"' in pages["reference"]


def test_2871_approved_pages_and_live_commands(site_pages: dict[str, str]) -> None:
    from wgsextract_cli.cli.help import command_index
    from wgsextract_cli.cli.parser import build_parser
    from wgsextract_cli.core.config import settings_suspended

    for name in (
        "index",
        "get",
        "files",
        "privacy",
        "docs",
        "releases",
        "history",
        "credits",
    ):
        content = site_pages[f"{name}.html"]
        assert 'href="learn/index.html"' in content
        assert not any(
            marker in content
            for marker in ("noindex", "mockup-note", "naming.html", "{{")
        )
    with settings_suspended():
        commands = command_index(build_parser()[0])
    for entry in commands:
        filename = entry.path.replace(" ", "-") + ".html"
        assert f'href="{filename}"' in site_pages["commands/index.html"]
        detail = site_pages["commands/" + filename]
        assert f"wgsextract {entry.path} --help" in detail
        assert f"#command-{filename[:-5]}" in detail


def test_2871_all_previous_urls_resolve(
    tmp_path: Path, site_pages: dict[str, str]
) -> None:
    # Fixed inventory from the last two-site build, independent of the redirect map.
    write_site(tmp_path, site_pages.items())
    assert (tmp_path / "all-pages.html").is_file()
    for url in (
        (ROOT / "tests/fixtures/site_urls_2871.txt")
        .read_text(encoding="utf-8")
        .splitlines()
    ):
        name, _, anchor = url.partition("#")
        path = tmp_path / name
        assert path.is_file(), url
        if path.suffix != ".html":
            continue
        content = path.read_text(encoding="utf-8")
        if match := re.search('http-equiv="refresh" content="0; url=([^"]+)"', content):
            assert "location.hash" in content
            path = path.parent / match[1].split("#")[0]
            content = path.read_text(encoding="utf-8")
        assert '<main id="main">' in content, url
        if anchor:
            assert f'id="{anchor}"' in content, url


def test_2871_site_link_check(tmp_path: Path) -> None:
    home = tmp_path / "index.html"
    home.write_text(
        '<a href="guide.html#install">Guide</a><img src="missing.png"><script src="https://example.org/script.js"></script>',
        encoding="utf-8",
    )
    guide = tmp_path / "guide.html"
    guide.write_text("<h1>Guide</h1>", encoding="utf-8")
    errors = check_links(tmp_path)
    assert len(errors) == 3
    assert any("missing anchor" in issue for issue in errors)
    assert any("missing file" in issue for issue in errors)
    assert any("loads https" in issue for issue in errors)
    home.write_text('<a href="guide.html#install">Guide</a>', encoding="utf-8")
    guide.write_text('<h1 id="install">Guide</h1>', encoding="utf-8")
    assert not check_links(tmp_path)
