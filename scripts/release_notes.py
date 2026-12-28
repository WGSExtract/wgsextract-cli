#!/usr/bin/env python3
"""Check and assemble release-note fragments.

Each change adds its own file to docs/release-notes/unreleased/ or
gui/docs/changelog/unreleased/, so PRs never edit a shared notes file. A
fragment is named NUMBER-SLUG.md after its issue or PR and holds one or more
sections, each a `## Section` heading followed by a `- ` list of entries.

  python scripts/release_notes.py check [--base REF]
  python scripts/release_notes.py assemble X.Y.Z
  python scripts/release_notes.py github-body vX.Y.Z --output out/release-body.md

`assemble` writes docs/release-notes/vX.Y.Z.md and adds a dated release to
gui/docs/CHANGELOG.md, then deletes the fragments. The release PR adds a
summary by hand (see docs/releasing.md). With --base, `check` also fails when
the change since REF is a release but fragments remain.
"""

from __future__ import annotations

import argparse
import html
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

if TYPE_CHECKING:
    from collections.abc import Callable

if TYPE_CHECKING or __package__:
    from scripts.maintainer_git import git_text
else:
    from maintainer_git import git_text

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

NOTES = Path(__file__).resolve().parents[1] / "docs" / "release-notes"
GUI_CHANGELOG = NOTES.parents[1] / "gui" / "docs" / "CHANGELOG.md"
SECTIONS = ("Changed", "New", "Fixes", "Deprecated", "Removed")
GUI_SECTIONS = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
NAME = re.compile(r"(?P<number>[1-9]\d*)-[a-z0-9]+(?:-[a-z0-9]+)*\.md")
HEADING = re.compile(r"##\s+(?P<section>.+?)\s*")
VERSION = re.compile(r"v?(?P<version>\d+\.\d+\.\d+)")
REPOSITORY_URL = "https://github.com/WGSExtract/wgsextract-cli"
COMPARE = f"{REPOSITORY_URL}/compare"
README = "README.md"


@dataclass(frozen=True)
class Fragment:
    path: Path
    number: int
    sections: dict[str, str]


def parse(path: Path, allowed: tuple[str, ...]) -> tuple[Fragment | None, list[str]]:
    name = f"{path.parent.name}/{path.name}"
    match = NAME.fullmatch(path.name)
    if match is None:
        return None, [f"{name}: name it NUMBER-slug.md, e.g. 1155-missing-ystrs.md"]
    errors: list[str] = []
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        heading = HEADING.fullmatch(line)
        if heading:
            section = heading["section"]
            if section == "Desktop app" and allowed == SECTIONS:
                errors.append(
                    f"{name}:{number}: put desktop app entries in "
                    "gui/docs/changelog/unreleased/"
                )
            elif section not in allowed:
                errors.append(
                    f"{name}:{number}: unknown section {section!r}; use one of "
                    + ", ".join(allowed)
                )
            elif section in sections:
                errors.append(f"{name}:{number}: duplicate section {section!r}")
            current = sections.setdefault(section, [])
        elif line.startswith("# "):
            errors.append(f"{name}:{number}: the release adds the title")
        elif current is not None:
            current.append(line)
        elif line.strip():
            errors.append(f"{name}:{number}: start with a ## section heading")
    bodies = {section: "\n".join(lines).strip() for section, lines in sections.items()}
    # Entries wrap onto indented lines; anything else would leak into the notes.
    errors += [
        f"{name}: section {section!r} must be a list of `- ` entries"
        for section, body in bodies.items()
        if not body.startswith("- ")
        or any(
            line.strip() and not line.startswith(("- ", " ", "\t"))
            for line in body.splitlines()
        )
    ]
    if not sections and not errors:
        errors.append(f"{name}: no ## section heading")
    if errors:
        return None, errors
    return Fragment(path, int(match["number"]), bodies), []


