"""The site build publishes generated references without committed copies."""

import re
import sys
from functools import partial
from pathlib import Path

import pytest

from scripts import build_site, validate_site_sources
from scripts.build_site import built_pages, write_site
from scripts.site_layout import page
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


def test_2973_dev_fake_data_page_explains_scaled_round_trip_limit(site_pages):
    page = site_pages["commands/dev-fake-data.html"]

    assert "Default scaled output has a repetitive reference:" in page
    assert "MAPQ 0 and no variant calls." in page
    assert "It is not suitable for validating an align-then-call round trip." in page
    assert (
        "tests.htslib_helpers.snp_sample (a unique 3 kb reference with exact SNP truth)"
        in page
    )
    assert "extract FASTQ from its BAM before aligning." in page
    assert "Keep caller filters unchanged." in page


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
    # Both published dFASTA URLs must lead to their cFASTA replacements (#2884).
    old_guide = tmp_path / "docs/diploid-consensus-fasta.html"
    assert 'content="0; url=consensus-fasta.html"' in old_guide.read_text(
        encoding="utf-8"
    )
    assert (
        '<tr id="command-consensus-cfasta">\n'
        '<td id="command-consensus-dfasta"><code>consensus cfasta</code>'
        in site_pages["reference/certification.html"]
    )
    previous = (ROOT / "tests/fixtures/site_urls_2871.txt").read_text(encoding="utf-8")
    for url in (
        *previous.splitlines(),
        "docs/consensus-fasta.html",
        "commands/consensus-cfasta.html",
        "reference/certification.html#command-consensus-cfasta",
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


def test_2871_docs_check_reports_markdown_fragments_and_root_targets(
    site_pages: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.site_markdown import render_markdown

    body = render_markdown(
        "[Broken](../readme.html#missing-anchor) [Missing](../missing.html)"
    )
    name = "guides/check.html"
    pages = {**site_pages, name: page(name, "Check", "Check", body)}
    monkeypatch.setattr(build_site, "built_pages", pages.items)
    monkeypatch.setattr(sys, "argv", ["validate_site_sources.py", "--check-links"])
    with pytest.raises(SystemExit) as caught:
        validate_site_sources.main()
    assert str(caught.value).splitlines() == [
        "guides/check.html -> ../readme.html#missing-anchor (missing anchor in readme.html)",
        "guides/check.html -> ../missing.html (missing file)",
    ]


def test_2871_check_rebuilds_default_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_pages: dict[str, str]
) -> None:
    output = tmp_path / "site"
    output.mkdir()
    stale = output / "obsolete.html"
    stale.touch()
    monkeypatch.setattr(build_site, "DEFAULT_OUTPUT", output)
    monkeypatch.setattr(sys, "argv", ["build_site.py", "--check"])
    # Use the Python-only render and link check so docs CI needs no Node install.
    monkeypatch.setattr(build_site, "built_pages", site_pages.items)
    monkeypatch.setattr(build_site, "build_learn", lambda _: ())
    monkeypatch.setattr(
        build_site, "check_site", partial(build_site.check_site, docs_only=True)
    )
    build_site.main()
    assert (output / "index.html").is_file()
    assert not stale.exists()


def test_2871_check_rejects_stale_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = tmp_path / "index.html"
    old.write_text("Previous build", encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["build_site.py", "--check", "--output", str(tmp_path)]
    )
    with pytest.raises(SystemExit):
        build_site.main()
    assert "empty output directory" in capsys.readouterr().err
    assert old.read_text(encoding="utf-8") == "Previous build"


def test_2871_shared_page_social_preview() -> None:
    html = page("guides/guide.html", "A & B", 'A "guide"', "")
    assert '<meta property="og:title" content="A &amp; B | WGS Extract">' in html
    assert '<meta property="og:description" content="A &quot;guide&quot;">' in html
    assert (
        '<meta property="og:url" content="https://wgse.bio/wgsextract-cli/guides/guide.html">'
        in html
    )
    assert (
        '<meta property="og:image" content="https://wgse.bio/wgsextract-cli/assets/social-preview.webp">'
        in html
    )
    assert '<meta name="twitter:card" content="summary_large_image">' in html


def test_write_site_reserves_the_generated_page_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_site, "build_docs_html", lambda *_: [])
    monkeypatch.setattr(build_site, "REDIRECTS", {})
    with pytest.raises(ValueError, match="Duplicate site output: all-pages.html"):
        write_site(tmp_path, [("all-pages.html", "<title>My page</title>")])
