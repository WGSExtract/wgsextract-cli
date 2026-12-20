#!/usr/bin/env python3
"""Validate static site source files used by the site generator."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.site_source_validation import (  # noqa: E402
    CLI_DIAGNOSTICS,
    validate_published_versions,
    validate_site_sources,
)

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generated", action="store_true", help="Render pages as well")
    args = parser.parse_args()
    validate_site_sources(
        ROOT,
        CLI_DIAGNOSTICS,
        check_extra_sources=validate_extra_sources,
        check_generated=validate_generated if args.generated else None,
    )


def validate_generated() -> None:
    from scripts.site_references import built_pages

    for _ in built_pages():
        pass


def validate_extra_sources(source_dir: Path) -> list[str]:
    return validate_abbr_toml(source_dir) + validate_published_versions(ROOT)


def validate_abbr_toml(source_dir: Path) -> list[str]:
    path = source_dir / "abbr.toml"
    if not path.exists():
        return [f"{path.relative_to(ROOT)}: missing abbreviation/link TOML file"]
    try:
        tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        return [f"{path.relative_to(ROOT)}: invalid TOML: {error}"]
    return []


if __name__ == "__main__":
    main()