def collect(
    notes: Path, allowed: tuple[str, ...] = SECTIONS
) -> tuple[list[Fragment], list[str]]:
    fragments: list[Fragment] = []
    errors: list[str] = []
    if (notes / "unreleased.md").exists():
        errors.append(
            "unreleased.md: move its entries into unreleased/NUMBER-slug.md fragments"
        )
    unreleased = notes / "unreleased"
    if not (unreleased / README).is_file():
        # Without it a deleted or misplaced folder would pass as "no fragments".
        return [], [*errors, f"unreleased/{README} is missing"]
    for path in sorted(unreleased.iterdir()):
        # Finder and editors leave dotfiles beside the fragments.
        if path.name == README or path.name.startswith("."):
            continue
        if not path.is_file():
            errors.append(f"unreleased/{path.name}: expected a Markdown file")
            continue
        fragment, problems = parse(path, allowed)
        errors += problems
        if fragment:
            fragments.append(fragment)
    fragments.sort(key=lambda fragment: (fragment.number, fragment.path.name))
    return fragments, errors


def git(notes: Path, *args: str) -> list[str] | None:
    """Output lines from the repository that holds docs/release-notes, if any."""
    repository = notes.parents[1]
    if not (repository / ".git").exists():
        return None
    return git_text("-C", str(repository), *args, stderr=subprocess.PIPE).splitlines()


def project_version(notes: Path, revision: str) -> str | None:
    text = "\n".join(git(notes, "show", f"{revision}:pyproject.toml") or [])
    version = tomllib.loads(text).get("project", {}).get("version")
    return version if isinstance(version, str) else None


def released(notes: Path, base: str) -> list[tuple[str, str]]:
    """What since base makes this a release: added notes files, a version bump."""
    added = git(
        notes,
        "diff",
        "--name-only",
        "--no-renames",
        "--diff-filter=A",
        f"{base}...HEAD",
        "--",
        "docs/release-notes/",
    )
    if added is None:
        raise ValueError(f"{notes.parents[1]} is not a git checkout")
    releases = [
        (match["version"], f"{Path(path).name} is added here")
        for path in added
        if Path(path).parent == Path("docs/release-notes")
        and Path(path).stem.startswith("v")
        and (match := VERSION.fullmatch(Path(path).stem))
    ]
    version = project_version(notes, "HEAD")
    if version is not None and version != project_version(notes, base):
        releases.append((version, f"the version becomes {version} here"))
    return releases


def previous(notes: Path, version: tuple[int, ...]) -> str | None:
    """The newest older release tag; notes files only without tags.

    A notes file can exist for a release whose workflow never tagged it.
    """
    names = git(notes, "tag", "--list", "v*") or [
        path.stem for path in notes.glob("v*.md")
    ]
    releases = [
        tuple(int(part) for part in match["version"].split("."))
        for name in names
        if name.startswith("v") and (match := VERSION.fullmatch(name))
    ]
    older = [release for release in releases if release < version]
    return ".".join(map(str, max(older))) if older else None


def grouped(
    fragments: list[Fragment], sections: tuple[str, ...], destination: Path
) -> dict[str, str]:
    return {
        section: "\n".join(bodies)
        for section in sections
        if (
            bodies := [
                rebase_links(fragment.sections[section], fragment.path, destination)
                for fragment in fragments
                if section in fragment.sections
            ]
        )
    }


def render(
    version: str,
    fragments: list[Fragment],
    before: str | None,
    desktop: dict[str, str],
    output: Path,
) -> str:
    parts = [f"# WGS Extract {version}"]
    sections = grouped(fragments, SECTIONS, output)
    if desktop:
        sections["Desktop app"] = "\n\n".join(
            f"### {section}\n\n{body}" for section, body in desktop.items()
        )
    parts.extend(f"## {section}\n\n{body}" for section, body in sections.items())
    if before:
        parts.append(f"**Full changelog:** <{COMPARE}/v{before}...v{version}>")
    return "\n\n".join(parts) + "\n"


def collect_gui(changelog: Path | None) -> tuple[str, list[Fragment], list[str]]:
    if changelog is None:
        return "", [], []
    directory = changelog.parent / "changelog"
    fragments, errors = collect(directory, GUI_SECTIONS)
    try:
        history = changelog.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        history = ""
        errors.append(f"cannot read {changelog}: {error}")
    if re.search(r"^##\s+\[?Unreleased\b", history, re.MULTILINE | re.IGNORECASE):
        errors.append("move the shared Unreleased section to individual fragments")
    return history, fragments, [f"desktop changelog: {error}" for error in errors]


