"""Guide Markdown, shared front matter and abbreviation titles."""

from __future__ import annotations

import html
import re
import shlex
import tomllib
from pathlib import Path

ABBR_FILE = Path(__file__).resolve().parents[1] / "site_src/abbr.toml"


def load_site_config() -> tuple[dict[str, str], dict[str, str]]:
    if not ABBR_FILE.is_file():
        return {}, {}
    data = tomllib.loads(ABBR_FILE.read_text(encoding="utf-8"))

    def read_string_table(name: str) -> dict[str, str]:
        table = data.get(name, {})
        if not isinstance(table, dict):
            raise ValueError(f"{ABBR_FILE} section [{name}] must be a table")
        return {
            str(label): str(value)
            for label, value in table.items()
            if str(label).strip() and str(value).strip()
        }

    return read_string_table("abbreviations"), read_string_table("links")


def build_label_pattern(labels: set[str]) -> re.Pattern[str] | None:
    if not labels:
        return None
    return re.compile(
        r"(?<![\w-])("
        + "|".join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
        + r")(?![\w-])"
    )


ABBREVIATIONS, LINKS = load_site_config()
AUTOMARK_PATTERN = build_label_pattern(set(ABBREVIATIONS) | set(LINKS))


def parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("Markdown source must start with front matter")

    metadata: dict[str, str] = {}
    index = 1
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition(":")
        if not separator:
            raise ValueError(f"Invalid front matter line: {line}")
        metadata[key.strip()] = unquote_front_matter_value(value.strip())
    else:
        raise ValueError("Unterminated front matter")

    return metadata, "\n".join(lines[index:]).strip()


def unquote_front_matter_value(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return bytes(value[1:-1], "utf-8").decode("unicode_escape")
    return value


def require(metadata: dict[str, str], key: str) -> str:
    value = metadata.get(key, "")
    if not value:
        raise ValueError(f"Missing required front matter key: {key}")
    return value


def render_markdown(markdown: str) -> str:
    lines = markdown.splitlines()
    renderer = MarkdownRenderer(lines)
    return renderer.render()


class MarkdownRenderer:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.index = 0
        self.output: list[str] = []
        self.paragraph: list[str] = []
        self.closers: list[str] = []

    def render(self) -> str:
        while self.index < len(self.lines):
            line = self.lines[self.index]
            stripped = line.strip()
            if not stripped:
                self.flush_paragraph()
                self.index += 1
            elif stripped == ":::":
                self.flush_paragraph()
                if not self.closers:
                    raise ValueError("Unexpected container close")
                self.output.append(self.closers.pop())
                self.index += 1
            elif stripped == "::: raw":
                self.flush_paragraph()
                self.output.append(self.read_raw_block())
            elif stripped.startswith(":::"):
                self.flush_paragraph()
                self.open_container(stripped[3:].strip())
                self.index += 1
            elif stripped.startswith("```"):
                self.flush_paragraph()
                self.output.append(self.read_code_block())
            elif heading := parse_heading(stripped):
                self.flush_paragraph()
                level, text = heading
                self.output.append(f"<h{level}>{render_inline(text)}</h{level}>")
                self.index += 1
            elif stripped.startswith("- "):
                self.flush_paragraph()
                self.output.append(self.read_list())
            elif is_table_start(self.lines, self.index):
                self.flush_paragraph()
                self.output.append(self.read_table())
            elif shortcode := render_shortcode(stripped):
                self.flush_paragraph()
                self.output.append(shortcode)
                self.index += 1
            elif is_raw_html(stripped):
                self.flush_paragraph()
                self.output.append(add_abbreviations_to_html(line))
                self.index += 1
            else:
                self.paragraph.append(stripped)
                self.index += 1

        self.flush_paragraph()
        if self.closers:
            raise ValueError("Unclosed containers in Markdown source")
        return "\n".join(self.output)

    def flush_paragraph(self) -> None:
        if self.paragraph:
            text = " ".join(self.paragraph)
            self.output.append(f"<p>{render_inline(text)}</p>")
            self.paragraph = []

    def open_container(self, spec: str) -> None:
        opener, closer = render_container(spec)
        self.output.append(opener)
        self.closers.append(closer)

    def read_code_block(self) -> str:
        self.index += 1
        code_lines: list[str] = []
        while self.index < len(self.lines):
            line = self.lines[self.index]
            self.index += 1
            if line.strip().startswith("```"):
                return (
                    f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>"
                )
            code_lines.append(line)
        raise ValueError("Unterminated code block")

    def read_raw_block(self) -> str:
        self.index += 1
        raw_lines: list[str] = []
        while self.index < len(self.lines):
            line = self.lines[self.index]
            self.index += 1
            if line.strip() == ":::":
                return add_abbreviations_to_html("\n".join(raw_lines))
            raw_lines.append(line)
        raise ValueError("Unterminated raw block")

    def read_list(self) -> str:
        items: list[str] = []
        while self.index < len(self.lines):
            stripped = self.lines[self.index].strip()
            if not stripped.startswith("- "):
                break
            items.append(f"<li>{render_inline(stripped[2:].strip())}</li>")
            self.index += 1
        return "<ul>\n" + "\n".join(items) + "\n</ul>"

    def read_table(self) -> str:
        header = split_table_row(self.lines[self.index])
        self.index += 2
        rows: list[list[str]] = []
        while self.index < len(self.lines):
            stripped = self.lines[self.index].strip()
            if not stripped.startswith("|"):
                break
            rows.append(split_table_row(stripped))
            self.index += 1

        header_html = "".join(f"<th>{render_inline(cell)}</th>" for cell in header)
        body_rows = [
            "<tr>"
            + "".join(f"<td>{render_inline(cell)}</td>" for cell in row)
            + "</tr>"
            for row in rows
        ]
        return (
            "<table>\n"
            f"<thead><tr>{header_html}</tr></thead>\n"
            "<tbody>\n" + "\n".join(body_rows) + "\n</tbody>\n"
            "</table>"
        )


def parse_heading(line: str) -> tuple[int, str] | None:
    match = re.match(r"^(#{1,3})\s+(.+)$", line)
    if not match:
        return None
    return len(match.group(1)), match.group(2)


def is_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    current = lines[index].strip()
    separator = lines[index + 1].strip()
    return current.startswith("|") and bool(re.match(r"^\|[\s:-]+\|", separator))


def split_table_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def is_raw_html(line: str) -> bool:
    return line.startswith("<") and line.endswith(">")


def render_shortcode(line: str) -> str | None:
    match = re.match(r"^\{\{\s*([a-z-]+):\s*(.*?)\s*\}\}$", line)
    if not match:
        return None
    name, value = match.groups()
    if name in ("lede", "text", "tag"):
        return f"<p>{render_inline(value)}</p>"
    if name == "link":
        label, href, _ = value.split("|")
        return f'<a href="{escape_attr(href)}">{html.escape(label)}</a>'
    if name == "node-text":
        title, text = value.split("|")
        return f"<p><strong>{render_inline(title)}</strong> {render_inline(text)}</p>"
    raise ValueError(f"Unknown shortcode: {name}")


def render_container(spec: str) -> tuple[str, str]:
    # Older guide sources and generated command cards use presentation-only
    # containers. Keep the section targets but let the content flow as prose.
    name, *args = shlex.split(spec)
    if name == "section":
        anchor = next((v[3:] for v in args if v.startswith("id=")), "")
        return (
            f'<section id="{escape_attr(anchor)}">' if anchor else "<section>"
        ), "</section>"
    if name in {
        "wrap",
        "block",
        "split",
        "grid",
        "section-head",
        "steps",
        "step",
        "card",
        "code-panel",
        "table-wrap",
        "callout",
        "guide-panel",
        "timeline",
        "node",
    }:
        return "", ""
    raise ValueError(f"Unknown container: {name}")


def render_inline(text: str) -> str:
    safe_tokens: list[str] = []

    def stash_token(token: str) -> str:
        safe_tokens.append(token)
        return f"\x00{len(safe_tokens) - 1}\x00"

    def stash_code(match: re.Match[str]) -> str:
        return stash_token(f"<code>{html.escape(match.group(1))}</code>")

    text = re.sub(r"`([^`]+)`", stash_code, text)
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)(\{([^}]+)\})?", replace_link, text)
    text = add_abbreviations_to_html(text)

    for index, token in enumerate(safe_tokens):
        text = text.replace(f"\x00{index}\x00", token)
    return text


