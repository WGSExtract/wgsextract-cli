"""Render the documentation derived from the CLI, API and settings."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from html import escape
from pathlib import Path
from typing import Any

from scripts.site_layout import doc_page

DOCS_URL = "https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/"
REFERENCE_PAGES = frozenset(
    {
        "reference/api.html",
        "commands/index.html",
        "reference/configuration.html",
        "reference/certification.html",
    }
)
_REPO_DOC_LINK = re.compile(r"\]\(([\w-]+\.md(?:#[\w-]+)?)\)")
_GENERATED_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def command_cards(body: str) -> str:
    from wgsextract_cli.cli.help import render_site_commands

    marker = "<!-- command cards -->"
    if body.count(marker) != 1:
        raise ValueError(f"CLI site source must contain exactly one {marker}")
    return body.replace(
        marker,
        render_site_commands()
        .rstrip()
        .replace("(commands.html)", "(../commands/index.html)"),
    )


# Published bookmarks stay on the renamed command's row (#2884, #3074).
_RENAMED_CERTIFICATION_ANCHORS = {
    "consensus cfasta": "consensus-dfasta",
    "library examples list": "library-examples",
    "library facts show": "library-facts",
    "tools get": "tools-install",
}


def _certification_row(match: re.Match[str]) -> str:
    command = match[1]
    slug = command.replace(" ", "-")
    old = _RENAMED_CERTIFICATION_ANCHORS.get(command)
    alias = f' id="command-{old}"' if old else ""
    return f'<tr id="command-{slug}">\n<td{alias}><code>{command}</code>'


def reference_html(output_name: str, root: Path) -> str:
    from markdown_it import MarkdownIt

    if output_name == "api.html":
        from scripts.gen_api_docs import render as render_api

        text = render_api()
    elif output_name == "configuration.html":
        from scripts.gen_config_docs import render as render_config

        text = render_config(root / "docs" / "data" / "configuration-guide.md")
    elif output_name == "certification.html":
        from scripts.site_certification import render

        text = render()
    else:
        raise ValueError(f"Unknown reference page: {output_name}")
    # Page metadata supplies the h1; the Markdown contains the rest of the page.
    body = _GENERATED_COMMENT.sub("", text.partition("\n")[2])
    body = _REPO_DOC_LINK.sub(rf"]({DOCS_URL}\1)", body)
    rendered: str = (
        MarkdownIt("commonmark", {"html": False}).enable("table").render(body)
    )
    if output_name == "certification.html":
        rendered = re.sub(
            r"<tr>\n<td><code>([a-z0-9 -]+)</code>",
            _certification_row,
            rendered,
        )
    rendered = rendered.replace("<table>", '<div class="table-wrap"><table>').replace(
        "</table>", "</table></div>"
    )
    return rendered


def _options(options: list[dict[str, Any]]) -> str:
    rows = []
    for option in options:
        flags = ", ".join(option.get("flags", [])) or option["metavar"]
        if option.get("choices"):
            flags += " {" + ", ".join(option["choices"]) + "}"
        elif option.get("flags") and option["type"] != "flag":
            flags += " " + option["dest"].upper()
        rows.append(
            f"<dt><code>{escape(flags)}</code></dt><dd>{escape(option['help'])}</dd>"
        )
    return '<dl class="options">' + "\n".join(rows) + "</dl>"


def _command_page(command: dict[str, Any], evidence: dict[str, Any]) -> str:
    name = escape(command["path"])
    slug = name.replace(" ", "-")
    parts = [
        f"<h1><code>wgsextract {name}</code></h1>",
        f'<p class="doc-lede">{escape(command["summary"])}</p>',
        f"<h2>Usage</h2><pre><code>usage: {escape(command['usage'])}</code></pre>",
    ]
    for advanced, heading in (
        (False, "Options and arguments"),
        (True, "Advanced options"),
    ):
        options = [
            option
            for option in command["options"]
            if option.get("advanced", False) == advanced
        ]
        if options:
            parts.extend([f"<h2>{heading}</h2>", _options(options)])
    parts.append('<p><a href="index.html#global">Global options</a></p>')
    if command["examples"]:
        parts.append("<h2>Examples</h2>")
        parts.extend(
            f"<pre><code>{escape(example)}</code></pre>"
            for example in command["examples"]
        )
    if command["outputs"]:
        parts.append(f"<h2>Output</h2><p>{escape(command['outputs'])}</p>")
    for key, heading in (
        ("tools", "Required tools"),
        ("optional_tools", "Optional tools"),
    ):
        if command.get(key):
            parts.append(f"<h2>{heading}</h2><p>{escape(', '.join(command[key]))}</p>")
    parts.append(
        f'<h2>Certification</h2><p><a href="../reference/certification.html#command-{slug}">{escape(command["certification"])}</a>: {escape(evidence["summary"])}</p>'
    )
    for url in evidence["links"]:
        parts.append(f'<a href="{escape(url)}">Test evidence</a>')
    parts.append(
        f'<p class="doc-source">Generated from <code>wgsextract {name} --help</code>.</p>'
    )
    return doc_page(
        f"commands/{slug}.html",
        f"wgsextract {name}",
        "\n".join(parts),
        "docs.html",
        [("docs.html", "Docs"), ("commands/index.html", "Command reference")],
    )


def command_pages(heading: str, description: str) -> Iterator[tuple[str, str]]:
    """Use the full structured help index rather than parsing wrapped terminal text."""
    from wgsextract_cli.cli.help import (
        TIER_TITLES,
        command_index,
        global_options_json,
        index_json,
    )
    from wgsextract_cli.cli.parser import build_parser
    from wgsextract_cli.commands.registry import TIERS
    from wgsextract_cli.core.config import settings_suspended

    with settings_suspended():
        parser = build_parser()[0]
        index = json.loads(
            index_json(command_index(parser), global_options_json(parser))
        )
    parts = [
        f"<h1>{escape(heading)}</h1>",
        '<p class="doc-lede">Every <code>wgsextract</code> command, grouped the way <code>wgsextract --help</code> groups them.</p>',
    ]
    for tier in TIERS:
        groups: dict[str, list[str]] = {}
        for command in index["commands"]:
            if command["tier"] != tier:
                continue
            name = command["path"]
            filename = name.replace(" ", "-") + ".html"
            yield (
                "commands/" + filename,
                _command_page(command, index["certification_evidence"][name]),
            )
            groups.setdefault(name.split()[0], []).append(
                f'<tr><th scope="row"><a href="{filename}"><code>{escape(name)}</code></a></th><td>{escape(command["summary"])}</td></tr>'
            )
        parts.append(f"<h2>{escape(TIER_TITLES[tier])}</h2>")
        for family, rows in groups.items():
            label = "command" if len(rows) == 1 else "commands"
            parts.append(
                f'<details><summary><code>{escape(family)}</code> · {len(rows)} {label}</summary><table class="commands"><tbody>'
            )
            parts.extend(rows)
            parts.append("</tbody></table></details>")
    parts.append(
        '<h2 id="global">Global options</h2><p>Accepted before or after any command. <code>wgsextract --help</code> lists them all.</p>'
    )
    parts.append(_options(index["global_options"]))
    yield (
        "commands/index.html",
        doc_page(
            "commands/index.html",
            heading,
            "\n".join(parts),
            "docs.html",
            [("docs.html", "Docs")],
            description,
        ),
    )
