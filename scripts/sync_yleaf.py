#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare upstream revisions and reproducibly package Yleaf's data release.

Upstream's liftOver chain files (``*.over.chain.gz``) are left out: native
Yleaf never reads them, and every tool that lifts coordinates uses the chains
reference bootstrap v1 ships."""

import argparse
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from scripts.maintainer_git import git_bytes
else:
    from maintainer_git import git_bytes

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/wgsextract_cli/ydna/yleaf_native"


def git(checkout: Path, *args: str) -> bytes:
    return git_bytes("-C", str(checkout), *args)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def release_tag(tag: str, release: int) -> str:
    """``yleaf-data-<tag>``, or ``yleaf-data-<tag>-<N>`` for a repack."""
    return f"yleaf-data-{tag}" + (f"-{release}" if release > 1 else "")


def packed(path: str) -> bool:
    """Whether an upstream ``yleaf/data`` file goes into the packs."""
    return not path.endswith(".over.chain.gz")


def sync(
    checkout: Path,
    tag: str,
    output: Path,
    *,
    release: int = 1,
    write_manifest: bool = False,
) -> None:
    base = json.loads((PACKAGE / "provenance.json").read_text(encoding="utf-8"))
    commit = git(checkout, "rev-parse", f"{tag}^{{commit}}").decode().strip()
    print(git(checkout, "diff", base["commit"], commit, "--", *base["files"]).decode())
    print(
        git(
            checkout, "diff", "--stat", base["commit"], commit, "--", "yleaf/data"
        ).decode()
    )
    output.mkdir(parents=True, exist_ok=True)
    expected = {
        f"yleaf-{tag}-{folder}.tar.gz"
        for folder in ("hg19", "hg38", "t2t", "hg_prediction_tables")
    }
    stale = sorted(
        path.name for path in output.glob("*.tar.gz") if path.name not in expected
    )
    if stale:
        raise ValueError(
            f"Output directory contains stale archives: {', '.join(stale)}"
        )
    release_name = release_tag(tag, release)
    manifest: dict[str, object] = {
        "schema_version": 1,
        "upstream": {**base, "tag": tag, "commit": commit},
        "release_tag": release_name,
    }
    archives: dict[str, dict[str, Any]] = {}
    for folder in ("hg19", "hg38", "t2t", "hg_prediction_tables"):
        prefix = f"yleaf/data/{folder}"
        paths = (
            git(checkout, "ls-tree", "-r", "--name-only", commit, "--", prefix)
            .decode()
            .splitlines()
        )
        name = f"yleaf-{tag}-{folder}.tar.gz"
        members = {
            path.removeprefix("yleaf/data/"): git(checkout, "show", f"{commit}:{path}")
            for path in paths
            if packed(path)
        }
        files = {}
        with (output / name).open("wb") as stream:
            with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as gz:
                with tarfile.open(fileobj=gz, mode="w") as archive:
                    for relative, data in sorted(members.items()):
                        info = tarfile.TarInfo(relative)
                        info.size = len(data)
                        info.mode = 0o644
                        archive.addfile(info, io.BytesIO(data))
                        files[relative] = {"sha256": sha256(data), "size": len(data)}
        asset = output / name
        archives[folder] = {
            "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
            f"{release_name}/{name}",
            "sha256": sha256(asset.read_bytes()),
            "size": asset.stat().st_size,
            "files": files,
        }
    manifest["archives"] = archives
    content = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    (output / "manifest.json").write_text(content, encoding="utf-8", newline="\n")
    (output / "SHA256SUMS").write_text(
        "".join(
            f"{sha256(path.read_bytes())}  {path.name}\n"
            for path in sorted(output.iterdir())
            if path.name.endswith(".tar.gz") or path.name == "manifest.json"
        ),
        encoding="utf-8",
        newline="\n",
    )
    (output / "LICENSE.txt").write_bytes(git(checkout, "show", f"{commit}:LICENSE.txt"))
    if write_manifest:
        (PACKAGE / "data_manifest.json").write_text(
            content, encoding="utf-8", newline="\n"
        )
        base.update(tag=tag, commit=commit)
        (PACKAGE / "provenance.json").write_text(
            json.dumps(base, indent=2) + "\n", encoding="utf-8", newline="\n"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--upstream", type=Path, required=True, help="Local Yleaf checkout"
    )
    parser.add_argument(
        "--tag", required=True, help="Fetched upstream tag to compare/package"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="out/ data release directory"
    )
    parser.add_argument(
        "--release",
        type=int,
        default=1,
        help="Pack release of this tag; past 1 the release is yleaf-data-<tag>-<N>",
    )
    parser.add_argument(
        "--write-manifest",
        action="store_true",
        help="After reviewing/porting the diff, update packaged pins and provenance",
    )
    args = parser.parse_args()
    sync(
        args.upstream,
        args.tag,
        args.output,
        release=args.release,
        write_manifest=args.write_manifest,
    )


if __name__ == "__main__":
    main()
