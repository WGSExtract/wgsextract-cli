#!/usr/bin/env python3
"""Build the WGS Extract website, including the app's Learn pages and CLI references."""

from __future__ import annotations

import argparse
import html
import posixpath
import re
import shutil
import sys
from collections.abc import Iterable, Iterator
from itertools import batched, chain
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in {None, ""}:
    sys.path.insert(0, str(ROOT))

from scripts.build_docs_html import build_docs_html  # noqa: E402
from scripts.site_layout import REPO, doc_page, page  # noqa: E402
from scripts.site_learn import build_learn  # noqa: E402
from scripts.site_links import REDIRECTS, check_links, redirect  # noqa: E402
from scripts.site_markdown import (  # noqa: E402
    parse_front_matter,
    render_inline,
    render_markdown,
    require,
)
from scripts.site_references import (  # noqa: E402
    REFERENCE_PAGES,
    command_cards,
    command_pages,
    reference_html,
)
from scripts.site_source_validation import PUBLISHED_VERSION_ANCHOR  # noqa: E402

SOURCE = ROOT / "site_src"
DEFAULT_OUTPUT = ROOT / "site"


def _icon(match: re.Match[str]) -> str:
    name = match[1] + ".svg"
    local = SOURCE / "icons" / name
    if local.is_file():
        return local.read_text(encoding="utf-8").strip()
    svg = (ROOT / "gui/next/src/icons/wgse" / name).read_text(encoding="utf-8")
    return svg.strip().replace(
        "<svg ", '<svg class="icon" aria-hidden="true" focusable="false" ', 1
    )


def release_lists(source: Path, published: str) -> tuple[str, str]:
    """Keep the dated 0.17.2 summary intact and exclude unpublished candidates."""
    notes = {
        path.stem[1:]: f"docs/release-notes/{path.stem}.html"
        for path in (source.parent / "docs/release-notes").glob("v*.md")
        if re.fullmatch(r"v\d+\.\d+\.\d+", path.stem)
    }
    notes.setdefault(published, f"{REPO}/releases/tag/v{published}")

    def numbers(version: str) -> tuple[int, ...]:
        return tuple(map(int, version.split(".")))

    newer = []
    earlier = []
    for version in sorted(notes, key=numbers, reverse=True):
        if numbers(version) > numbers(published):
            continue
        href = notes[version]
        if numbers(version) > (0, 17, 2):
            newer.append(f'''<article class="release" id="v{version}">
<h2>Version {version}</h2>
<p class="release-links"><a href="{href}">Full release notes</a> · <a href="get.html">Get WGS Extract</a></p>
</article>''')
        elif numbers(version) < (0, 17, 0):
            # The template explains that 0.17.0 and 0.17.1 shipped in 0.17.2.
            earlier.append(f'<a href="{href}">{version}</a>')
    rows = (
        "<li>" + " · ".join(row) + "</li>" for row in batched(earlier, 7, strict=False)
    )
    return "\n".join(newer), "\n".join(rows)


def landing_pages(source: Path = SOURCE) -> Iterator[tuple[str, str]]:
    pins = PUBLISHED_VERSION_ANCHOR.findall(
        (source / "get.html").read_text(encoding="utf-8")
    )
    if len(pins) != 1:
        raise ValueError("Expected one published release in get.html")
    version = pins[0]
    newer, earlier = release_lists(source, version)
    scripts = {"index.html": ("home.js",), "get.html": ("get.js",)}
    for path in sorted(source.glob("*.html")):
        meta, body = parse_front_matter(path.read_text(encoding="utf-8"))
        body = re.sub(r"\{\{icon:([a-z-]+)\}\}", _icon, body)
        body = (
            body.replace("{{version}}", version)
            .replace("{{newer_releases}}", newer)
            .replace("{{earlier_releases}}", earlier)
            .replace(
                "{{current_release}}",
                "The current release. " if version == "0.17.2" else "",
            )
        )
        yield (
            path.name,
            page(
                path.name,
                require(meta, "title"),
                require(meta, "description"),
                body,
                scripts=scripts.get(path.name, ()),
            ),
        )


