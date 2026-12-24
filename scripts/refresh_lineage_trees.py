# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage an offline lineage tree refresh from reviewed, local inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import stat
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from scripts.build_yfull_tree import (
    MAX_MARKER_DROP_PERCENT,
    marker_counts,
    previous_counts,
    release_tag,
)
from scripts.check_lineage_trees import (
    MT_PINS,
    MT_RELEASES,
    ROOT,
    Y_PINS,
    mt_asset_url,
    read_pins,
    version_key,
)
from scripts.maintainer_files import sha256_file

RIGHTS = ROOT / "src/wgsextract_cli/assets/resource_terms/rights.json"
Y_INPUTS = (
    "ytree",
    "ybrowse",
    "chains",
    "ref-hg38",
    "ref-hg19",
    "ref-t2t",
    "major-tables",
)
Groups = dict[str, tuple[str, ...]]


def file_pin(path: Path) -> dict[str, Any]:
    return {"sha256": sha256_file(path), "size": path.stat().st_size}


def verify(path: Path, sha256: str) -> None:
    if sha256_file(path) != sha256:
        raise ValueError(f"{path}: SHA-256 does not match the pin")


def describe_changes(before: Groups, after: Groups) -> dict[str, Any]:
    changes = {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": sorted(
            name for name in before.keys() & after.keys() if before[name] != after[name]
        ),
    }
    return {
        "before": len(before),
        "after": len(after),
        **{
            kind: {"count": len(names), "examples": names[:20]}
            for kind, names in changes.items()
        },
    }


def y_groups(path: Path) -> Groups:
    with tarfile.open(path, "r:gz") as archive:
        member = archive.extractfile("tree.json")
        if member is None:
            raise ValueError(f"{path}: missing YTree JSON")
        with member:
            tree: dict[str, list[str]] = json.load(member)
    parents = {
        child: (parent,) for parent, children in tree.items() for child in children
    }
    return {name: parents.get(name, ()) for name in tree}


def mt_groups(archive: zipfile.ZipFile) -> Groups:
    groups: Groups = {}
    with archive.open("tree.xml") as source:
        root = ET.parse(source).getroot()
    stack = [(node, "") for node in root.findall("haplogroup")]
    while stack:
        node, parent = stack.pop()
        name = node.attrib["name"]
        if name in groups:
            raise ValueError(f"Duplicate mtDNA haplogroup: {name}")
        groups[name] = (
            parent,
            *sorted(poly.text or "" for poly in node.findall("details/poly")),
        )
        stack.extend((child, name) for child in node.findall("haplogroup"))
    if not groups:
        raise ValueError("The mtDNA tree has no haplogroups")
    return groups


def mt_members(archive: zipfile.ZipFile) -> dict[str, Any]:
    files: dict[str, Any] = {}
    for member in sorted(archive.infolist(), key=lambda entry: entry.filename):
        if member.is_dir():
            continue
        name = member.filename
        if (
            name in files
            or PurePosixPath(name).as_posix() != name
            or PurePosixPath(name).is_absolute()
            or ".." in PurePosixPath(name).parts
            or "\\" in name
            or ":" in name
            or stat.S_ISLNK(member.external_attr >> 16)
        ):
            raise ValueError(f"Unexpected Haplogrep ZIP member: {name!r}")
        digest = hashlib.sha256()
        with archive.open(member) as stream:
            while chunk := stream.read(1 << 20):
                digest.update(chunk)
        files[name] = {"sha256": digest.hexdigest(), "size": member.file_size}
    if not {"tree.xml", "tree.yaml", "weights.txt"} <= files.keys():
        raise ValueError("Incomplete Haplogrep ZIP")
    return files


def stage_mt(
    args: argparse.Namespace, out: Path, pin: dict[str, Any]
) -> dict[str, Any]:
    current = version_key(pin["version"])
    candidate = version_key(args.version)
    verify(args.previous, pin["sha256"])
    archive = out / f"{args.tree}-{args.version}.zip"
    shutil.copyfile(args.archive, archive)
    verify(archive, args.sha256)
    if candidate == current:
        verify(archive, pin["sha256"])
    with zipfile.ZipFile(args.previous) as old, zipfile.ZipFile(archive) as new:
        changes = describe_changes(mt_groups(old), mt_groups(new))
        files = mt_members(new)
    entry = {
        **pin,
        "version": args.version,
        "url": mt_asset_url(args.tree, args.version),
        **file_pin(archive),
        "files": files,
    }
    # Keep upstream bytes and URL; this is a local copy for comparison only.
    written = {archive.name: file_pin(archive)}
    return {"entry": entry, "changes": changes, "files": written}


def inventory(folder: Path) -> dict[str, Any]:
    return {path.name: file_pin(path) for path in sorted(folder.iterdir())}


