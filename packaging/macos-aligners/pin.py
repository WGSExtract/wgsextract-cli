#!/usr/bin/env python3
"""Pin pixi.toml's Apple silicon aligners to a macOS Aligners release.

    python packaging/macos-aligners/pin.py macos-aligners-19 wgse-bwa
    pixi lock

Pins only the tools named, and keeps the pins of the others. To try packages
before they are published, pin a copy of the manifest to local files instead:

    python packaging/macos-aligners/pin.py out/packages wgse-bwa \\
        --manifest out/trial/pixi.toml
"""

from __future__ import annotations

import argparse
import json
import re
import tomllib
import urllib.request
from pathlib import Path

REPO = "WGSExtract/wgsextract-cli"
MANIFEST = Path(__file__).resolve().parents[2] / "pixi.toml"
# Not wgse-bwa-mem2: installing it changes which records --aligner auto writes.
TOOLS = ("wgse-bwa", "wgse-bwa-mem3", "wgse-minimap2")
BLOCK = re.compile(r"(# macos-aligners-begin[^\n]*\n)(.*?)(# macos-aligners-end)", re.S)


def release_packages(tag: str) -> dict[str, dict[str, str]]:
    """Each asset of the release, with the source pixi.toml pins it by."""
    url = f"https://api.github.com/repos/{REPO}/releases/tags/{tag}"
    request = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        assets = json.load(response)["assets"]
    return {
        asset["name"]: {
            "url": asset["browser_download_url"],
            "sha256": (asset.get("digest") or "").removeprefix("sha256:"),
        }
        for asset in assets
    }


def local_packages(folder: Path) -> dict[str, dict[str, str]]:
    return {
        path.name: {"path": path.resolve().as_posix()}
        for path in folder.glob("*.conda")
    }


def pin(text: str, packages: dict[str, dict[str, str]], tools: list[str]) -> str:
    """The manifest ``text`` with ``tools`` pinned to their one package each."""
    block = BLOCK.search(text)
    if block is None:
        raise SystemExit("The manifest has no macos-aligners pin block.")
    pins: dict[str, dict[str, str]] = tomllib.loads(block[2])
    for tool in tools:
        name = re.compile(rf"{re.escape(tool)}-[^-]+-osxarm64_wgse_\d+\.conda")
        found = [package for package in packages if name.fullmatch(package)]
        if len(found) != 1:
            raise SystemExit(f"Expected one conda package for {tool}, found {found}.")
        source = packages[found[0]]
        if not all(source.values()):
            raise SystemExit(f"{found[0]}: GitHub reports no SHA-256 digest.")
        pins[tool] = source
    lines = [
        f"{tool} = {{ "
        + ", ".join(f"{key} = {json.dumps(value)}" for key, value in source.items())
        + " }\n"
        for tool, source in sorted(pins.items())
    ]
    return text[: block.start(2)] + "".join(lines) + text[block.end(2) :]


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("source", help="release tag, or a folder of local packages")
    parser.add_argument("tools", nargs="+", choices=TOOLS, metavar="tool")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    args = parser.parse_args()
    if re.fullmatch(r"macos-aligners-\d+", args.source):
        packages = release_packages(args.source)
    elif args.manifest.resolve() == MANIFEST:
        parser.error(
            "local packages can't be pinned in the repository's own pixi.toml; "
            "pass --manifest with a copy"
        )
    else:
        packages = local_packages(Path(args.source))
    text = args.manifest.read_text(encoding="utf-8")
    args.manifest.write_text(
        pin(text, packages, args.tools), encoding="utf-8", newline="\n"
    )
    print(f"Pinned {', '.join(args.tools)}. Now run `pixi lock`.")


if __name__ == "__main__":
    main()
