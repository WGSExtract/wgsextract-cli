#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the versioned YFull tree data modules for native Yleaf.

Usage (from the repository root):

    pixi run -e dev python scripts/build_yfull_tree.py \
        --ytree scratch/YTree --version 14.06.0 \
        --ybrowse scratch/ybrowse/snps_hg38.csv \
        --previous-positions <shipped archive> --previous-positions-sha256 <pinned SHA-256> \
        --chains <reference library> --release 2 \
        --ref-hg38 hs38DH.fa.gz --ref-hg19 hg19.fa.gz --ref-t2t chm13v2.0.fa.gz \
        --major-tables <yleaf data>/hg_prediction_tables/major_tables \
        --output out/yleaf-yfull/14.06.0

--ytree is a clone of https://github.com/YFullTeam/YTree (CC BY 4.0); the
tree is read from ``ytree/tree_<version>.zip`` as committed, never from the
working copy. Marker positions come from a YBrowse ``snps_hg38.csv`` snapshot
(http://ybrowse.org/gbrowse2/gff/, CC-BY-SA Thomas Krahn YSEQ), which changes
daily, so the snapshot itself is released with the pack. build_info.json
records every input's digest, including each reference's chrY sequence.

For every YTree branch (``*`` paragroups are not branches) each SNP of the
branch, given as aliases ``A/B/C``, becomes one marker row when its aliases name
exactly one GRCh38 chrY single-base substitution in YBrowse. Rows are
- dropped when the aliases disagree on position or alleles;
- lifted to GRCh37 with Ensembl's GRCh38_to_GRCh37 chain and to T2T-CHM13
  with the T2T consortium's grch38-chm13v2 chain (both as reference bootstrap
  v1 ships them; --chains is a folder holding them, such as a reference
  library), complementing the alleles on a reverse-strand chain block, and
  dropped unless they lift to exactly one chrY position;
- dropped in each build unless that build's reference base is the ancestral or
  the derived allele;
