"""Resolve published URLs and check local links, fragments and offline assets."""

from __future__ import annotations

import posixpath
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from scripts.site_layout import BASE_URL

REDIRECTS = {
    "install.html": "guides/install-command-line.html",
    "gui.html": "get.html#app",
    "cli.html": "guides/command-line.html",
    "workflows.html": "guides/workflows.html",
    "wgs-guide.html": "guides/genome-files.html",
    "reference.html": "guides/reference.html",
    "commands.html": "commands/index.html",
    "api.html": "reference/api.html",
    "configuration.html": "reference/configuration.html",
    "certification.html": "reference/certification.html",
    "docs/diploid-consensus-fasta.html": "docs/consensus-fasta.html",
    "app/index.html": "get.html",
    "app/docs.html": "docs.html",
    "app/wgsextract.html": "guides/desktop-app-history.html",
    "app/architecture.html": "guides/desktop-app-architecture.html",
    "app/whats-different.html": "about.html",
}


def redirect(name: str, target: str) -> str:
    href = posixpath.relpath(target, posixpath.dirname(name))
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>WGS Extract</title>
<link rel="canonical" href="{BASE_URL}/{target}">
<script>
const destination = new URL("{href}", location.href);
destination.search = location.search;
if (location.hash) destination.hash = location.hash;
location.replace(destination.href);
</script>
<meta http-equiv="refresh" content="0; url={href}">
</head><body><a href="{href}">Continue to WGS Extract</a></body></html>
'''


def published_link(href: str, source: str) -> str | None:
    """Point absolute links in repository Markdown at the local copy of the site."""
    url = urlsplit(href)
    if url.netloc not in (
        "wgse.bio",
        "wgsextract.github.io",
    ) or not url.path.startswith("/wgsextract-cli/"):
        return None
    name = url.path.removeprefix("/wgsextract-cli/")
    if not name or name.endswith("/"):
        name += "index.html"
    target, _, anchor = REDIRECTS.get(name, name).partition("#")
    path = posixpath.relpath(target, posixpath.dirname(source))
    return url._replace(
        scheme="", netloc="", path=path, fragment=url.fragment or anchor
    ).geturl()


class PageLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.links: list[tuple[str, bool]] = []
        self.redirect = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value for key, value in attrs if value is not None}
        if anchor := values.get("id"):
            self.ids.add(anchor)
        if values.get("http-equiv", "").lower() == "refresh":
            match = re.search(
                r"[;,]\s*url\s*=\s*(.*)", values.get("content", ""), re.IGNORECASE
            )
            if match:
                self.redirect = match[1].strip().strip("\"'")
                self.links.append((self.redirect, False))
        if href := values.get("href"):
            self.links.append((href, tag != "a" and values.get("rel") != "canonical"))
        if src := values.get("src"):
            self.links.append((src, True))
        for candidate in values.get("srcset", "").split(","):
            if candidate.strip():
                self.links.append((candidate.split()[0], True))


def check_links(
    root: Path, legacy: tuple[str, ...] = (), *, docs_only: bool = False
) -> list[str]:
    """Return errors without doing any network I/O, including for canonical URLs."""
    pages: dict[str, PageLinks] = {}
    for path in sorted(root.rglob("*.html")):
        name = path.relative_to(root).as_posix()
        if name.startswith("app/mockups/"):
            continue  # Separate preview tree added after the site build.
        parser = PageLinks()
        parser.feed(path.read_text(encoding="utf-8"))
        parser.close()
        pages[name] = parser
    for path in sorted(root.rglob("*.css")):
        name = path.relative_to(root).as_posix()
        if name.startswith("app/mockups/"):
            continue
        parser = PageLinks()
        for url in re.findall(
            r"""url\(["']?([^"')]+)""", path.read_text(encoding="utf-8")
        ):
            parser.links.append((url, True))
        pages[name] = parser
    if "index.html" not in pages:
        return ["Missing index.html"]
    pages["index.html"].links.extend((url, False) for url in legacy)
    errors = []
    for source, page in pages.items():
        for href, resource in page.links:
            url = urlsplit(href)
            link_path = unquote(url.path)
            if url.scheme or url.netloc:
                if resource and url.scheme != "data":
                    errors.append(f"{source} loads {href}")
                    continue
                if url.netloc not in (
                    "wgse.bio",
                    "wgsextract.github.io",
                ) or not link_path.startswith("/wgsextract-cli/"):
                    continue
                target = posixpath.normpath(link_path.removeprefix("/wgsextract-cli/"))
            else:
                target = (
                    posixpath.normpath(
                        posixpath.join(posixpath.dirname(source), link_path)
                    )
                    if link_path
                    else source
                )
            if link_path.endswith("/"):
                target = posixpath.normpath(posixpath.join(target, "index.html"))
            if docs_only and target.startswith("learn/"):
                continue  # Only the full Node build renders Learn pages and anchors.
            if target.startswith(("../", "/")) or not (root / target).is_file():
                errors.append(f"{source} -> {href} (missing file)")
                continue
            if target in pages and pages[target].redirect:
                if page.redirect:
                    errors.append(f"{source} -> {href} (chained redirect)")
                dest = urlsplit(pages[target].redirect)
                target = posixpath.normpath(
                    posixpath.join(posixpath.dirname(target), dest.path)
                )
            if (
                url.fragment
                and target.endswith(".html")
                and (
                    target not in pages
                    or unquote(url.fragment) not in pages[target].ids
                )
            ):
                errors.append(f"{source} -> {href} (missing anchor in {target})")
    return errors
