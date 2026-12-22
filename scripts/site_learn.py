"""Render the desktop app's Learn components into the shared site layout."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from scripts.site_layout import page

ROOT = Path(__file__).resolve().parents[1]
NEXT = ROOT / "gui/next"
SOURCE = ROOT / "site_src"


def theme_tokens() -> str:
    """Use system preference for the app's light and dark diagram colours."""
    css = (NEXT / "src/styles/v2-tokens.css").read_text(encoding="utf-8")

    def theme(name: str) -> str:
        match = re.search(rf'\[data-theme="{name}"\]\s*\{{(.*?)\n\}}', css, re.S)
        if not match:
            raise ValueError(f"Missing Learn theme: {name}")
        return re.sub(r"^\s*color-scheme:[^;]*;", "", match[1], flags=re.M)

    return f":root {{{theme('light')}\n}}\n@media (prefers-color-scheme: dark) {{\n  :root {{{theme('dark')}\n  }}\n}}\n"


def build_learn(output: Path) -> Iterator[tuple[str, str]]:
    out = output.resolve() / "learn"
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as temp:
        fragments = Path(temp) / "learn.json"
        subprocess.run(
            [
                "node",
                "scripts/build-learn-site.mjs",
                str(fragments),
                "--client-dir",
                str(out),
            ],
            cwd=NEXT,
            check=True,
        )
        pages: list[dict[str, Any]] = json.loads(fragments.read_text(encoding="utf-8"))[
            "pages"
        ]
    styles = [theme_tokens(), (SOURCE / "learn-tokens.css").read_text(encoding="utf-8")]
    styles.extend(
        (NEXT / "src/routes/learn" / name).read_text(encoding="utf-8")
        for name in ("learn.css", "diagrams.css")
    )
    styles.extend(dict.fromkeys(css for lesson in pages for css in lesson["css"]))
    styles.append((SOURCE / "learn.css").read_text(encoding="utf-8"))
    (out / "learn.css").write_text("\n".join(styles), encoding="utf-8")
    for lesson in pages:
        rel = f"learn/{lesson['path']}"
        crumbs = '<a href="../index.html">Home</a> / '
        if lesson["path"] != "index.html":
            crumbs += '<a href="index.html">Learn</a> / '
        content = lesson["body"]
        if lesson["path"] == "glossary.html":
            # The glossary is its own page on the site, so its section heading is the page heading.
            content = re.sub(
                r'<h2 id="glossary-title"([^>]*)>(.*?)</h2>',
                r'<h1 id="glossary-title"\1>\2</h1>',
                content,
                count=1,
            )
        if not content.lstrip().startswith('<div class="learn'):
            content = f'<div class="learn">{content}</div>'
        body = f"""    <div class="wrap learn-wrap">
      <nav class="breadcrumb" aria-label="Breadcrumb">{crumbs}<span aria-current="page">{escape(lesson["title"])}</span></nav>
{content}
    </div>"""
        yield (
            rel,
            page(
                rel,
                lesson["title"],
                lesson["description"],
                body,
                current="learn/index.html",
                scripts=tuple(lesson["scripts"]),
                stylesheet="learn.css",
            ),
        )