def has_gui_release(history: str, version: str) -> bool:
    return bool(
        re.search(
            rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}$",
            history,
            re.MULTILINE,
        )
    )


def render_gui(history: str, version: str, desktop: dict[str, str]) -> str:
    if re.search(rf"^## \[{re.escape(version)}\](?:\s|$)", history, re.MULTILINE):
        raise ValueError(f"the desktop changelog already has release {version}")
    changed = (
        f"- Bump the bundled WGSExtract CLI installer target to `v{version}` "
        f"([release notes]({REPOSITORY_URL}/releases/tag/v{version}))."
    )
    if "Changed" in desktop:
        changed += "\n" + desktop["Changed"]
    sections = {**desktop, "Changed": changed}
    today = datetime.now(timezone.utc).date().isoformat()
    release = [f"## [{version}] - {today}"]
    release += [
        f"### {section}\n{sections[section]}"
        for section in GUI_SECTIONS
        if section in sections
    ]
    index = re.search(r"^## ", history, re.MULTILINE)
    start = index.start() if index else len(history)
    return (
        history[:start].rstrip()
        + "\n\n"
        + "\n\n".join(release)
        + "\n\n"
        + history[start:]
    )


def write_release(
    output: Path, notes: str, changelog: Path | None, history: str
) -> None:
    changes = {output: notes}
    if changelog is not None:
        changes[changelog] = history
    staged: dict[Path, Path] = {}
    try:
        for path, text in changes.items():
            stage = path.with_suffix(".md.assemble")
            with stage.open("x", encoding="utf-8") as file:
                staged[path] = stage
                file.write(text)
        staged[output].replace(output)
        if changelog is not None:
            try:
                staged[changelog].replace(changelog)
            except OSError:
                output.unlink()
                raise
    finally:
        for stage in staged.values():
            stage.unlink(missing_ok=True)


def assemble(notes: Path, requested: str, changelog: Path | None) -> Path:
    match = VERSION.fullmatch(requested)
    if match is None:
        raise ValueError(f"{requested!r} is not a X.Y.Z version")
    version = match["version"]
    output = notes / f"v{version}.md"
    if output.exists():
        raise ValueError(f"{output.name} already exists")
    fragments, errors = collect(notes)
    history, app_fragments, app_errors = collect_gui(changelog)
    errors += app_errors
    if errors:
        raise ValueError("\n".join(errors))
    if not fragments and changelog is None:
        raise ValueError("no release-note fragments in unreleased/")
    before = previous(notes, tuple(int(part) for part in version.split(".")))
    desktop = grouped(app_fragments, GUI_SECTIONS, output)
    if changelog is not None:
        history = render_gui(
            history, version, grouped(app_fragments, GUI_SECTIONS, changelog)
        )
    write_release(
        output, render(version, fragments, before, desktop, output), changelog, history
    )
    for fragment in fragments + app_fragments:
        fragment.path.unlink()
    return output


def markdown_destination_end(body: str, start: int) -> int | None:
    """Find a CommonMark destination's end, excluding angle delimiters or titles."""
    angle = body[start : start + 1] == "<"
    depth = 0
    index = start + int(angle)
    while index < len(body):
        character = body[index]
        if character == "\\" and index + 1 < len(body):
            index += 2
            continue
        if angle:
            if character == ">":
                return index
            if character in "<\n\r":
                return None
        else:
            if character.isspace() or ord(character) < 32:
                break
            if character == "(":
                depth += 1
            elif character == ")":
                if not depth:
                    break
                depth -= 1
        index += 1
    return None if angle or depth else index


# CommonMark backslash escapes and the character references it decodes in a
# link destination; a named reference HTML doesn't know stays as written.
MARKDOWN_ESCAPE_OR_REFERENCE = re.compile(
    r"\\(?P<escaped>[!-/:-@\[-`{-~])"
    r"|(?P<reference>&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{0,31});)"
)
MARKDOWN_REFERENCE_START = re.compile(
    r"&(?=#[0-9]{1,7};|#[xX][0-9a-fA-F]{1,6};|[A-Za-z][A-Za-z0-9]{0,31};)"
)


