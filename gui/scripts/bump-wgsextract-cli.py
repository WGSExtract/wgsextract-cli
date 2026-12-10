#!/usr/bin/env python3
"""Point the WGSExtract bundle at another wgsextract-cli release.

Usage: scripts/bump-wgsextract-cli.py v0.4.4

Updates the release tag setup installs, the bundle version that names the
installers, and the tests and docs that pin them.

Does NOT modify gui/site_src/ or rebuild gui/site/: public app download links
stay on the previous published release until the new release's installer files
actually exist on GitHub Releases.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAG_FILE = ROOT / "examples/WGSExtract/scripts/wgsextract-release-tag.txt"
# Files that name the bundled CLI release's version.
PINNED = [
    "devdocs/distribution.md",
    "examples/WGSExtract/manifest.json",
    "app/tests/conformance.test.mjs",
    "tools/packaging/tests/test_embedded_branding.py",
]


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not re.fullmatch(r"v\d+\.\d+\.\d+", argv[1]):
        print(__doc__, file=sys.stderr)
        return 2
    new_tag = argv[1]
    requirement = tomllib.loads((ROOT.parent / "pixi.toml").read_text())["workspace"][
        "requires-pixi"
    ]
    if not re.fullmatch(r">=\d+\.\d+\.\d+", requirement):
        print("Unsupported requires-pixi constraint in pixi.toml.", file=sys.stderr)
        return 1
    minimum_file = TAG_FILE.parent / "pixi-minimum-version.txt"
    old_tag = TAG_FILE.read_text().strip()
    if new_tag == old_tag:
        minimum_file.write_text(requirement[2:] + "\n")
        print(f"The bundle already uses {new_tag}.")
        return 0
    old, new = old_tag[1:], new_tag[1:]
    # Prepare every change before writing any, so a failure leaves the tree as it
    # was; the tag file goes last, since a rerun compares against it.
    # Generated from the workspace: the shipped bundle has no CLI manifest yet.
    changes: dict[Path, str] = {minimum_file: requirement[2:] + "\n"}
    # The version alone, not inside another (10.4.3, 0.4.30).
    version = re.compile(rf"(?<![\d.]){re.escape(old)}(?!\.?\d)")
    for name in PINNED:
        path = ROOT / name
        text, count = version.subn(new, path.read_text())
        if not count:
            print(f"{name} doesn't mention {old}; update it by hand.", file=sys.stderr)
            return 1
        changes[path] = text
    changes[TAG_FILE] = new_tag + "\n"
    for path, text in changes.items():
        path.write_text(text)
    print(f"Bundle now uses wgsextract-cli {new_tag} (was {old_tag}).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