def stage_y(args: argparse.Namespace, out: Path, pin: dict[str, Any]) -> dict[str, Any]:
    verify(args.previous, pin["modules"]["tree"]["sha256"])
    positions_sha = pin["modules"]["positions"]["sha256"]
    build = [
        sys.executable,
        "-m",
        "scripts.build_yfull_tree",
        "--version",
        args.version,
        "--ybrowse-date",
        date.fromisoformat(args.ybrowse_date).isoformat(),
        "--release",
        str(args.release),
        "--previous-positions",
        str(args.previous_positions.resolve()),
        "--previous-positions-sha256",
        positions_sha,
        "--max-marker-drop-percent",
        str(args.max_marker_drop_percent),
    ]
    for name in Y_INPUTS:
        build.extend(
            (f"--{name}", str(getattr(args, name.replace("-", "_")).resolve()))
        )
    primary = out / "release"
    rebuilt = out / "rebuild"
    for folder in (primary, rebuilt):
        subprocess.run(
            [*build, "--output", str(folder.resolve())],
            cwd=ROOT,
            check=True,
        )
    written = inventory(primary)
    if written != inventory(rebuilt):
        raise ValueError(
            "Two builds from the same inputs produced different SHA-256 inventories"
        )
    shutil.rmtree(rebuilt)
    entry = {**pin, **read_pins(primary / "trees_entry.json")}
    changes = describe_changes(
        y_groups(args.previous), y_groups(primary / f"yfull-tree-{args.version}.tar.gz")
    )
    old_counts = previous_counts(args.previous_positions, positions_sha)
    info = read_pins(
        primary / f"yfull-ybrowse-positions-{args.version}.build_info.json"
    )
    new_counts = marker_counts(info)
    deltas = {
        kind: {
            "before": before,
            "after": new_counts[kind],
            "delta": new_counts[kind] - before,
        }
        for kind, before in old_counts.items()
    }
    return {
        "entry": entry,
        "changes": changes,
        "marker_counts": deltas,
        "max_marker_drop_percent": args.max_marker_drop_percent,
        "files": written,
    }


def stage_rights(path: Path, entry: dict[str, Any]) -> dict[str, Any]:
    rights = read_pins(path)
    records = rights["records"]
    tree = next(
        row
        for row in records
        if row["catalog"] == "yleaf-tree" and row["entries"] == ["yfull/tree"]
    )
    source = entry["modules"]["tree"]["source"]
    tree.update(
        source_url=source,
        license_url=f"{source.rsplit('/ytree/', 1)[0]}/LICENSE.md",
        attribution=(
            f"YFull YTree {entry['version']}; converted to WGSE's tree format. "
            "Retain the supplied LICENSE-YTree.md and identify changes."
        ),
    )
    index = next(
        i
        for i, row in enumerate(records)
        if row["catalog"] == "yleaf-tree" and "yfull/positions" in row["entries"]
    )
    positions = records[index]
    attribution = f"{entry['modules']['positions']['source']} WGSE adapted the snapshot into build-specific marker positions."
    # Older polarity packs still use their original snapshot.
    remaining = [name for name in positions["entries"] if name != "yfull/positions"]
    records[index : index + 1] = [
        {**positions, "entries": ["yfull/positions"], "attribution": attribution},
        *([{**positions, "entries": remaining}] if remaining else []),
    ]
    return rights


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def stage(
    args: argparse.Namespace,
    *,
    y_pins: Path = Y_PINS,
    mt_pins: Path = MT_PINS,
    rights: Path = RIGHTS,
) -> None:
    y = args.tree == "yfull"
    pins = y_pins if y else mt_pins
    manifest = read_pins(pins)
    pin = manifest["trees"][args.tree]
    current = version_key(pin["version"])
    candidate = version_key(args.version)
    if candidate < current:
        raise ValueError(
            f"Candidate {args.version} is older than pinned {pin['version']}"
        )
    if y and (args.release < 1 or (candidate == current and args.release == 1)):
        raise ValueError(
            "Use a new --release number when rebuilding a pinned YTree version"
        )
    if y and any(
        module["url"].split("/")[-2] == release_tag(args.version, args.release)
        for module in pin["modules"].values()
    ):
        raise ValueError(
            "Use a new release number; do not overwrite the shipped release"
        )
    args.output.mkdir(parents=True)
    result = stage_y(args, args.output, pin) if y else stage_mt(args, args.output, pin)
    entry = result.pop("entry")
    if y:
        write_json(args.output / rights.name, stage_rights(rights, entry))
    manifest["trees"][args.tree] = entry
    write_json(args.output / pins.name, manifest)
    write_json(
        args.output / "review.json",
        {
            "tree": args.tree,
            "pinned": pin["version"],
            "candidate": args.version,
            **result,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="tree", required=True)
    for tree in ("yfull", *MT_RELEASES):
        command = commands.add_parser(tree)
        command.add_argument("--version", required=True)
        command.add_argument(
            "--previous", required=True, type=Path, help="Shipped archive"
        )
        command.add_argument(
            "--output", required=True, type=Path, help="New staging directory"
        )
        if tree == "yfull":
            for name in Y_INPUTS:
                command.add_argument(f"--{name}", required=True, type=Path)
            command.add_argument("--ybrowse-date", required=True)
            command.add_argument("--release", type=int, default=1)
            command.add_argument("--previous-positions", required=True, type=Path)
            command.add_argument(
                "--max-marker-drop-percent", type=float, default=MAX_MARKER_DROP_PERCENT
            )
        else:
            command.add_argument(
                "--archive", required=True, type=Path, help="Unmodified upstream ZIP"
            )
            command.add_argument(
                "--sha256", required=True, help="Published upstream SHA-256"
            )
    try:
        stage(parser.parse_args())
    except (
        OSError,
        ValueError,
        KeyError,
        StopIteration,
        ET.ParseError,
        tarfile.TarError,
        zipfile.BadZipFile,
        subprocess.CalledProcessError,
    ) as exc:
        parser.exit(1, f"Could not stage refresh: {exc}\n")


if __name__ == "__main__":
    main()
