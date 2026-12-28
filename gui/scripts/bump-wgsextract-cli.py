#!/usr/bin/env python3
"""Point the WGSExtract bundle at another wgsextract-cli release.

Usage: scripts/bump-wgsextract-cli.py v0.4.4

Updates the release tag setup installs, the bundle version that names the
installers, and the tests and docs that pin them.

Does NOT modify site_src/: public app download links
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
    # The tag file goes last, since a rerun compares against it.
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
    originals = {path: path.read_bytes() if path.exists() else None for path in changes}
    staged = {path: path.with_name(path.name + ".bump") for path in changes}
    replaced: list[Path] = []
    try:
        for path, text in changes.items():
            staged[path].write_text(text)
        for path in changes:
            staged[path].replace(path)
            replaced.append(path)
    except OSError as error:
        for path in replaced:
            original = originals[path]
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(original)
        print(f"Could not update bundle pins: {error}", file=sys.stderr)
        return 1
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)
    print(f"Bundle now uses wgsextract-cli {new_tag} (was {old_tag}).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
