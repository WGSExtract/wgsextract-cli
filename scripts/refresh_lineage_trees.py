# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage a lineage tree refresh offline or fetch verified releases with --online."""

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
from collections import defaultdict
from datetime import date
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from typing import Any

from scripts.build_yfull_tree import (
    MAX_MARKER_DROP_PERCENT,
    ROOT_KEY,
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
from scripts.lineage_refresh_inputs import (
    check_digest,
    download,
    fetch_mt,
    fetch_y,
    verify,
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


def branch_signatures(groups: Groups) -> dict[tuple[str, ...], list[str]]:
    by_signature: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for name, signature in groups.items():
        if len(signature) > 1:
            by_signature[signature].append(name)
    return dict(by_signature)


def describe_changes(before: Groups, after: Groups) -> dict[str, Any]:
    changes = {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": sorted(
            name for name in before.keys() & after.keys() if before[name] != after[name]
        ),
    }
    old_signatures, new_signatures = branch_signatures(before), branch_signatures(after)
    renames = []
    for signature in old_signatures.keys() & new_signatures.keys():
        old, new = old_signatures[signature], new_signatures[signature]
        if len(old) == len(new) == 1 and old[0] not in after and new[0] not in before:
            renames.append({"from": old[0], "to": new[0]})
    renames.sort(key=lambda pair: (pair["from"], pair["to"]))
    return {
        "before": len(before),
        "after": len(after),
        "delta": len(after) - len(before),
        "possible_renames": {"count": len(renames), "examples": renames[:20]},
        **{
            kind: {"count": len(names), "examples": names[:20]}
            for kind, names in changes.items()
        },
    }


def y_groups(path: Path, positions: Path) -> Groups:
    with tarfile.open(path, "r:gz") as archive:
        member = archive.extractfile("tree.json")
        if member is None:
            raise ValueError(f"{path}: missing YTree JSON")
        with member:
            tree: dict[str, list[str]] = json.load(member)
    parents = {child: parent for parent, children in tree.items() for child in children}
    markers: dict[str, set[str]] = defaultdict(set)
    with tarfile.open(positions, "r:gz") as archive:
        rows = archive.extractfile("hg38/new_positions.txt")
        if rows is None:
            raise ValueError(f"{positions}: missing GRCh38 marker positions")
        with rows:
            for row in rows:
                _, _, branch, pos, _, ancestral, derived = row.decode().split()
                markers[branch].add(f"{pos}:{ancestral}>{derived}")
    return {
        name: (parents.get(name, ""), *sorted(markers[name]))
        for name in tree
        if name != ROOT_KEY
    }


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
            *sorted(
                {
                    poly.text.strip()
                    for poly in node.findall("details/poly")
                    if poly.text and poly.text.strip()
                }
            ),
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
    old_counts = previous_counts(args.previous_positions, positions_sha)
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
        y_groups(args.previous, args.previous_positions),
        y_groups(
            primary / f"yfull-tree-{args.version}.tar.gz",
            primary / f"yfull-ybrowse-positions-{args.version}.tar.gz",
        ),
    )
    info = read_pins(
        primary / f"yfull-ybrowse-positions-{args.version}.build_info.json"
    )
    if args.online:
        check_digest(
            info["positions"]["sha256"], args.ybrowse_sha256, "Built YBrowse snapshot"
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


def fetch_inputs(args: argparse.Namespace, pin: dict[str, Any]) -> dict[str, Any]:
    folder = args.output / "inputs"
    folder.mkdir()
    if args.tree == "yfull":
        verify(args.ybrowse, args.ybrowse_sha256)
        if not args.ybrowse.stat().st_size:
            raise ValueError("YBrowse snapshot is empty")
        args.ytree, licence = fetch_y(
            folder,
            args.version,
            args.ytree_revision,
            args.ytree_sha256,
            args.license_sha256,
        )
        tree, positions = (pin["modules"][key] for key in ("tree", "positions"))
        args.previous = download(
            tree["url"], folder / "previous-tree.tar.gz", tree["sha256"]
        )
        args.previous_positions = download(
            positions["url"], folder / "previous-positions.tar.gz", positions["sha256"]
        )
        return {
            "licence": licence,
            "ytree_revision": args.ytree_revision,
            "ytree_sha256": args.ytree_sha256,
            "ybrowse_sha256": args.ybrowse_sha256,
        }

    args.archive, args.sha256, licence = fetch_mt(
        folder, args.tree, args.version, args.license_sha256
    )
    args.previous = download(pin["url"], folder / "previous.zip", pin["sha256"])
    return {"licence": licence, "release_sha256": args.sha256}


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
    evidence = fetch_inputs(args, pin) if args.online else None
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
            **({"upstream": evidence} if evidence is not None else {}),
            **result,
        },
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="tree", required=True)
    for tree in ("yfull", *MT_RELEASES):
        command = commands.add_parser(tree)
        command.add_argument("--version", required=True)
        command.add_argument("--previous", type=Path, help="Shipped archive (offline)")
        command.add_argument(
            "--output", required=True, type=Path, help="New staging directory"
        )
        command.add_argument(
            "--online", action="store_true", help="Fetch public release inputs"
        )
        command.add_argument(
            "--license-sha256", help="SHA-256 of the reviewed upstream licence (online)"
        )
        if tree == "yfull":
            for name in Y_INPUTS:
                command.add_argument(f"--{name}", required=name != "ytree", type=Path)
            command.add_argument("--ybrowse-date", required=True)
            command.add_argument("--release", type=int, default=1)
            command.add_argument("--previous-positions", type=Path)
            command.add_argument(
                "--ytree-revision",
                help="Reviewed commit that introduced the YTree ZIP (online)",
            )
            command.add_argument(
                "--ytree-sha256", help="SHA-256 of the committed YTree ZIP (online)"
            )
            command.add_argument(
                "--ybrowse-sha256",
                help="SHA-256 of the reviewed local YBrowse CSV (online)",
            )
            command.add_argument(
                "--max-marker-drop-percent", type=float, default=MAX_MARKER_DROP_PERCENT
            )
        else:
            command.add_argument(
                "--archive", type=Path, help="Unmodified upstream ZIP (offline)"
            )
            command.add_argument(
                "--sha256", help="Published upstream SHA-256 (offline)"
            )
    args = parser.parse_args(argv)
    online = ["license-sha256"]
    offline = ["previous"]
    if args.tree == "yfull":
        online.extend(("ytree-revision", "ytree-sha256", "ybrowse-sha256"))
        offline.extend(("ytree", "previous-positions"))
    else:
        offline.extend(("archive", "sha256"))
    required, unused = (online, offline) if args.online else (offline, online)
    for flag in required:
        if getattr(args, flag.replace("-", "_")) is None:
            parser.error(
                f"--{flag} is required {'with' if args.online else 'without'} --online"
            )
    for flag in unused:
        if getattr(args, flag.replace("-", "_")) is not None:
            parser.error(
                f"--{flag} cannot be used {'with' if args.online else 'without'} --online"
            )
    return args


def main() -> None:
    args = parse_args()
    try:
        stage(args)
    except (
        OSError,
        HTTPException,
        ValueError,
        KeyError,
        StopIteration,
        ET.ParseError,
        tarfile.TarError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ) as exc:
        raise SystemExit(f"Could not stage refresh: {exc}") from None


if __name__ == "__main__":
    main()