- also written to ``new_positions_ancient.txt`` unless the mutation is C->T or
  G->A (post-mortem deamination; Yleaf v4.1.9's ancient-DNA rule).

The output is two separately licensed data modules, each a reproducible
tar.gz with its own build_info.json, so the share-alike positions never mix
with the tree or with WGS Extract's code:

- ``yfull-tree-<version>.tar.gz``: Yleaf's ``tree.json`` and the YTree
  license (CC-BY-4.0); nothing from YBrowse.
- ``yfull-ybrowse-positions-<version>.tar.gz``: the hg19, hg38 and T2T
  ``new_positions*.txt`` tables and ``NOTICE-YBrowse.md`` (CC-BY-SA).

Both archives, their build_info.json files, the YTree license, the YBrowse
notice, the gzipped YBrowse snapshot and their SHA256SUMS are the assets of
the GitHub release ``yleaf-yfull-v<version>``, or ``yleaf-yfull-v<version>-<N>``
for a rebuild of the same tree passed ``--release N``. Use
``scripts.refresh_lineage_trees`` to stage the pins and rights for review.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import subprocess
import tarfile
import zipfile
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.liftover_chains import (
    GRCH38_TO_CHM13_CHAIN,
    GRCH38_TO_GRCH37_CHAIN,
    ChainSource,
)
from wgsextract_cli.core.y_liftover import YLiftOver, YPlacement, complement

if TYPE_CHECKING or __package__:
    from scripts.maintainer_files import bootstrap_chain
    from scripts.maintainer_files import sha256_file as sha256_file
    from scripts.maintainer_git import git_bytes, git_text
else:
    from maintainer_files import bootstrap_chain
    from maintainer_files import sha256_file as sha256_file
    from maintainer_git import git_bytes, git_text

YTREE_REPO = "https://github.com/YFullTeam/YTree"
YBROWSE_URL = "http://ybrowse.org/gbrowse2/gff/snps_hg38.csv"
# YBrowse's grant, as in the header of its snps_hg38.vcf.gz; it names no version.
YBROWSE_COPYRIGHT = "CC-BY-SA Thomas Krahn YSEQ (2022)."
TREE_LICENSE = "CC-BY-4.0"
POSITIONS_LICENSE = "CC-BY-SA (version not stated)"
LICENSE = f"{TREE_LICENSE} tree; {POSITIONS_LICENSE} YBrowse positions"
# Module id -> its reference-library folder and release archive stem.
MODULES = {"tree": "yfull-tree", "positions": "yfull-ybrowse-positions"}
RELEASE_URL = "https://github.com/WGSExtract/wgsextract-cli/releases/download"
ROOT_KEY = 'ROOT (Y-Chromosome "Adam")'
BASES = frozenset("ACGT")
# GRCh38 -> build chains, from reference bootstrap v1.
CHAINS: dict[str, ChainSource] = {
    "hg19": GRCH38_TO_GRCH37_CHAIN,
    "t2t": GRCH38_TO_CHM13_CHAIN,
}
DEAMINATION = frozenset({"C->T", "G->A"})
MAX_MARKER_DROP_PERCENT = 10.0

Marker = tuple[str, str, int, str, str]  # name, haplogroup, pos, anc, der


def git(checkout: Path, *args: str) -> str:
    return git_text("-C", str(checkout), *args).strip()


def read_ytree(checkout: Path, version: str) -> tuple[dict[str, Any], dict[str, str]]:
    """The YTree JSON of ``version`` as last committed, and where it came from."""
    member = f"ytree/tree_{version}.zip"
    if not git(checkout, "ls-tree", "HEAD", "--", member):
        raise SystemExit(
            f"{member} is not committed in {checkout}; is it a YTree clone?"
        )
    commit = git(checkout, "log", "-1", "--format=%H", "HEAD", "--", member)
    date = git(checkout, "log", "-1", "--format=%cs", "HEAD", "--", member)
    data = git_bytes("-C", str(checkout), "show", f"{commit}:{member}")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [n for n in archive.namelist() if n.endswith(".json")]
        if len(names) != 1:
            raise SystemExit(f"{member} should hold one JSON tree, has {names}")
        tree: dict[str, Any] = json.loads(archive.read(names[0]))
    source = {
        "repository": YTREE_REPO,
        "commit": commit,
        "file": member,
        "sha256": hashlib.sha256(data).hexdigest(),
        "committed": date,
    }
    return tree, source


def flatten(tree: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Yleaf's flat ``{node: [children]}`` tree and each branch's SNP groups.

    YTree's root has an empty id; ``*`` nodes are paragroups (samples without
    a known sub-branch), not branches, so Yleaf's tree omits them.
    """
    children: dict[str, list[str]] = {}
    snps: dict[str, list[str]] = {}
    stack = [(ROOT_KEY, tree)]
    while stack:
        name, node = stack.pop()
        kids = [c for c in node.get("children", []) if not c["id"].endswith("*")]
        if name in children:
            raise SystemExit(f"Duplicate YTree branch {name}")
        children[name] = [kid["id"] for kid in kids]
        if name != ROOT_KEY:
            snps[name] = [
                group.strip()
                for group in str(node.get("snps", "")).split(",")
                if group.strip()
            ]
        stack.extend((kid["id"], kid) for kid in reversed(kids))
    return children, snps


def read_ybrowse(path: Path, names: set[str]) -> dict[str, set[tuple[int, str, str]]]:
    """The GRCh38 chrY single-base substitutions of each YBrowse name in ``names``."""
    sites: dict[str, set[tuple[int, str, str]]] = {}
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            anc, der = row["allele_anc"].upper(), row["allele_der"].upper()
            if (
                row["Name"] not in names
                or row["seqid"] != "chrY"
                or row["start"] != row["end"]
                or anc not in BASES
                or der not in BASES
                or anc == der
            ):
                continue
            sites.setdefault(row["Name"], set()).add((int(row["start"]), anc, der))
    return sites


def resolve(
    snps: dict[str, list[str]], sites: dict[str, set[tuple[int, str, str]]]
) -> tuple[list[Marker], Counter[str]]:
    """One GRCh38 marker per SNP group whose aliases agree on one site."""
    markers: list[Marker] = []
    stats: Counter[str] = Counter()
    for haplogroup in sorted(snps):
        for group in snps[haplogroup]:
            stats["snp_groups"] += 1
            aliases = [a for a in group.split("/") if a]
            found = {site for a in aliases for site in sites.get(a, ())}
            if not found:
                stats["no_ybrowse_site"] += 1
                continue
            if len(found) > 1:
                stats["conflicting_sites"] += 1
                continue
            pos, anc, der = next(iter(found))
            name = next(a for a in aliases if a in sites)
            markers.append((name, haplogroup, pos, anc, der))
    return markers, stats


def lift(markers: list[Marker], chain: Path) -> tuple[list[Marker], Counter[str]]:
    lifter = YLiftOver(chain)
    lifted: list[Marker] = []
    stats: Counter[str] = Counter()
    for name, haplogroup, pos, anc, der in markers:
        placed = lifter.place(pos)
        if not isinstance(placed, YPlacement):
            stats["unlifted"] += 1
            continue
        if placed.reverse:
            anc, der = complement(anc), complement(der)
        lifted.append((name, haplogroup, placed.position, anc, der))
    return lifted, stats


def chr_y(reference: Path) -> tuple[str, str]:
    """The reference's chrY name and upper-case sequence (needs a faidx index)."""
    fai = Path(f"{reference}.fai")
    contigs = {
        line.split("\t")[0] for line in fai.read_text(encoding="utf-8").splitlines()
    }
    contig = next((c for c in ("chrY", "Y") if c in contigs), None)
    if contig is None:
        raise SystemExit(f"{reference} has no chrY")
    text = subprocess.check_output(
        ["samtools", "faidx", str(reference), contig], text=True, encoding="utf-8"
    )
    return contig, "".join(text.splitlines()[1:]).upper()


def sequence_identity(reference: Path, contig: str, sequence: str) -> dict[str, Any]:
    """Which chrY a build was checked against; md5 is the SAM/.dict ``M5``."""
    data = sequence.encode()
    return {
        "file": reference.name,
        "contig": contig,
        "length": len(sequence),
        "md5": hashlib.md5(data).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def gzip_snapshot(source: Path, target: Path) -> None:
    """A byte-reproducible gzip copy of the YBrowse snapshot."""
    with source.open("rb") as stream, target.open("wb") as out:
        with gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0) as gz:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                gz.write(chunk)


def reference_checked(
    markers: list[Marker], sequence: str
) -> tuple[list[Marker], Counter[str]]:
    kept: list[Marker] = []
    stats: Counter[str] = Counter()
    for marker in markers:
        pos, anc, der = marker[2:]
        base = sequence[pos - 1] if 0 < pos <= len(sequence) else "N"
        if base not in (anc, der):
            stats["reference_mismatch"] += 1
            continue
        kept.append(marker)
    return kept, stats


def reference_polarity(
    markers: list[Marker],
    sequence: str,
    children: dict[str, list[str]],
    haplogroup: str,
) -> Counter[str]:
    """Audit a reference lineage without guessing polarity from the FASTA.

    A broad known haplogroup does not resolve its descendants. Recurrence and
    ambiguous parentage also cannot establish an allele's evolutionary state.
    """
    stats: Counter[str] = Counter()
    if haplogroup not in children:
        return Counter({"unknown_reference_haplogroup": 1})
    parents: dict[str, set[str]] = {}
    for parent, kids in children.items():
        for child in kids:
            parents.setdefault(child, set()).add(parent)
    path = {haplogroup}
    node = haplogroup
    while node in parents:
        if len(parents[node]) != 1:
            return Counter({"ambiguous_reference_path": 1})
        node = next(iter(parents[node]))
        if node in path:
            raise ValueError("Cycle in reference haplogroup path")
        path.add(node)
    descendants: set[str] = set()
    pending = list(children[haplogroup])
    while pending:
        node = pending.pop()
        if node not in descendants:
            descendants.add(node)
            pending.extend(children.get(node, []))
    recurrent = Counter(marker[2] for marker in markers)
    for _, branch, pos, anc, der in markers:
        if recurrent[pos] != 1:
            stats["recurrent_not_audited"] += 1
        elif branch in descendants:
            stats["unresolved_reference_subclade"] += 1
        elif not 0 < pos <= len(sequence) or sequence[pos - 1] not in (anc, der):
            stats["reference_mismatch"] += 1
        elif branch in path:
            stats[
                "path_ref_derived" if sequence[pos - 1] == der else "path_ref_ancestral"
            ] += 1
        else:
            stats[
                "off_path_ref_ancestral"
                if sequence[pos - 1] == anc
                else "off_path_ref_derived"
            ] += 1
    return stats


def position_rows(markers: list[Marker], *, ancient: bool) -> Iterator[str]:
    for name, haplogroup, pos, anc, der in sorted(markers, key=lambda m: (m[2], m[1])):
        mutation = f"{anc}->{der}"
        if ancient and mutation in DEAMINATION:
            continue
        yield f"chrY\t{name}\t{haplogroup}\t{pos}\t{mutation}\t{anc}\t{der}\n"


def check_backbone(children: dict[str, list[str]], major_tables: Path) -> list[str]:
    """Yleaf's QC1 backbone groups the new tree lacks (should be none)."""
    intermediates = major_tables / "Intermediates.txt"
    if (
        not intermediates.is_file()
        or not intermediates.read_text(encoding="utf-8").strip()
    ):
        raise SystemExit(f"{intermediates} is missing or empty; check --major-tables")
    nodes = set(children) | {kid for kids in children.values() for kid in kids}
    wanted = set()
    for table in major_tables.glob("*.txt"):
        for line in table.read_text(encoding="utf-8").splitlines():
            name = line.split("\t")[0].strip()
            if name and "~" not in name:
                wanted.add(name)
    return sorted(wanted - nodes)


def write_pack(files: dict[str, bytes], archive: Path) -> dict[str, Any]:
    """A byte-reproducible tar.gz and its manifest entry."""
    with archive.open("wb") as stream:
        with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for name in sorted(files):
                    info = tarfile.TarInfo(name)
                    info.size = len(files[name])
                    info.mode = 0o644
                    tar.addfile(info, io.BytesIO(files[name]))
    return {
        name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for name, data in sorted(files.items())
    }


def _json(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode()


def marker_counts(info: dict[str, Any]) -> dict[str, int]:
    groups = info["positions"]["snp_groups"]
    # Each successfully resolved SNP group contributes one position before reference filtering.
    resolved = (
        groups["snp_groups"]
        - groups.get("no_ybrowse_site", 0)
        - groups.get("conflicting_sites", 0)
    )
    return {
        "resolved_positions": int(resolved),
        **{build: int(info["builds"][build]["markers"]) for build in ("hg38", *CHAINS)},
    }


def previous_counts(archive: Path, sha256: str) -> dict[str, int]:
    if sha256_file(archive) != sha256:
        raise SystemExit(
            f"{archive}: SHA-256 does not match the previous positions pin"
        )
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.extractfile("build_info.json")
        if member is None:
            raise SystemExit(f"{archive}: missing positions build_info.json")
        with member:
            return marker_counts(json.load(member))


def release_tag(version: str, release: int) -> str:
    return f"yleaf-yfull-v{version}" + (f"-{release}" if release > 1 else "")


def check_marker_drop(name: str, previous: int, current: int, limit: float) -> None:
    if previous > 0 and (drop := 100 * (previous - current) / previous) > limit:
        raise SystemExit(
            f"YFull {name}: {previous:,} -> {current:,} ({drop:.1f}% drop; limit {limit:g}%). "
            "Check the YBrowse snapshot, chains and reference inputs before raising "
            "--max-marker-drop-percent."
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--ytree", type=Path, required=True, help="YTree clone")
    parser.add_argument("--version", required=True, help="YTree version, e.g. 14.06.0")
    parser.add_argument("--ybrowse", type=Path, required=True, help="snps_hg38.csv")
    parser.add_argument("--previous-positions", type=Path, required=True)
    parser.add_argument("--previous-positions-sha256", required=True)
    parser.add_argument(
        "--max-marker-drop-percent", type=float, default=MAX_MARKER_DROP_PERCENT
    )
    parser.add_argument(
        "--ybrowse-date",
        help="Date the YBrowse snapshot was downloaded (default: its mtime).",
    )
    parser.add_argument(
        "--chains",
        type=Path,
        required=True,
        help="Folder holding reference bootstrap v1's chains (a reference library)",
    )
    parser.add_argument(
        "--release",
        type=int,
        default=1,
        help="Release of this tree version; past 1 the tag is yleaf-yfull-v<version>-<N>",
    )
    parser.add_argument("--ref-hg38", type=Path, required=True)
    parser.add_argument("--ref-hg19", type=Path, required=True)
    parser.add_argument("--ref-t2t", type=Path, required=True)
    for build, haplogroup in (("hg38", "R1b"), ("hg19", "R1b"), ("t2t", "J1")):
        parser.add_argument(
            f"--ref-haplogroup-{build}",
            default=haplogroup,
            help=f"Known chrY haplogroup for the {build} reference (default: {haplogroup}); an audit, not an allele-flipping rule",
        )
    parser.add_argument(
        "--major-tables",
        type=Path,
        required=True,
        help="Yleaf's hg_prediction_tables/major_tables (QC1 backbone)",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 0 <= args.max_marker_drop_percent < 100:
        parser.error("--max-marker-drop-percent must be at least 0 and less than 100")
    previous = previous_counts(args.previous_positions, args.previous_positions_sha256)

    tree, source = read_ytree(args.ytree, args.version)
    children, snps = flatten(tree)
    missing = check_backbone(children, args.major_tables)
    if missing:
        raise SystemExit(f"YTree {args.version} lacks Yleaf backbone groups {missing}")
    print(f"YTree {args.version}: {len(children) - 1} branches")

    aliases = {a for groups in snps.values() for g in groups for a in g.split("/")}
    sites = read_ybrowse(args.ybrowse, aliases)
    hg38, stats = resolve(snps, sites)
    if not hg38:
        raise SystemExit(
            f"No YTree markers resolved from {args.ybrowse}; check the YBrowse snapshot"
        )
    check_marker_drop(
        "resolved_positions",
        previous["resolved_positions"],
        len(hg38),
        args.max_marker_drop_percent,
    )
    by_build: dict[str, list[Marker]] = {"hg38": hg38}
    build_stats: dict[str, dict[str, Any]] = {}
    chains = {build: bootstrap_chain(args.chains, s) for build, s in CHAINS.items()}
    for build, chain in chains.items():
        by_build[build], build_stats[build] = lift(hg38, chain)
    build_stats["hg38"] = Counter()
    references = {"hg38": args.ref_hg38, "hg19": args.ref_hg19, "t2t": args.ref_t2t}
    identities: dict[str, dict[str, Any]] = {}
    for build, reference in references.items():
        contig, sequence = chr_y(reference)
        identities[build] = sequence_identity(reference, contig, sequence)
        identities[build]["haplogroup"] = getattr(args, f"ref_haplogroup_{build}")
        polarity = reference_polarity(
            by_build[build], sequence, children, identities[build]["haplogroup"]
        )
        by_build[build], checked = reference_checked(by_build[build], sequence)
        build_stats[build] = dict(Counter(build_stats[build]) + checked)
        build_stats[build]["polarity"] = dict(polarity)
        build_stats[build]["markers"] = len(by_build[build])
        check_marker_drop(
            build, previous[build], len(by_build[build]), args.max_marker_drop_percent
        )
        print(f"{build}: {build_stats[build]}")

    tree_files: dict[str, bytes] = {
        "tree.json": json.dumps(children, separators=(",", ":")).encode(),
        "LICENSE-YTree.md": git_bytes(
            "-C", str(args.ytree), "show", f"{source['commit']}:LICENSE.md"
        ),
    }
    position_files: dict[str, bytes] = {}
    for build, markers in by_build.items():
        for ancient, name in (
            (False, "new_positions.txt"),
            (True, "new_positions_ancient.txt"),
        ):
            text = "".join(position_rows(markers, ancient=ancient))
            position_files[f"{build}/{name}"] = text.encode()
    ybrowse_date = (
        args.ybrowse_date
        or datetime.fromtimestamp(args.ybrowse.stat().st_mtime, timezone.utc)
        .date()
        .isoformat()
    )
    version = args.version
    tag = release_tag(version, args.release)
    snapshot = f"ybrowse-snps_hg38-{ybrowse_date}.csv.gz"
    args.output.mkdir(parents=True, exist_ok=True)
    gzip_snapshot(args.ybrowse, args.output / snapshot)
    position_files["NOTICE-YBrowse.md"] = (
        "# YBrowse attribution\n\n"
        "The marker positions and alleles in `hg19/`, `hg38/` and `t2t/` are adapted\n"
        f"from YBrowse's `snps_hg38.csv` (<{YBROWSE_URL}>), retrieved {ybrowse_date}\n"
        f"and released unchanged as `{snapshot}`. YBrowse data: {YBROWSE_COPYRIGHT}\n"
        "They are shared under the same CC-BY-SA terms. The changes: SNP names were\n"
        f"matched to YFull YTree {version} branches, lifted to GRCh37 and T2T-CHM13,\n"
        "and filtered as described in build_info.json and\n"
        "scripts/build_yfull_tree.py.\n\n"
        "This data module is downloaded separately. It is not part of WGS Extract\n"
        "(GPL-3.0-or-later) or of the YFull YTree module (CC-BY-4.0), and these\n"
        "terms apply to this module only.\n"
    ).encode()
    tree_info = {"version": version, **source, "branches": len(children) - 1}
    tree_files["build_info.json"] = _json(
        {
            "module": MODULES["tree"],
            "license": TREE_LICENSE,
            "tree": tree_info,
            "script": "scripts/build_yfull_tree.py",
        }
    )
    position_files["build_info.json"] = _json(
        {
            "module": MODULES["positions"],
            "license": POSITIONS_LICENSE,
            "tree": {k: tree_info[k] for k in ("version", "commit", "sha256")},
            "positions": {
                "source": "YBrowse",
                "url": YBROWSE_URL,
                "retrieved": ybrowse_date,
                "sha256": sha256_file(args.ybrowse),
                "copyright": YBROWSE_COPYRIGHT,
                "archive": {
                    "url": f"{RELEASE_URL}/{tag}/{snapshot}",
                    "sha256": sha256_file(args.output / snapshot),
                },
                "snp_groups": dict(stats),
            },
            "references": identities,
            "liftover": {
                build: {"chain": chain.name, "sha256": sha256_file(chain)}
                for build, chain in chains.items()
            },
            "builds": build_stats,
            "script": "scripts/build_yfull_tree.py",
        }
    )

    label = f"YFull YTree {version}"
    notices = {
        "tree": (
            f"Licence: the {label} data module is {TREE_LICENSE}, YFull "
            "(LICENSE-YTree.md); it is not part of WGS Extract."
        ),
        "positions": (
            f"Licence: the YBrowse-derived Y marker positions for {label} are "
            f"CC-BY-SA, Thomas Krahn YSEQ (2022); a separate data module, not part "
            "of WGS Extract (NOTICE-YBrowse.md)."
        ),
    }
    licenses = {
        "tree": TREE_LICENSE,
        "positions": POSITIONS_LICENSE,
    }
    tree_source = f"{YTREE_REPO}/blob/{source['commit']}/{source['file']}"
    sources = {
        "tree": tree_source,
        "positions": (
            f"YBrowse snps_hg38.csv retrieved {ybrowse_date}, {YBROWSE_COPYRIGHT}"
        ),
    }
    released: list[str] = []
    modules: dict[str, dict[str, Any]] = {}
    for module, files in (("tree", tree_files), ("positions", position_files)):
        folder = MODULES[module]
        archive = args.output / f"{folder}-{version}.tar.gz"
        listing = write_pack(files, archive)
        info = args.output / f"{folder}-{version}.build_info.json"
        info.write_bytes(files["build_info.json"])
        released += [archive.name, info.name]
        modules[module] = {
            "folder": folder,
            "license": licenses[module],
            "source": sources[module],
            "notice": notices[module],
            "url": f"{RELEASE_URL}/{tag}/{archive.name}",
            "sha256": sha256_file(archive),
            "size": archive.stat().st_size,
            "files": listing,
        }
        print(f"Wrote {archive} ({archive.stat().st_size} bytes)")
    (args.output / "LICENSE-YTree.md").write_bytes(tree_files["LICENSE-YTree.md"])
    (args.output / "NOTICE-YBrowse.md").write_bytes(position_files["NOTICE-YBrowse.md"])
    released += ["LICENSE-YTree.md", "NOTICE-YBrowse.md", snapshot]
    (args.output / "SHA256SUMS").write_text(
        "".join(f"{sha256_file(args.output / n)}  {n}\n" for n in released),
        encoding="utf-8",
        newline="\n",
    )
    entry = {
        "name": "YFull YTree",
        "version": version,
        "date": source["committed"],
        "license": LICENSE,
        "source": tree_source,
        "terms": (
            f"YTree: {YTREE_REPO}/blob/{source['commit']}/LICENSE.md "
            f"({TREE_LICENSE}). YBrowse positions ({YBROWSE_URL}, retrieved "
            f'{ybrowse_date}): YBrowse\'s files state "{YBROWSE_COPYRIGHT}" with no '
            "CC-BY-SA version."
        ),
        "data": "modules",
        "modules": modules,
    }
    (args.output / "trees_entry.json").write_text(
        json.dumps(entry, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


if __name__ == "__main__":
    main()
