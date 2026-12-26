#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""List shipped lineage tree pins; use --online to compare with upstream."""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
Y_PINS = ROOT / "src/wgsextract_cli/ydna/yleaf_native/trees.json"
MT_PINS = ROOT / "src/wgsextract_cli/core/haplogrep_trees.json"
YTREE_REPO = "YFullTeam/YTree"
MT_RELEASES = {
    "mitotree-rcrs": ("genebygene/mitotree", ""),
    "phylotree-fu-rcrs": ("genepi/phylotree-fu-rcrs", ""),
    "phylotree-rcrs": ("genepi/phylotree-rcrs-17", ""),
    "yfull-mtree-rcrs": ("YFullTeam/MTree", "haplogrep-"),
}


def version_key(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
        raise ValueError(f"Unrecognized version: {version!r}")
    return tuple(map(int, version.split(".")))


def read_pins(path: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return manifest


def request_metadata(url: str, accept: str = "application/json") -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept})
    with urllib.request.urlopen(request, timeout=30) as response:
        body: bytes = response.read()
    return body


def github(path: str, *, raw: bool = False) -> bytes:
    accept = "application/vnd.github.raw+json" if raw else "application/vnd.github+json"
    return request_metadata(f"https://api.github.com/repos/{path}", accept)


def theytree_status(pin: dict[str, Any]) -> str:
    source = re.fullmatch(r"https://zenodo.org/records/([0-9]+)", pin["source"])
    if source is None:
        raise ValueError("TheYtree pin does not identify a Zenodo record")
    record = json.loads(
        request_metadata(f"https://zenodo.org/api/records/{source[1]}/versions/latest")
    )
    meta = record["metadata"]
    licence = (meta.get("license") or {}).get("id")
    url = f"https://zenodo.org/records/{int(record['id'])}"
    if licence != "cc-by-4.0":
        return f"upstream licence needs review: {licence!r}; check-only, {url}"
    version = meta.get("version")
    if not version:
        names = ", ".join(item["key"] for item in record.get("files", []))
        return (
            f"no declared version; check-only, {url}; listed files: {names or 'none'}"
        )
    latest = version_key(version.removeprefix("v"))
    current = version_key(pin["version"].removeprefix("v"))
    comparison = (
        "newer" if latest > current else "older" if latest < current else "current"
    )
    return f"{version} ({comparison}; check-only) {url}"


def mt_asset_url(tree: str, version: str) -> str:
    version_key(version)
    repo, prefix = MT_RELEASES[tree]
    return f"https://github.com/{repo}/releases/download/{prefix}{version}/{tree}-{version}.zip"


def mt_release(tree: str, version: str | None = None) -> tuple[str, str, str]:
    """Return the version, asset URL and published SHA-256 of a Haplogrep ZIP."""
    repo, prefix = MT_RELEASES[tree]
    if version is None:
        endpoint = "latest"
    else:
        version_key(version)
        endpoint = f"tags/{prefix}{version}"
    release = json.loads(github(f"{repo}/releases/{endpoint}"))
    tag = release["tag_name"]
    if not tag.startswith(prefix) or (version is not None and tag != prefix + version):
        raise ValueError(f"Unexpected {tree} release tag: {tag}")
    version = tag.removeprefix(prefix)
    url = mt_asset_url(tree, version)
    asset = next(
        (a for a in release["assets"] if a["browser_download_url"] == url), None
    )
    if asset is None:
        raise ValueError(f"No {tree} ZIP in release {tag}")
    digest = asset.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"No SHA-256 published for {url}")
    return version, url, digest.removeprefix("sha256:")


def upstream(tree: str) -> tuple[str, str, str | None]:
    """Return version, source URL and (for mtDNA) GitHub's published digest."""
    if tree == "yfull":
        head = json.loads(github(f"{YTREE_REPO}/commits?per_page=1"))[0]["sha"]
        version = (
            github(f"{YTREE_REPO}/contents/current_version.txt?ref={head}", raw=True)
            .decode()
            .strip()
        )
        version_key(version)
        return version, f"https://github.com/{YTREE_REPO}/tree/{head}", None
    return mt_release(tree)


def check(*, online: bool, y_pins: Path = Y_PINS, mt_pins: Path = MT_PINS) -> int:
    y = read_pins(y_pins)["trees"]
    mt = read_pins(mt_pins)["trees"]
    if not online:
        print("Offline: shipped pins only. Use --online to check upstream.")
    failed = False
    for tree in ("yfull", "theytree", *MT_RELEASES):
        pin = (y if tree in ("yfull", "theytree") else mt)[tree]
        pinned = pin["version"]
        if not online:
            suffix = " (CC BY 4.0; check-only)" if tree == "theytree" else ""
            print(f"{tree}: {pinned}{suffix}")
            continue
        try:
            if tree == "theytree":
                print(f"{tree}: {pinned} -> {theytree_status(pin)}")
                continue
            version, source, digest = upstream(tree)
            current, latest = version_key(pinned), version_key(version)
            status = (
                "update available"
                if latest > current
                else "upstream older"
                if latest < current
                else "current"
            )
            if latest == current and digest is not None and digest != pin["sha256"]:
                raise ValueError("upstream SHA-256 differs for the pinned version")
            print(f"{tree}: {pinned} -> {version} ({status}) {source}")
            if digest is not None:
                print(f"  SHA-256: {digest}")
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            failed = True
            print(f"{tree}: {pinned} (check failed: {exc})")
    return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--online",
        action="store_true",
        help="Request upstream metadata from GitHub and Zenodo.",
    )
    return check(online=parser.parse_args().online)


if __name__ == "__main__":
    raise SystemExit(main())