def decode_markdown_destination(target: str) -> str:
    """The URL a CommonMark link destination's text stands for."""
    return MARKDOWN_ESCAPE_OR_REFERENCE.sub(
        lambda match: (
            match["escaped"]
            if match["escaped"] is not None
            else html.unescape(match["reference"])
        ),
        target,
    )


def encode_markdown_destination(url: str, *, angle: bool) -> str:
    """Write ``url`` as a CommonMark destination that decodes back to it."""
    url = url.replace("\\", "\\\\")
    url = MARKDOWN_REFERENCE_START.sub(r"\\&", url)
    url = re.sub(r"[<>]", r"\\\g<0>", url)
    if angle:
        return url
    url = re.sub(r"[\x00-\x20\x7f]", lambda match: f"%{ord(match[0]):02X}", url)
    depth = 0
    for character in url:
        depth += {"(": 1, ")": -1}.get(character, 0)
        if depth < 0:
            break
    return re.sub(r"[()]", r"\\\g<0>", url) if depth else url


def encode_html_attribute(url: str, quote_character: str) -> str:
    """Write ``url`` as an HTML attribute value inside ``quote_character``."""
    url = url.replace("&", "&amp;")
    return url.replace(quote_character, "&quot;" if quote_character == '"' else "&#39;")


def map_relative_links(body: str, transform: Callable[[str], str]) -> str:
    """Transform link destinations outside code, preserving other Markdown text."""
    destination = re.compile(
        r"(?P<html_prefix>\b(?:href|src)\s*=\s*(?P<quote>[\"']))"
        r"(?P<html_target>[\s\S]*?)(?P=quote)"
        r"|(?P<markdown_prefix>\]\(\s*|^[ \t]*\[[^\]\n]+\]:\s*)",
        re.MULTILINE,
    )

    def map_text(text: str) -> str:
        parts: list[str] = []
        end = 0
        for match in destination.finditer(text):
            if match.start() < end:
                continue
            if match["html_prefix"] is not None:
                start, target_end = match.span("html_target")
                url = html.unescape(text[start:target_end])
                encode = partial(encode_html_attribute, quote_character=match["quote"])
            else:
                start = match.end()
                markdown_end = markdown_destination_end(text, start)
                if markdown_end is None:
                    continue
                target_end = markdown_end
                angle = text[start : start + 1] == "<"
                start += angle
                url = decode_markdown_destination(text[start:target_end])
                encode = partial(encode_markdown_destination, angle=angle)
            target = text[start:target_end]
            mapped = (
                target
                if not url or url.startswith(("#", "//")) or urlsplit(url).scheme
                else encode(transform(url))
            )
            parts.extend((text[end:start], mapped))
            end = target_end
        parts.append(text[end:])
        return "".join(parts)

    # CommonMark closers use the opener's marker, at least its length, and only
    # trailing whitespace. An unclosed fence extends to the end of the document.
    # Allow list-continuation indentation as well as top-level fences.
    code = re.compile(
        r"(^[ \t]*(?P<backticks>`{3,})[^`\n]*\n.*?"
        r"(?:^[ \t]*(?P=backticks)`*[ \t]*(?:\n|$)|\Z)"
        r"|^[ \t]*(?P<tildes>~{3,})[^\n]*\n.*?"
        r"(?:^[ \t]*(?P=tildes)~*[ \t]*(?:\n|$)|\Z)"
        r"|(?<!`)(?P<inline>`+)(?!`).*?(?<!`)(?P=inline)(?!`))",
        re.MULTILINE | re.DOTALL,
    )
    parts: list[str] = []
    end = 0
    for match in code.finditer(body):
        parts.extend((map_text(body[end : match.start()]), match[0]))
        end = match.end()
    parts.append(map_text(body[end:]))
    return "".join(parts)


