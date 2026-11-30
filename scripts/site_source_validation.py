"""Shared source checks for the CLI and desktop static sites."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

FRONT_MATTER_DELIMITER = "---"
KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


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