def built_pages() -> Iterator[tuple[str, str]]:
    yield from landing_pages()
    seen = set()
    for path in sorted(SOURCE.glob("*.md")):
        meta, markdown = parse_front_matter(path.read_text(encoding="utf-8"))
        name = require(meta, "output")
        if name in seen or not re.fullmatch(
            r"(?:guides/|reference/|commands/)?[a-z-]+\.html", name
        ):
            raise ValueError(f"Invalid or duplicate site output: {name}")
        seen.add(name)
        heading = require(meta, "heading")
        crumbs = [("docs.html", "Docs")]
        if name == "about.html":
            crumbs = [("index.html", "Home")]
        elif name == "guides/install-command-line.html":
            crumbs = [("get.html", "Get WGS Extract")]
        elif name.startswith("guides/desktop-app-"):
            crumbs.append(("docs.html#developers", "For developers"))
        elif name.startswith("reference/"):
            crumbs.append(("docs.html#reference", "Reference"))
        if name == "commands/index.html":
            yield from command_pages(heading, require(meta, "description"))
            continue
        body = f'<p class="doc-lede">{render_inline(require(meta, "lede"))}</p>\n'
        if name in REFERENCE_PAGES:
            body += reference_html(posixpath.basename(name), ROOT)
        else:
            if name == "guides/command-line.html":
                markdown = command_cards(markdown)
            body += render_markdown(markdown)
        yield (
            name,
            doc_page(
                name,
                heading,
                f"<h1>{html.escape(heading)}</h1>\n{body}",
                name if name == "about.html" else crumbs[0][0],
                crumbs,
                require(meta, "description"),
            ),
        )
    if missing := REFERENCE_PAGES - seen:
        raise ValueError(f"Missing sources for generated references: {sorted(missing)}")


GROUPS = {
    "": "Main pages",
    "guides/": "Guides",
    "learn/": "Learn",
    "commands/": "Command reference",
    "reference/": "Reference",
    "docs/release-notes/": "Release notes",
    "docs/": "Command-line topic guides and developer docs",
    "app/docs/": "Desktop app guide",
    "app/devdocs/": "Desktop app developer docs",
    "app/": "Desktop app",
}


def all_pages(pages: dict[str, str]) -> str:
    groups: dict[str, list[tuple[str, str]]] = {key: [] for key in GROUPS}
    for name, title in pages.items():
        prefix = max((key for key in GROUPS if name.startswith(key)), key=len)
        groups[prefix].append((title, name))
    parts = [
        "<h1>All pages</h1>",
        f'<p class="doc-lede">Every page on this site, grouped by where it lives. {len(pages)} pages.</p>',
    ]
    for prefix, items in groups.items():
        if not items:
            continue
        parts.append(
            f'<details><summary>{GROUPS[prefix]} · {len(items)}</summary><ul class="index-list">'
        )
        for title, name in sorted(items, key=lambda item: item[0].casefold()):
            parts.append(
                f'<li><a href="{html.escape(name)}">{html.escape(title)}</a></li>'
            )
        parts.append("</ul></details>")
    return doc_page(
        "all-pages.html",
        "All pages",
        "\n".join(parts),
        "docs.html",
        [("docs.html", "Docs")],
    )


def write_site(output: Path, rendered: Iterable[tuple[str, str]]) -> None:
    output = output.resolve()
    shutil.copytree(SOURCE / "static", output, dirs_exist_ok=True)
    pages: dict[str, str] = {}

    def record(name: str, content: str) -> None:
        if name in pages or name in REDIRECTS or name == "all-pages.html":
            raise ValueError(f"Duplicate site output: {name}")
        title = content.split("<title>", 1)[1].split("</title>", 1)[0]
        pages[name] = html.unescape(title.removesuffix(" | WGS Extract"))

    for path in build_docs_html(ROOT, output):
        record(
            path.relative_to(output).as_posix(),
            path.read_text(encoding="utf-8"),
        )
    for name, content in rendered:
        record(name, content)
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    (output / "all-pages.html").write_text(all_pages(pages), encoding="utf-8")
    for name, target in REDIRECTS.items():
        (output / name).write_text(redirect(name, target), encoding="utf-8")
    print(f"Built {len(pages) + 1} pages and {len(REDIRECTS)} redirects in {output}.")


def check_site(output: Path, *, docs_only: bool = False) -> None:
    legacy = tuple(
        (ROOT / "tests/fixtures/site_urls_2871.txt")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    if errors := check_links(output, legacy, docs_only=docs_only):
        raise SystemExit("\n".join(errors))
    print(f"Checked site links and {len(legacy)} previous URLs.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check the built site, including links published before unification.",
    )
    args = parser.parse_args()
    if args.check and args.output == DEFAULT_OUTPUT:
        if args.output.is_symlink() or args.output.is_junction():
            parser.error(
                "Cannot rebuild a linked site directory; choose a fresh --output"
            )
        if args.output.is_dir():
            shutil.rmtree(args.output)
    elif args.check and args.output.exists() and any(args.output.iterdir()):
        parser.error(
            "--check requires an empty output directory; choose a fresh --output"
        )
    write_site(args.output, chain(built_pages(), build_learn(args.output)))
    if args.check:
        check_site(args.output)


if __name__ == "__main__":
    main()
