"""Tests for rendered Markdown documentation HTML and wgse.bio doc links."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from scripts.build_docs_html import build_docs_html, github_slug
from wgsextract_cli.core.docs_links import (
    DOCUMENTED_WARNINGS,
    doc_url,
    linkify_doc_refs,
)
from wgsextract_cli.core.errors import ERROR_CODES
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.network_policy import DownloadRequired, require_download
from wgsextract_cli.core.results import CommandResult, ResultError, ResultWarning

ROOT = Path(__file__).resolve().parents[1]


def _remove_tree(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


@pytest.fixture(scope="module")
def _rendered_docs(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, tuple[Path, ...]]:
    basetemp = tmp_path_factory.getbasetemp()
    shared_root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    cache_dir = shared_root / ".wgse-build-docs-html-cache"
    site_dir = cache_dir / "site"
    manifest_file = cache_dir / "written.json"
    complete_marker = cache_dir / "complete"
    if not (
        complete_marker.is_file() and site_dir.is_dir() and manifest_file.is_file()
    ):
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"site.{os.getpid()}.staging"
        with build_lock(str(cache_dir / "build.lock")):
            if not (
                complete_marker.is_file()
                and site_dir.is_dir()
                and manifest_file.is_file()
            ):
                complete_marker.unlink(missing_ok=True)
                manifest_file.unlink(missing_ok=True)
                _remove_tree(site_dir)
                _remove_tree(staging)
                staging.mkdir(parents=True)
                try:
                    written = build_docs_html(ROOT, staging)
                    rels = [path.relative_to(staging).as_posix() for path in written]
                    manifest_tmp = cache_dir / f"written.{os.getpid()}.json.tmp"
                    manifest_tmp.write_text(json.dumps(rels), encoding="utf-8")
                    staging.rename(site_dir)
                    manifest_tmp.replace(manifest_file)
                    complete_marker.touch()
                except BaseException:
                    complete_marker.unlink(missing_ok=True)
                    manifest_file.unlink(missing_ok=True)
                    _remove_tree(staging)
                    _remove_tree(site_dir)
                    raise
    rels = json.loads(manifest_file.read_text(encoding="utf-8"))
    return site_dir, tuple(site_dir / rel for rel in rels)


def test_doc_url_maps_cli_and_app_markdown_paths() -> None:
    assert doc_url("privacy.md") == "https://wgse.bio/wgsextract-cli/docs/privacy.html"
    assert (
        doc_url("docs/hardware.md#nvidia-gpus-parabricks")
        == "https://wgse.bio/wgsextract-cli/docs/hardware.html#nvidia-gpus-parabricks"
    )
    assert (
        doc_url("docs/README.md") == "https://wgse.bio/wgsextract-cli/docs/index.html"
    )
    assert (
        doc_url("gui/docs/privacy.md")
        == "https://wgse.bio/wgsextract-cli/app/docs/privacy.html"
    )
    assert (
        doc_url("gui/devdocs/architecture.md", "privacy-and-network-boundary")
        == "https://wgse.bio/wgsextract-cli/app/devdocs/architecture.html#privacy-and-network-boundary"
    )


def test_linkify_doc_refs_rewrites_inline_markdown_references() -> None:
    text = "See docs/privacy.md and gui/docs/genome-viewer.md#open-a-local-file."
    assert linkify_doc_refs(text) == (
        "See https://wgse.bio/wgsextract-cli/docs/privacy.html and "
        "https://wgse.bio/wgsextract-cli/app/docs/genome-viewer.html#open-a-local-file."
    )


def test_download_required_error_includes_rendered_wgse_bio_privacy_url() -> None:
    with bound(
        result=CommandResult(command="ancestry admixture"), allow_downloads=False
    ):
        try:
            require_download("HGDP+1KG ancestry reference")
        except DownloadRequired as error:
            message = str(error)
        else:
            raise AssertionError("Expected DownloadRequired")
    assert "https://wgse.bio/wgsextract-cli/docs/privacy.html" in message


def test_github_slug_matches_markdown_heading_anchors() -> None:
    counts: dict[str, int] = {}
    assert (
        github_slug("Privacy and network access", counts)
        == "privacy-and-network-access"
    )
    assert github_slug("What's new in `v0.8`?", counts) == "whats-new-in-v08"
    assert (
        github_slug("DeepVariant `postprocess_variants`", counts)
        == "deepvariant-postprocess_variants"
    )
    assert (
        github_slug("Privacy and network access", counts)
        == "privacy-and-network-access-1"
    )


def test_build_docs_html_renders_cli_and_gui_docs_with_rewritten_links(
    _rendered_docs: tuple[Path, tuple[Path, ...]],
) -> None:
    site_dir, written = _rendered_docs
    assert written

    cli_index = site_dir / "docs/index.html"
    cli_privacy = site_dir / "docs/privacy.html"
    app_index = site_dir / "app/docs/index.html"
    app_privacy = site_dir / "app/docs/privacy.html"
    app_arch = site_dir / "app/devdocs/architecture.html"

    for path in (cli_index, cli_privacy, app_index, app_privacy, app_arch):
        assert path.is_file(), f"Missing rendered HTML: {path}"

    cli_index_html = cli_index.read_text(encoding="utf-8")
    assert 'href="privacy.html"' in cli_index_html
    assert 'href="../app/docs/index.html"' in cli_index_html
    assert 'href="advanced-analysis.html"' in cli_index_html
    assert 'href="../readme.html#quick-start"' in cli_index_html
    assert (
        'rel="canonical" href="https://wgse.bio/wgsextract-cli/docs/index.html"'
        in cli_index_html
    )

    app_index_html = app_index.read_text(encoding="utf-8")
    assert 'href="../../docs/advanced-analysis.html"' in app_index_html
    assert 'href="modes.html"' in app_index_html
    assert 'href="reference-data.html"' in app_index_html
    assert 'href="reference-genomes.html"' in app_index_html
    assert 'href="tools.html"' in app_index_html
    assert 'href="settings.html"' in app_index_html
    assert 'href="privacy.html"' in app_index_html
    assert 'src="readme-screenshot.png"' in app_index_html
    assert (site_dir / "app/docs/readme-screenshot.png").is_file()

    app_arch_html = app_arch.read_text(encoding="utf-8")
    assert 'id="privacy-and-network-boundary"' in app_arch_html
    assert 'href="../docs/privacy.html"' in app_arch_html
    assert 'href="../../docs/privacy.html"' in app_arch_html

    dv_arm64_html = (site_dir / "docs/deepvariant-arm64.html").read_text(
        encoding="utf-8"
    )
    assert (
        'href="resource_estimates.html#deepvariant-postprocess_variants"'
        in dv_arm64_html
    )
    res_est_html = (site_dir / "docs/resource_estimates.html").read_text(
        encoding="utf-8"
    )
    assert 'id="deepvariant-postprocess_variants"' in res_est_html

    # Every relative link to a rendered doc or doc image must resolve to a generated file.
    missing_targets: list[str] = []
    resolved_site = site_dir.resolve()
    for html_file in written:
        content = html_file.read_text(encoding="utf-8")
        for attr in re.findall(r'(?:href|src)="([^"]+)"', content):
            if attr.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target_part = attr.split("#", 1)[0]
            if not target_part or target_part.endswith("assets/site.css"):
                continue
            # Top-level landing pages (index.html, install.html, etc.) are built by build_site.py;
            # the mockups preview is added by the Pages workflow from the mockups/v2 branch.
            resolved = (html_file.parent / target_part).resolve()
            rel = resolved.relative_to(resolved_site).as_posix()
            if "/" not in rel or rel in {
                "app/index.html",
                "app/architecture.html",
                "app/wgsextract.html",
                "app/docs.html",
                "app/whats-different.html",
                "app/mockups/preview/v2/index.html",
            }:
                continue
            if not resolved.is_file():
                missing_targets.append(f"{html_file.relative_to(site_dir)} -> {attr}")
    assert missing_targets == []


def test_1726_every_emitted_coded_error_has_a_published_anchor(
    _rendered_docs: tuple[Path, tuple[Path, ...]],
) -> None:
    site_dir, _written = _rendered_docs
    errors = [ResultError("usage", ""), ResultError("missing_dependency", "")]
    errors.extend(ResultError("failure", "", code) for code in ERROR_CODES)
    urls = {error.doc_url for error in errors}
    urls.update(ResultWarning(code, "").doc_url for code in DOCUMENTED_WARNINGS)
    for url in urls:
        assert url is not None
        parts = urlsplit(url)
        assert parts.path.startswith("/wgsextract-cli/")
        page = site_dir / parts.path.removeprefix("/wgsextract-cli/")
        html = page.read_text(encoding="utf-8")
        assert f'id="{parts.fragment}"' in html, url
        assert f'rel="canonical" href="{url.partition("#")[0]}"' in html, url
