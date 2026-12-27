# SPDX-License-Identifier: GPL-3.0-or-later
"""Fetch exact public lineage releases into a maintainer's staging directory."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import TypedDict

from scripts import check_lineage_trees as upstream
from scripts.maintainer_files import sha256_file
from scripts.maintainer_git import git_bytes

YTREE_URL = f"https://github.com/{upstream.YTREE_REPO}"
YTREE_GIT_URL = YTREE_URL + ".git"


class LicenceEvidence(TypedDict):
    url: str
    sha256: str


def check_digest(actual: str, expected: str, source: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError(f"{source}: expected a lowercase SHA-256")
    if actual != expected:
        raise ValueError(f"{source}: SHA-256 does not match the pin")


def verify(path: Path, sha256: str) -> None:
    check_digest(sha256_file(path), sha256, str(path))


def download(url: str, path: Path, sha256: str) -> Path:
    partial = path.with_suffix(path.suffix + ".part")
    try:
        with (
            urllib.request.urlopen(url, timeout=60) as response,
            partial.open("xb") as file,
        ):
            shutil.copyfileobj(response, file, length=1 << 20)
        check_digest(sha256_file(partial), sha256, url)
        partial.rename(path)
    finally:
        partial.unlink(missing_ok=True)
    return path


def full_revision(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Expected a full lowercase Git commit SHA")
    return value


def checked_licence(
    folder: Path, url: str, data: bytes, expected: str
) -> LicenceEvidence:
    if not data.strip():
        raise ValueError(f"{url}: empty licence file")
    check_digest(hashlib.sha256(data).hexdigest(), expected, url)
    (folder / "upstream-licence.txt").write_bytes(data)
    return {"url": url, "sha256": expected}


def fetch_mt(
    folder: Path, tree: str, version: str, licence_sha256: str
) -> tuple[Path, str, LicenceEvidence]:
    _, url, digest = upstream.mt_release(tree, version)
    repo, prefix = upstream.MT_RELEASES[tree]
    revision = full_revision(
        json.loads(upstream.github(f"{repo}/commits/{prefix}{version}"))["sha"]
    )
    name = "LICENSE.md" if tree == "yfull-mtree-rcrs" else "LICENSE"
    licence = checked_licence(
        folder,
        f"https://github.com/{repo}/blob/{revision}/{name}",
        upstream.github(f"{repo}/contents/{name}?ref={revision}", raw=True),
        licence_sha256,
    )
    return download(url, folder / "candidate.zip", digest), digest, licence


def fetch_y(
    folder: Path, version: str, revision: str, tree_sha256: str, licence_sha256: str
) -> tuple[Path, LicenceEvidence]:
    """Keep the real Git commit available for the existing deterministic builder."""
    upstream.version_key(version)
    full_revision(revision)
    checkout = folder / "ytree"
    checkout.mkdir()
    for command in (
        ("init", "--quiet"),
        ("fetch", "--quiet", "--no-tags", "--depth=1", YTREE_GIT_URL, revision),
        ("update-ref", "HEAD", revision),
    ):
        subprocess.run(("git", *command), cwd=checkout, check=True, timeout=120)
    path = f"ytree/tree_{version}.zip"
    licence = checked_licence(
        folder,
        f"{YTREE_URL}/blob/{revision}/LICENSE.md",
        git_bytes("show", f"{revision}:LICENSE.md", cwd=checkout),
        licence_sha256,
    )
    data = git_bytes("show", f"{revision}:{path}", cwd=checkout)
    check_digest(
        hashlib.sha256(data).hexdigest(),
        tree_sha256,
        f"{YTREE_URL}/blob/{revision}/{path}",
    )
    return checkout, licence
