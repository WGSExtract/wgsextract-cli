#!/usr/bin/env python3
"""Validate static site source files used by the site generator."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.site_source_validation import (  # noqa: E402
    validate_published_versions,
    validate_site_sources,
)

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generated", action="store_true", help="Render pages as well")
    parser.add_argument(
        "--check-links",
        action="store_true",
        help="Render and check documentation links and fragments without Node",
    )
    args = parser.parse_args()
    check = validate_generated if args.generated else None
    if args.check_links:
        check = validate_docs_links
    validate_site_sources(
        ROOT,
        check_extra_sources=validate_extra_sources,
        check_generated=check,
    )


def validate_docs_links() -> None:
    from scripts.build_site import built_pages, check_site, write_site

    with TemporaryDirectory() as temp:
        output = Path(temp)
        write_site(output, built_pages())
        check_site(output, docs_only=True)


def validate_generated() -> None:
    from scripts.build_site import built_pages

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