def rebase_links(body: str, source: Path, destination: Path) -> str:
    """Keep fragment links pointing at the same files after assembly."""
    source_url = source.resolve().as_uri()
    directory = urlsplit(destination.parent.resolve().as_uri()).path

    def rebase(target: str) -> str:
        if target.startswith("/"):
            return target
        resolved = urlsplit(urljoin(source_url, target))
        relative = posixpath.relpath(resolved.path, directory)
        return urlunsplit(("", "", relative, resolved.query, resolved.fragment))

    return map_relative_links(body, rebase)


def github_body(body: str, tag: str, *, notes: Path | None = None) -> str:
    """Pin links to the release tree; publication also checks local targets."""
    base = REPOSITORY_URL + "/blob/" + tag + "/"

    def publish(target: str) -> str:
        relative = urljoin(f"docs/release-notes/{tag}.md", target).lstrip("/")
        if notes is not None:
            path = notes.parents[1] / unquote(urlsplit(relative).path)
            if not path.exists():
                raise ValueError(
                    f"{notes / (tag + '.md')}: link target {target!r} "
                    f"does not exist in the checked-out tree: {path}"
                )
        return base + quote(relative, safe="/%#?=&:+,@!~*'()")

    return map_relative_links(body, publish)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--notes-dir", type=Path, default=NOTES, help=argparse.SUPPRESS)
    parser.add_argument("--gui-changelog", type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="Validate fragment names and sections.")
    check.add_argument(
        "--base",
        help="Also reject fragments left over by a release notes file added "
        "since this git ref (PR and merge-queue checks).",
    )
    build = commands.add_parser("assemble", help="Write vX.Y.Z.md from fragments.")
    build.add_argument("version", help="Release version, X.Y.Z")
    publish = commands.add_parser(
        "github-body", help="Write tag-pinned absolute links for GitHub publication."
    )
    publish.add_argument("tag", help="Release tag, vX.Y.Z")
    publish.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "github-body":
        if not args.tag.startswith("v") or VERSION.fullmatch(args.tag) is None:
            parser.error("github-body requires a vX.Y.Z release tag")
        source = args.notes_dir / (args.tag + ".md")
        try:
            if args.output.resolve() == source.resolve():
                raise ValueError(
                    "GitHub body output must not overwrite the notes source"
                )
            args.output.write_text(
                github_body(
                    source.read_text(encoding="utf-8"), args.tag, notes=args.notes_dir
                ),
                encoding="utf-8",
            )
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
        return 0
    changelog = args.gui_changelog
    if changelog is None and args.notes_dir == NOTES:
        changelog = GUI_CHANGELOG
    if args.command == "check":
        fragments, errors = collect(args.notes_dir)
        history, app_fragments, app_errors = collect_gui(changelog)
        errors += app_errors
        if args.base and (changelog is not None or fragments):
            try:
                added = released(args.notes_dir, args.base)
            except (ValueError, subprocess.CalledProcessError) as error:
                print(f"Cannot compare with {args.base}: {error}", file=sys.stderr)
                return 1
            errors += [
                f"{reason}, but {len(fragments)} CLI and {len(app_fragments)} GUI "
                "release-note fragment(s) remain: the release must assemble them "
                "(move late entries into the release notes and, for GUI fragments, "
                "the desktop changelog, then delete them)"
                for _, reason in added
                if fragments or app_fragments
            ]
            if changelog is not None:
                errors += [
                    f"desktop changelog has no dated entry for {version}; run assemble"
                    for version in dict.fromkeys(version for version, _ in added)
                    if not has_gui_release(history, version)
                ]
        if errors:
            print("Release-note fragments are invalid:", file=sys.stderr)
            print("\n".join(f"  - {error}" for error in errors), file=sys.stderr)
            return 1
        print(f"{len(fragments)} release-note fragment(s) are valid.")
        if changelog is not None:
            print(f"{len(app_fragments)} desktop changelog fragment(s) are valid.")
        return 0
    try:
        output = assemble(args.notes_dir, args.version, changelog)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    if changelog is not None:
        print(f"Updated {changelog}.")
    print(f"Wrote {output}; add the release summary.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