def add_auto_markup(text: str) -> str:
    if AUTOMARK_PATTERN is None:
        return text

    def replace(match: re.Match[str]) -> str:
        label = match.group(1)
        if label in LINKS:
            href = LINKS[label]
            tooltip_attrs = render_tooltip_attrs(label)
            return (
                f'<a class="term-link" href="{escape_attr(href)}"{tooltip_attrs}>'
                f"{label}</a>"
            )
        if label in ABBREVIATIONS:
            return f"<abbr{render_tooltip_attrs(label)}>{label}</abbr>"
        return label

    return AUTOMARK_PATTERN.sub(replace, text)


def add_abbreviations_to_html(raw_html: str) -> str:
    if AUTOMARK_PATTERN is None:
        return raw_html

    pieces = re.split(r"(<[^>]+>)", raw_html)
    output: list[str] = []
    skip_depth = 0
    skipped_tags = {"a", "abbr", "code", "pre", "script", "style"}
    tag_pattern = re.compile(r"^</?\s*([a-zA-Z0-9-]+)")

    for piece in pieces:
        if not piece:
            continue
        if piece.startswith("<") and piece.endswith(">"):
            match = tag_pattern.match(piece)
            if match:
                tag_name = match.group(1).lower()
                is_end = piece.startswith("</")
                is_self_closing = piece.endswith("/>")
                if tag_name in skipped_tags:
                    if is_end:
                        skip_depth = max(0, skip_depth - 1)
                    elif not is_self_closing:
                        skip_depth += 1
            output.append(piece)
        elif skip_depth:
            output.append(piece)
        else:
            output.append(add_auto_markup(piece))

    return "".join(output)


def replace_link(match: re.Match[str]) -> str:
    label = match.group(1)
    href = html.unescape(match.group(2))
    attr_text = match.group(4) or ""
    classes = " ".join(part[1:] for part in attr_text.split() if part.startswith("."))
    class_attr = f' class="{escape_attr(classes)}"' if classes else ""
    return (
        f'<a{class_attr} href="{escape_attr(href)}"'
        f"{render_tooltip_attrs(html.unescape(label))}>{label}</a>"
    )


def render_tooltip_attrs(text: str) -> str:
    if AUTOMARK_PATTERN is None:
        return ""
    titles: list[str] = []
    seen: set[str] = set()
    for match in AUTOMARK_PATTERN.finditer(text):
        label = match.group(1)
        title = ABBREVIATIONS.get(label)
        if title and label not in seen:
            titles.append(f"{label}: {title}")
            seen.add(label)
    if not titles:
        return ""
    tooltip = " | ".join(titles)
    return f' title="{escape_attr(tooltip)}"'


def escape_attr(value: str) -> str:
    return html.escape(value, quote=True)
