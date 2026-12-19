"""Shared source checks for the CLI and desktop static sites."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

FRONT_MATTER_DELIMITER = "---"
KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
INSTALL_DOC_VERSION_ANCHOR = re.compile(
    r"Published v(\d+\.\d+\.\d+) `install_windows\.bat`"
)
GUI_VERSION_ANCHOR = re.compile(
    r"^### Current app and CLI: v(\d+\.\d+\.\d+)$", re.MULTILINE
)
PUBLISHED_VERSION_ANCHOR = re.compile(r"The current release is \[v(\d+\.\d+\.\d+)\]")
PUBLISHED_VERSION_FILES = (
    "site_src/index.md",
    "site_src/install.md",
    "gui/site_src/index.md",
    "gui/site_src/docs.md",
    "gui/site_src/wgsextract.md",
    "docs/installation.md",
)
# Check present-release claims, not historical statements such as "Since v0.6.6".
PUBLISHED_VERSION_PATTERNS = (
    PUBLISHED_VERSION_ANCHOR,
    re.compile(
        r"(?:WGS Extract CLI|WGSExtract(?: CLI)?(?: v6 Alpha)?|Published|"
        r"For|Run|Start with|Download|Current app and CLI:)\s+\*{0,2}v(\d+\.\d+\.\d+)"
    ),
    re.compile(r"(?:installer shipped in|the) v(\d+\.\d+\.\d+) (?:installer|does)"),
    re.compile(r"Current alpha release: <a\b[^>]*>v(\d+\.\d+\.\d+)</a>"),
    re.compile(r"\[v(\d+\.\d+\.\d+) release notes\]"),
    re.compile(
        r"https://github\.com/WGSExtract/wgsextract-cli/releases/"
        r"(?:tag|download)/v(\d+\.\d+\.\d+)"
    ),
    re.compile(r"(?:WGSExtract[_-]|wgsextract-)(\d+\.\d+\.\d+)[_-]"),
)


HISTORICAL_RELEASE_LINE = re.compile(
    r"^\s*(?:Since v\d|Historical(?: note)?:|Releases v.* and earlier)",
    re.IGNORECASE,
)


def published_version_matches(line: str) -> Iterator[re.Match[str]]:
    """Match managed current claims; explicitly historical lines are not managed."""
    if HISTORICAL_RELEASE_LINE.match(line):
        return
    for pattern in PUBLISHED_VERSION_PATTERNS:
        yield from pattern.finditer(line)


def validate_published_versions(root: Path) -> list[str]:
    """Keep public release claims on the CLI home page's published-release pin.

    The pin can lag pyproject.toml until publication has verified all assets.
    Validation reads only local sources and never resolves GitHub's latest tag.
    """
    home = root / PUBLISHED_VERSION_FILES[0]
    if not home.is_file():
        return [f"{PUBLISHED_VERSION_FILES[0]}: missing published-release source"]
    anchors = PUBLISHED_VERSION_ANCHOR.findall(home.read_text(encoding="utf-8"))
    if len(anchors) != 1:
        return [f"{PUBLISHED_VERSION_FILES[0]}: expected one current-release marker"]
    published = anchors[0]
    errors: list[str] = []
    for relative in PUBLISHED_VERSION_FILES:
        path = root / relative
        if not path.is_file():
            errors.append(f"{relative}: missing published-release page")
            continue
        text = path.read_text(encoding="utf-8")
        if (
            relative == "gui/site_src/docs.md"
            and len(GUI_VERSION_ANCHOR.findall(text)) != 1
        ):
            errors.append(f"{relative}: expected one current app and CLI marker")
        if (
            relative == "docs/installation.md"
            and len(INSTALL_DOC_VERSION_ANCHOR.findall(text)) != 1
        ):
            errors.append(
                f"{relative}: expected one published Windows installer marker"
            )
        for number, line in enumerate(text.splitlines(), 1):
            versions = {match[1] for match in published_version_matches(line)}
            for version in sorted(versions - {published}):
                errors.append(
                    f"{relative}:{number}: published version v{version} disagrees with "
                    f"site_src/index.md current release v{published}"
                )
    return errors


@dataclass(frozen=True)
class FrontMatterDiagnostics:
    indentation: str
    check_indented_values: bool
    single_unterminated: str
    single_escaping: str
    double_unterminated: str
    nested_mapping: str


CLI_DIAGNOSTICS = FrontMatterDiagnostics(
    indentation="site front matter must use simple top-level key/value lines",
    check_indented_values=True,
    single_unterminated="unterminated single-quoted YAML value",
    single_escaping="single quotes inside YAML single-quoted values must be doubled",
    double_unterminated="unterminated double-quoted YAML value",
    nested_mapping=(
        "quote front matter values containing ': ' "
        "so YAML parsers do not treat them as nested mappings"
    ),
)
DESKTOP_DIAGNOSTICS = FrontMatterDiagnostics(
    indentation="front matter must be top-level",
    check_indented_values=False,
    single_unterminated="unterminated single-quoted value",
    single_escaping="single quotes must be doubled",
    double_unterminated="unterminated double-quoted value",
    nested_mapping="quote front matter values containing ': '",
)


def validate_site_sources(
    root: Path,
    diagnostics: FrontMatterDiagnostics,
    *,
    check_extra_sources: Callable[[Path], list[str]] | None = None,
    check_generated: Callable[[], None] | None = None,
) -> None:
    source_dir = root / "site_src"
    errors: list[str] = []
    if not source_dir.is_dir():
        errors.append(f"Missing site source directory: {source_dir.relative_to(root)}")
    else:
        for path in sorted(source_dir.glob("*.md")):
            errors.extend(validate_markdown_front_matter(path, root, diagnostics))
        if check_extra_sources is not None:
            errors.extend(check_extra_sources(source_dir))

    if errors:
        print("Site source validation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        raise SystemExit(1)

    if check_generated is not None:
        check_generated()
    print("Site source validation passed.")


def validate_markdown_front_matter(
    path: Path, root: Path, diagnostics: FrontMatterDiagnostics
) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    relative = path.relative_to(root)

    if not lines or lines[0].strip() != FRONT_MATTER_DELIMITER:
        return [f"{relative}:1: Markdown source must start with YAML front matter"]

    try:
        end_index = next(
            index
            for index, line in enumerate(lines[1:], start=2)
            if line.strip() == FRONT_MATTER_DELIMITER
        )
    except StopIteration:
        return [f"{relative}: missing closing front matter delimiter"]

    errors: list[str] = []
    for line_number, line in enumerate(lines[1 : end_index - 1], start=2):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        errors.extend(
            validate_front_matter_line(relative, line_number, line, diagnostics)
        )
    return errors


def validate_front_matter_line(
    relative: Path, line_number: int, line: str, diagnostics: FrontMatterDiagnostics
) -> list[str]:
    location = f"{relative}:{line_number}"
    errors: list[str] = []
    if line[0].isspace():
        errors.append(f"{location}: {diagnostics.indentation}")
        if not diagnostics.check_indented_values:
            return errors

    key, separator, raw_value = line.partition(":")
    if not separator:
        errors.append(f"{location}: front matter line is missing ':'")
        return errors

    key = key.strip()
    if not KEY_PATTERN.fullmatch(key):
        errors.append(f"{location}: invalid front matter key {key!r}")

    error = yaml_scalar_error(raw_value.strip(), diagnostics)
    if error is not None:
        errors.append(f"{location}: {error}")
    return errors


def yaml_scalar_error(value: str, diagnostics: FrontMatterDiagnostics) -> str | None:
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            return diagnostics.single_unterminated
        if "'" in value[1:-1].replace("''", ""):
            return diagnostics.single_escaping
    elif value.startswith('"'):
        if len(value) < 2 or not value.endswith('"'):
            return diagnostics.double_unterminated
    elif ": " in value or value.endswith(":"):
        return diagnostics.nested_mapping
    return None
