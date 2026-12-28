"""Build native Yleaf (Y-DNA) and Haplogrep 3 (mtDNA) trees from TheYtree snapshots.

This script converts offline TheYtree snapshot exports (JSON, JSONL, or TSV, plain
or gzipped) into local tree directories compatible with WGS Extract:

- ``y``: writes Yleaf ``tree.json``, per-build 7-column SNP position tables
  (``hg19``, ``hg38``, ``t2t`` via ``CP086569.2``), ancient-DNA transition-filtered
  tables, and ``audit.json`` (including optional per-build FASTA polarity and
  inversion-strand verification).
- ``mt``: converts hierarchical or flat mtDNA node/mutation exports into a
  Haplogrep 3 bundle (``tree.yaml``, rCRS-rooted ``tree.xml``, ``weights.txt``,
  and ``audit.json``), automatically re-rooting ``mt-MRCA``-based trees onto
  the rCRS node (default ``H2a2a1``).

No network requests are made and no third-party data is bundled.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import re
import shutil
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

ROOT_KEY = 'ROOT (Y-Chromosome "Adam")'
BUILDS = ("hg19", "hg38", "t2t")
ARCHAIC_NODES = frozenset({"Denisovans", "Neanderthals_And_Modern_Humans"})
VALID_BASES = frozenset("ACGT")
COMPLEMENT = str.maketrans("ACGT", "TGCA")
DEAMINATION_PAIRS = frozenset({("C", "T"), ("G", "A")})
MAX_DEPTH = 500

_Y_BUILD_COORD_KEYS: dict[str, tuple[str, ...]] = {
    "hg19": ("location_hg19", "hg19", "grch37", "pos_hg19"),
    "hg38": ("location_hg38", "location", "hg38", "grch38", "pos_hg38"),
    "t2t": (
        "location_t2t2",
        "CP0865692",
        "CP086569.2",
        "cp0865692",
        "t2t",
        "chm13",
        "pos_t2t",
    ),
}
_Y_BUILD_ALLELE_KEYS: dict[str, tuple[str, str]] = {
    "hg19": ("ref_hg19", "alt_hg19"),
    "hg38": ("ref_hg38", "alt_hg38"),
    "t2t": ("ref_t2t2", "alt_t2t2"),
}
_DEFAULT_REF_CLADES: dict[str, tuple[str, ...]] = {
    "hg19": ("R-M343", "R1b"),
    "hg38": ("R-M343", "R1b"),
    "t2t": ("J-L255", "J-M267", "J1"),
}

_MT_SNV_RE = re.compile(r"^([ACGT])?(\d+)([ACGT])(!?)$", re.IGNORECASE)
_MT_DEL_RANGE_RE = re.compile(r"^(\d+)-(\d+)d(!?)$", re.IGNORECASE)
_MT_DEL_SINGLE_RE = re.compile(r"^(\d+)d(!?)$", re.IGNORECASE)
_MT_INS_RE = re.compile(r"^(\d+)\.([0-9X]+)([ACGT]+)(!?)$", re.IGNORECASE)


def _open_text(path: Path) -> TextIO:
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8-sig")
    return path.open("r", encoding="utf-8-sig")


def _read_delimited(handle: Iterable[str], delimiter: str) -> list[dict[str, Any]]:
    """Read CSV/TSV rows while skipping blank and leading `#` comment lines."""
    lines = (
        line for line in handle if line.strip() and not line.lstrip('"').startswith("#")
    )
    return [dict(row) for row in csv.DictReader(lines, delimiter=delimiter)]


def _read_records(path: Path) -> list[dict[str, Any]]:
    """Read records from JSON (list or dict), JSONL, or CSV/TSV (plain or .gz)."""
    suffixes = [s.lower() for s in path.suffixes]
    fmt = (
        suffixes[-2]
        if len(suffixes) >= 2 and suffixes[-1] == ".gz"
        else (suffixes[-1] if suffixes else "")
    )
    with _open_text(path) as handle:
        if fmt in {".tsv", ".txt", ".csv"}:
            delimiter = "," if fmt == ".csv" else "\t"
            return _read_delimited(handle, delimiter)
        if fmt in {".jsonl", ".ndjson"}:
            return [json.loads(line) for line in handle if line.strip()]
        data = json.load(handle)
        if isinstance(data, list):
            return [dict(item) for item in data]
        if isinstance(data, Mapping):
            for key in ("items", "nodes", "mutations", "records"):
                if isinstance(data.get(key), list):
                    return [dict(item) for item in data[key]]
        raise ValueError(f"Unsupported record container in {path}")


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return False


def _parse_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _read_chr_y_fasta(fasta_path: Path) -> str:
    """Read a unique Y record, allowing custom names in single-record files."""
    target_chunks: list[str] = []
    current_is_y = False
    found_y = False
    records = 0
    with _open_text(fasta_path) as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            if line.startswith(">"):
                records += 1
                if records == 2 and not found_y:
                    target_chunks.clear()
                current_is_y = line[1:].split()[0].upper() in {
                    "CHRY",
                    "Y",
                    "NC_000024.9",
                    "NC_000024.10",
                    "NC_060948.1",
                    "CM000686.1",
                    "CM000686.2",
                    "CP086569",
                    "CP086569.1",
                    "CP086569.2",
                }
                if current_is_y and found_y:
                    raise ValueError(f"Multiple Y records in FASTA: {fasta_path}")
                found_y |= current_is_y
                continue
            if current_is_y or records == 1:
                target_chunks.append(line.upper())
    if records > 1 and not found_y:
        raise ValueError(f"No Y record in FASTA: {fasta_path}")
    seq_str = "".join(target_chunks)
    if not seq_str:
        raise ValueError(f"No sequence found in FASTA: {fasta_path}")
    return seq_str


def _validate_single_tree(parent_of: Mapping[str, str], label: str) -> str:
    """Validate that ``parent_of`` forms one connected, acyclic rooted tree."""
    roots = [n for n, p in parent_of.items() if not p or p not in parent_of]
    if len(roots) != 1:
        raise ValueError(
            f"Expected exactly one {label} root node, found {len(roots)}: {roots[:5]}"
        )
    root = roots[0]
    children: dict[str, list[str]] = defaultdict(list)
    for node, parent in parent_of.items():
        if node != root and parent in parent_of:
            children[parent].append(node)
    visited: set[str] = set()
    queue: deque[str] = deque([root])
    while queue:
        cur = queue.popleft()
        if cur in visited:
            raise ValueError(f"Cycle detected in {label} tree at {cur!r}")
        visited.add(cur)
        for child in children.get(cur, ()):
            queue.append(child)
    if len(visited) != len(parent_of):
        unreachable = sorted(set(parent_of) - visited)
        raise ValueError(
            f"Disconnected cycle or unreachable nodes in {label} tree: {unreachable[:5]}"
        )
    return root


def _is_mf_name(name: str, record: Mapping[str, Any]) -> bool:
    if "is_mf" in record:
        return _parse_bool(record["is_mf"])
    parts = re.split(r"[-_/]", name)
    return any(re.match(r"^MF\d+", part) for part in parts)


def _lineage_path(parent_of: Mapping[str, str], node: str) -> list[str]:
    path: list[str] = []
    seen: set[str] = set()
    cur = node
    while cur and cur not in seen:
        path.append(cur)
        seen.add(cur)
        cur = parent_of.get(cur, "")
    path.reverse()
    return path


def _descendants_of(children_map: Mapping[str, Sequence[str]], node: str) -> set[str]:
    desc: set[str] = set()
    queue = deque(children_map.get(node, ()))
    while queue:
        cur = queue.popleft()
        if cur in desc:
            continue
        desc.add(cur)
        queue.extend(children_map.get(cur, ()))
    return desc


def _extract_primary_marker(record: Mapping[str, Any]) -> str:
    raw = str(record.get("snpname") or record.get("marker") or "").strip()
    if raw:
        return raw.split("/", 1)[0].strip() or raw
    variants = record.get("snpname_variants")
    if isinstance(variants, list) and variants:
        return str(variants[0]).strip()
    return ""


def _extract_alleles(
    record: Mapping[str, Any], build: str | None = None
) -> tuple[str, str]:
    if build is not None:
        ref_key, alt_key = _Y_BUILD_ALLELE_KEYS[build]
        anc = str(record.get(ref_key) or "").strip().upper()
        der = str(record.get(alt_key) or "").strip().upper()
        if anc and der:
            return anc, der
    anc = str(record.get("ancestral") or record.get("ref") or "").strip().upper()
    der = str(record.get("derived") or record.get("alt") or "").strip().upper()
    return anc, der


def _extract_coord(record: Mapping[str, Any], build: str) -> int:
    for key in _Y_BUILD_COORD_KEYS[build]:
        if key in record:
            pos = _parse_int(record[key])
            if pos > 0:
                return pos
    return 0


def verify_y_build_alleles(
    markers: Sequence[tuple[str, str, int, str, str]],
    *,
    build: str,
    fasta_seq: str,
    parent_of: Mapping[str, str],
    children_map: Mapping[str, Sequence[str]],
    ref_clade: str | None = None,
) -> tuple[list[tuple[str, str, int, str, str]], dict[str, int]]:
    """Verify per-build Y alleles against reference FASTA, complementing inversions.

    ``markers`` is a sequence of ``(marker, haplogroup, pos, anc, der)``.
    """
    candidates = (ref_clade,) if ref_clade else _DEFAULT_REF_CLADES[build]
    resolved_ref = next((c for c in candidates if c and c in children_map), None)
    ref_path = set(_lineage_path(parent_of, resolved_ref)) if resolved_ref else set()
    ref_desc = _descendants_of(children_map, resolved_ref) if resolved_ref else set()

    stats: Counter[str] = Counter()
    verified: list[tuple[str, str, int, str, str]] = []
    seq_len = len(fasta_seq)
    pos_hgs: dict[int, set[str]] = defaultdict(set)
    for _, hg, pos, _, _ in markers:
        pos_hgs[pos].add(hg)
    recurrent_positions = {pos for pos, hgs in pos_hgs.items() if len(hgs) >= 2}

    for marker, hg, pos, anc, der in markers:
        if pos <= 0 or pos > seq_len:
            stats["out_of_range"] += 1
            continue
        base = fasta_seq[pos - 1]
        if base not in VALID_BASES:
            stats["ref_n_kept"] += 1
            verified.append((marker, hg, pos, anc, der))
            continue

        if resolved_ref is None or hg in ref_desc or pos in recurrent_positions:
            if base in (anc, der):
                stats["matched_ref_or_descendant"] += 1
                verified.append((marker, hg, pos, anc, der))
            elif base.translate(COMPLEMENT) in (anc, der):
                stats["inversion_complemented"] += 1
                verified.append(
                    (
                        marker,
                        hg,
                        pos,
                        anc.translate(COMPLEMENT),
                        der.translate(COMPLEMENT),
                    )
                )
            else:
                stats["reference_mismatch_dropped"] += 1
            continue

        expected = der if hg in ref_path else anc
        if base == expected:
            stats["verified_exact"] += 1
            verified.append((marker, hg, pos, anc, der))
        elif base.translate(COMPLEMENT) == expected:
            stats["inversion_complemented"] += 1
            verified.append(
                (
                    marker,
                    hg,
                    pos,
                    anc.translate(COMPLEMENT),
                    der.translate(COMPLEMENT),
                )
            )
        else:
            stats["polarity_conflict_dropped"] += 1

    return verified, dict(stats)


def build_y_tree(
    nodes: Sequence[Mapping[str, Any]],
    mutations: Sequence[Mapping[str, Any]],
    output_dir: Path,
    *,
    exclude_mf: bool = False,
    prune_archaic: bool = False,
    drop_orphans: bool = False,
    include_under_observation: bool = False,
    include_badregion: bool = False,
    fastas: Mapping[str, Path] | None = None,
    ref_clades: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Convert TheYtree Y-DNA nodes & mutations into a native Yleaf tree directory."""
    raw_parent: dict[str, str] = {}
    node_records: dict[str, Mapping[str, Any]] = {}
    dropped_paragroups = 0
    for rec in nodes:
        name = str(rec.get("name") or "").strip()
        if not name:
            continue
        if name.endswith("*"):
            dropped_paragroups += 1
            continue
        parent = str(rec.get("parent_name") or rec.get("parentname") or "").strip()
        if name in node_records and raw_parent[name] != parent:
            raise ValueError(
                f"Node {name!r} has conflicting parents: {raw_parent[name]!r} vs {parent!r}"
            )
        node_records[name] = rec
        raw_parent[name] = parent

    if not node_records:
        raise ValueError("No Y-DNA nodes found in input.")

    dropped_orphans: list[str] = []
    if drop_orphans:
        orphan_roots = [n for n, p in raw_parent.items() if p and p not in node_records]
        if orphan_roots:
            orig_kids: dict[str, list[str]] = defaultdict(list)
            for node, parent in raw_parent.items():
                if parent and parent in node_records:
                    orig_kids[parent].append(node)
            to_drop: set[str] = set()
            for orphan in orphan_roots:
                to_drop.add(orphan)
                to_drop |= _descendants_of(orig_kids, orphan)
            dropped_orphans = sorted(to_drop)
            for orphan in dropped_orphans:
                raw_parent.pop(orphan, None)
                node_records.pop(orphan, None)

    source_root = _validate_single_tree(raw_parent, "Y-DNA")

    # Optionally exclude MF nodes or archaic outgroups while preserving connectivity.
    excluded: set[str] = set()
    dropped_subtrees: set[str] = set()
    if exclude_mf:
        excluded |= {
            n
            for n, rec in node_records.items()
            if n != source_root and _is_mf_name(n, rec)
        }
    if prune_archaic:
        if "Neanderthals_And_Modern_Humans" in node_records:
            excluded.add("Neanderthals_And_Modern_Humans")
        if "Denisovans" in node_records:
            orig_children: dict[str, list[str]] = defaultdict(list)
            for node, parent in raw_parent.items():
                if parent and parent in node_records:
                    orig_children[parent].append(node)
            dropped_subtrees = {"Denisovans"} | _descendants_of(
                orig_children, "Denisovans"
            )
            excluded |= dropped_subtrees

    def nearest_kept_ancestor(node: str) -> str:
        cur = raw_parent.get(node, "")
        seen: set[str] = {node}
        while cur and cur in excluded and cur not in seen:
            seen.add(cur)
            cur = raw_parent.get(cur, "")
        return cur

    # Build clean parent -> children adjacency.
    kept_parent: dict[str, str] = {}
    children_map: dict[str, list[str]] = defaultdict(list)
    for name in sorted(node_records):
        if name in excluded or name in dropped_subtrees:
            continue
        if name == source_root:
            kept_parent[name] = ""
            children_map.setdefault(name, [])
            continue
        parent = nearest_kept_ancestor(name)
        if not parent or parent not in node_records:
            continue
        kept_parent[name] = parent
        children_map[parent].append(name)
        children_map.setdefault(name, [])

    # Drop any disconnected subtrees (e.g. descendants of pruned Denisovans) and check cycles/depth.
    reachable: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque([(source_root, 0)])
    while queue:
        cur, depth = queue.popleft()
        if cur in reachable:
            raise ValueError(f"Cycle detected in Y-DNA tree at {cur!r}")
        if depth > MAX_DEPTH:
            raise ValueError(
                f"Y-DNA tree depth exceeded MAX_DEPTH={MAX_DEPTH} at {cur!r}"
            )
        reachable[cur] = depth
        for child in sorted(children_map.get(cur, ())):
            queue.append((child, depth + 1))

    # Map source_root onto Yleaf's canonical ROOT_KEY.
    yleaf_tree: dict[str, list[str]] = {}
    yleaf_parent: dict[str, str] = {}
    for node in sorted(reachable):
        key = ROOT_KEY if node == source_root else node
        kids = [c for c in sorted(children_map.get(node, ())) if c in reachable]
        yleaf_tree[key] = kids
        if node == source_root:
            yleaf_parent[key] = ""
        else:
            parent = kept_parent[node]
            yleaf_parent[key] = ROOT_KEY if parent == source_root else parent

    # Filter and partition mutations by build.
    mut_stats: Counter[str] = Counter()
    per_build_raw: dict[str, dict[tuple[str, int], tuple[str, str, int, str, str]]] = {
        b: {} for b in BUILDS
    }
    for rec in mutations:
        mut_stats["total_mutations"] += 1
        if not include_under_observation and _parse_bool(rec.get("under_observation")):
            mut_stats["skipped_under_observation"] += 1
            continue
        if not include_badregion and (
            _parse_bool(rec.get("badregion")) or _parse_bool(rec.get("is_bad_region"))
        ):
            mut_stats["skipped_badregion"] += 1
            continue
        mtype = str(rec.get("mutation_type") or "").strip().upper()
        if mtype and mtype not in {"SNV", "SNP"}:
            mut_stats["skipped_non_snv"] += 1
            continue

        hg = str(rec.get("haplogroup") or "").strip()
        if hg == source_root:
            hg = ROOT_KEY
        elif hg not in reachable:
            mut_stats["skipped_unknown_clade"] += 1
            continue

        marker = _extract_primary_marker(rec)
        if not marker:
            mut_stats["skipped_missing_marker"] += 1
            continue

        any_coord = False
        any_valid_allele = False
        for build in BUILDS:
            pos = _extract_coord(rec, build)
            if pos <= 0:
                continue
            any_coord = True
            anc, der = _extract_alleles(rec, build)
            if anc not in VALID_BASES or der not in VALID_BASES or anc == der:
                mut_stats[f"skipped_invalid_alleles_{build}"] += 1
                continue
            any_valid_allele = True
            pos_key = (hg, pos)
            if pos_key not in per_build_raw[build]:
                per_build_raw[build][pos_key] = (marker, hg, pos, anc, der)
            else:
                mut_stats[f"deduped_{build}"] += 1
        if not any_coord:
            mut_stats["skipped_no_coordinates"] += 1
        elif not any_valid_allele:
            mut_stats["skipped_invalid_alleles"] += 1

    output_dir.mkdir(parents=True, exist_ok=True)
    pos_dir = output_dir / "positions"
    pos_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "tree.json").write_text(
        json.dumps(yleaf_tree, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    build_audits: dict[str, Any] = {}
    for build in BUILDS:
        rows = sorted(per_build_raw[build].values(), key=lambda r: (r[2], r[1], r[0]))
        fasta_audit: dict[str, int] = {}
        if fastas and build in fastas:
            fasta_seq = _read_chr_y_fasta(fastas[build])
            rows, fasta_audit = verify_y_build_alleles(
                rows,
                build=build,
                fasta_seq=fasta_seq,
                parent_of=yleaf_parent,
                children_map=yleaf_tree,
                ref_clade=(ref_clades or {}).get(build),
            )
        lines = [
            f"chrY\t{marker}\t{hg}\t{pos}\t{anc}->{der}\t{anc}\t{der}\n"
            for marker, hg, pos, anc, der in rows
        ]
        ancient_lines = [
            f"chrY\t{marker}\t{hg}\t{pos}\t{anc}->{der}\t{anc}\t{der}\n"
            for marker, hg, pos, anc, der in rows
            if (anc, der) not in DEAMINATION_PAIRS
        ]
        (pos_dir / f"{build}.txt").write_text("".join(lines), encoding="utf-8")
        (pos_dir / f"{build}_ancient.txt").write_text(
            "".join(ancient_lines), encoding="utf-8"
        )
        build_audits[build] = {
            "markers": len(lines),
            "ancient_markers": len(ancient_lines),
            "fasta_audit": fasta_audit,
        }

    audit = {
        "schema": "theytree-y-yleaf-v1",
        "nodes": len(yleaf_tree),
        "max_depth": max(reachable.values(), default=0),
        "dropped_paragroups": dropped_paragroups,
        "dropped_orphans": dropped_orphans,
        "excluded_nodes": len(excluded),
        "options": {
            "exclude_mf": exclude_mf,
            "prune_archaic": prune_archaic,
            "include_under_observation": include_under_observation,
            "include_badregion": include_badregion,
        },
        "mutation_stats": dict(mut_stats),
        "builds": build_audits,
    }
    (output_dir / "audit.json").write_text(
        json.dumps(audit, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return audit


# ---------------------------------------------------------------------------
# mtDNA (Haplogrep 3) conversion & rCRS re-rooting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MtMutation:
    notation: str
    pos: int
    ref: str = ""
    alt: str = ""
    kind: str = "SNV"
    back: bool = False

    def inverted(self) -> MtMutation:
        """Invert mutation direction when traversing an edge in reverse (child -> parent)."""
        if self.kind == "SNV":
            if self.ref not in VALID_BASES:
                raise ValueError(
                    f"Cannot reverse shorthand SNV {self.notation!r} on the "
                    "rCRS re-rooting path without an explicit ancestral base."
                )
            return MtMutation(
                notation=f"{self.pos}{self.ref}",
                pos=self.pos,
                ref=self.alt,
                alt=self.ref,
                kind="SNV",
                back=False,
            )
        raise ValueError(
            f"Cannot safely reverse {self.kind} mutation {self.notation!r} on the "
            "rCRS re-rooting path; supply an rCRS-rooted snapshot or explicit SNV path."
        )


def normalize_mt_mutation(raw: str | Mapping[str, Any]) -> list[MtMutation]:
    """Normalize a string or structured mtDNA mutation into Haplogrep notation."""
    if isinstance(raw, Mapping):
        notation = str(raw.get("notation") or "").strip()
        pos = _parse_int(raw.get("pos"))
        ref = str(raw.get("ref") or "").strip().upper()
        alt = str(raw.get("alt") or "").strip().upper()
        mtype = str(raw.get("type") or "").strip().upper()
        back = _parse_bool(raw.get("back_mutation"))
        if notation:
            if back and not notation.endswith("!"):
                notation = f"{notation}!"
            parsed = normalize_mt_mutation(notation)
            if len(parsed) == 1:
                m = parsed[0]
                is_back = m.back or back
                norm_notation = m.notation
                if is_back and not norm_notation.endswith("!"):
                    norm_notation = f"{norm_notation}!"
                if (
                    (ref and not m.ref)
                    or (alt and not m.alt)
                    or is_back != m.back
                    or norm_notation != m.notation
                ):
                    return [
                        MtMutation(
                            notation=norm_notation,
                            pos=m.pos,
                            ref=m.ref or ref,
                            alt=m.alt or alt,
                            kind=m.kind,
                            back=is_back,
                        )
                    ]
            return parsed
        if pos <= 0:
            raise ValueError(f"mtDNA mutation missing positive position: {raw!r}")
        suffix = "!" if back else ""
        if mtype == "DEL" or (mtype != "INS" and alt in {"-", "D", "DEL"}):
            return [
                MtMutation(
                    f"{pos}d{suffix}", pos, ref=ref, alt="-", kind="DEL", back=back
                )
            ]
        if mtype == "INS" or (not mtype and ref in {"-", ""}):
            if not alt or not VALID_BASES.issuperset(alt):
                raise ValueError(f"Invalid mtDNA insertion allele {alt!r} in {raw!r}")
            return [
                MtMutation(
                    f"{pos}.1{alt}{suffix}",
                    pos,
                    ref="-",
                    alt=alt,
                    kind="INS",
                    back=back,
                )
            ]
        if alt not in VALID_BASES:
            raise ValueError(f"Unsupported mtDNA SNV alt allele {alt!r} in {raw!r}")
        return [
            MtMutation(
                f"{pos}{alt}{suffix}", pos, ref=ref, alt=alt, kind="SNV", back=back
            )
        ]

    text = str(raw).strip()
    if not text:
        return []
    if match := _MT_DEL_RANGE_RE.match(text):
        start, end = int(match.group(1)), int(match.group(2))
        if start > end:
            raise ValueError(f"Reversed mtDNA deletion range: {text}")
        back = bool(match.group(3))
        suffix = "!" if back else ""
        return [
            MtMutation(f"{p}d{suffix}", p, ref="", alt="-", kind="DEL", back=back)
            for p in range(start, end + 1)
        ]
    if match := _MT_DEL_SINGLE_RE.match(text):
        pos = int(match.group(1))
        back = bool(match.group(2))
        suffix = "!" if back else ""
        return [
            MtMutation(f"{pos}d{suffix}", pos, ref="", alt="-", kind="DEL", back=back)
        ]
    if match := _MT_INS_RE.match(text):
        pos = int(match.group(1))
        idx = match.group(2).upper()
        seq = match.group(3).upper()
        back = bool(match.group(4))
        suffix = "!" if back else ""
        return [
            MtMutation(
                f"{pos}.{idx}{seq}{suffix}",
                pos,
                ref="-",
                alt=seq,
                kind="INS",
                back=back,
            )
        ]
    if match := _MT_SNV_RE.match(text):
        ref = (match.group(1) or "").upper()
        pos = int(match.group(2))
        alt = match.group(3).upper()
        back = bool(match.group(4))
        suffix = "!" if back else ""
        return [
            MtMutation(
                f"{pos}{alt}{suffix}", pos, ref=ref, alt=alt, kind="SNV", back=back
            )
        ]
    raise ValueError(f"Unrecognized mtDNA mutation notation: {text!r}")


def _parse_mt_input(
    payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str], dict[str, list[MtMutation]], dict[str, Any]]:
    """Parse nested or flat mtDNA JSON into parent map, edge mutations, and metadata."""
    meta: dict[str, Any] = {}
    parent_of: dict[str, str] = {}
    edge_muts: dict[str, list[MtMutation]] = {}

    def walk_nested(node: Mapping[str, Any], parent: str) -> None:
        name = str(node.get("name") or "").strip()
        if not name:
            raise ValueError("Nested mtDNA node missing 'name'.")
        if name in parent_of:
            raise ValueError(f"Duplicate mtDNA haplogroup node: {name!r}")
        parent_of[name] = parent
        muts: list[MtMutation] = []
        for item in node.get("mutations") or ():
            muts.extend(normalize_mt_mutation(item))
        edge_muts[name] = muts
        for child in node.get("children") or ():
            walk_nested(child, name)

    if isinstance(payload, Mapping):
        meta = {
            k: v for k, v in payload.items() if k not in {"tree", "nodes", "children"}
        }
        if isinstance(payload.get("tree"), Mapping):
            walk_nested(payload["tree"], "")
            return parent_of, edge_muts, meta
        if isinstance(payload.get("nodes"), list):
            records = payload["nodes"]
        elif "name" in payload:
            walk_nested(payload, "")
            return parent_of, edge_muts, meta
        else:
            raise ValueError(
                "mtDNA JSON must contain 'tree', 'nodes', or a root 'name'."
            )
    else:
        records = payload

    for rec in records:
        name = str(rec.get("name") or "").strip()
        if not name:
            continue
        if name in parent_of:
            raise ValueError(f"Duplicate mtDNA haplogroup node: {name!r}")
        parent_of[name] = str(
            rec.get("parent_name") or rec.get("parentname") or ""
        ).strip()
        muts = []
        for item in rec.get("mutations") or ():
            muts.extend(normalize_mt_mutation(item))
        edge_muts[name] = muts

    return parent_of, edge_muts, meta


def reroot_mt_tree(
    parent_of: Mapping[str, str],
    edge_muts: Mapping[str, Sequence[MtMutation]],
    rcrs_node: str,
) -> tuple[str, dict[str, list[str]], dict[str, list[str]]]:
    """Re-root an ``mt-MRCA``/RSRS tree onto ``rcrs_node`` (e.g. ``H2a2a1``).

    Returns ``(root_name, children_map, node_polys)`` where every node's polys
    are relative to ``rcrs_node`` along the path downward from ``rcrs_node``.
    """
    if rcrs_node not in parent_of:
        raise ValueError(f"rCRS node {rcrs_node!r} not found in mtDNA tree.")

    orig_children: dict[str, list[str]] = defaultdict(list)
    for node, parent in parent_of.items():
        orig_children.setdefault(node, [])
        if parent and parent in parent_of:
            orig_children[parent].append(node)

    spine = _lineage_path(parent_of, rcrs_node)
    spine_set = set(spine)
    new_children: dict[str, list[str]] = defaultdict(list)
    new_polys: dict[str, list[str]] = {}

    # 1. Invert every edge along spine: rcrs_node -> ... -> orig_root.
    new_polys[rcrs_node] = []
    for idx in range(len(spine) - 1, 0, -1):
        child = spine[idx]
        parent = spine[idx - 1]
        new_children[child].append(parent)
        new_polys[parent] = [m.inverted().notation for m in edge_muts.get(child, ())]

    # 2. Keep every off-spine edge in its original direction.
    for node in sorted(parent_of):
        new_children.setdefault(node, [])
        for child in sorted(orig_children.get(node, ())):
            if node in spine_set and child in spine_set:
                continue
            new_children[node].append(child)
            new_polys[child] = [m.notation for m in edge_muts.get(child, ())]

    for node in new_children:
        new_children[node] = sorted(new_children[node])

    return rcrs_node, dict(new_children), new_polys


def _build_phylotree_xml(
    root: str,
    children_map: Mapping[str, Sequence[str]],
    node_polys: Mapping[str, Sequence[str]],
) -> str:
    phylotree = ET.Element("phylotree")

    def make_elem(name: str, parent_el: ET.Element) -> None:
        hg_el = ET.SubElement(parent_el, "haplogroup", {"name": name})
        details_el = ET.SubElement(
            hg_el, "details", {"accessionNr": "", "reference": ""}
        )
        for poly in node_polys.get(name, ()):
            poly_el = ET.SubElement(details_el, "poly")
            poly_el.text = poly
        for child in children_map.get(name, ()):
            make_elem(child, hg_el)

    make_elem(root, phylotree)
    ET.indent(phylotree, space="  ")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        + ET.tostring(phylotree, encoding="unicode")
        + "\n"
    )


def _compute_weights(
    node_polys: Mapping[str, Sequence[str]],
) -> list[tuple[str, float]]:
    counts: Counter[str] = Counter()
    for polys in node_polys.values():
        for poly in set(polys):
            counts[poly] += 1
    return sorted((poly, round(1.0 / count, 6)) for poly, count in counts.items())


def build_mt_tree(
    payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    output_dir: Path,
    *,
    tree_id: str = "theytree-rcrs",
    version: str | None = None,
    name: str = "TheYtree MT Tree",
    rcrs_node: str | None = None,
    rcrs_fasta: Path | None = None,
    support_dir: Path | None = None,
) -> dict[str, Any]:
    """Convert a TheYtree mtDNA JSON snapshot into a Haplogrep 3 tree folder."""
    parent_of, edge_muts, meta = _parse_mt_input(payload)
    if not parent_of:
        raise ValueError("No mtDNA nodes found in input.")

    resolved_version = version or str(meta.get("version") or "1.0").strip()
    orig_root = _validate_single_tree(parent_of, "mtDNA")

    target_rcrs = rcrs_node or str(meta.get("rcrs_node") or "H2a2a1").strip()
    coord_ref = str(meta.get("coordinate_reference") or "").strip().lower()
    rerooted = False

    if orig_root == target_rcrs and coord_ref == "rcrs":
        children_map: dict[str, list[str]] = defaultdict(list)
        for node, parent in parent_of.items():
            children_map.setdefault(node, [])
            if parent and parent in parent_of:
                children_map[parent].append(node)
        for node in children_map:
            children_map[node].sort()
        xml_root = orig_root
        node_polys = {
            node: [m.notation for m in edge_muts.get(node, ())] for node in parent_of
        }
    elif target_rcrs in parent_of:
        xml_root, children_map, node_polys = reroot_mt_tree(
            parent_of, edge_muts, target_rcrs
        )
        rerooted = True
    else:
        raise ValueError(
            f"mtDNA tree root is {orig_root!r} and rCRS node {target_rcrs!r} was not found; "
            "pass --rcrs-node to specify the rCRS haplogroup."
        )

    reference = rcrs_fasta
    if reference is None and support_dir is not None:
        reference = support_dir / "rcrs.fasta"
    if reference is None or not reference.is_file():
        raise ValueError(
            "mtDNA bundle requires rcrs.fasta: pass --rcrs-fasta or --support-dir "
            "containing rcrs.fasta."
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    xml_text = _build_phylotree_xml(xml_root, children_map, node_polys)
    (output_dir / "tree.xml").write_text(xml_text, encoding="utf-8")

    weights = _compute_weights(node_polys)
    weights_lines = [f"{poly}\t{w}\t{w}\t{w}\t{w}\t{w}\n" for poly, w in weights]
    (output_dir / "weights.txt").write_text("".join(weights_lines), encoding="utf-8")

    # Index offsets and sequence names belong to the exact FASTA supplied
    # alongside them, not to an override or a previous build.
    copied_support = ["rcrs.fasta"]
    shutil.copy2(reference, output_dir / "rcrs.fasta")
    for fname in ("rcrs.fasta.fai", "rcrs.dict"):
        (output_dir / fname).unlink(missing_ok=True)
    if support_dir is not None:
        indexes = ("rcrs.fasta.fai", "rcrs.dict") if rcrs_fasta is None else ()
        for fname in (*indexes, "mtdna.gff", "mtdna.aac.txt", "rules.csv"):
            src = support_dir / fname
            if src.is_file():
                shutil.copy2(src, output_dir / fname)
                copied_support.append(fname)
    # Haplogrep 3 requires gff and aacTable paths in tree.yaml; create empty
    # placeholders when no support directory supplied them.
    for stub in ("mtdna.gff", "mtdna.aac.txt"):
        stub_path = output_dir / stub
        if not stub_path.is_file():
            stub_path.write_text("", encoding="utf-8")

    yaml_lines = [
        f"id: {json.dumps(tree_id)}",
        f"version: {json.dumps(resolved_version)}",
        f"name: {json.dumps(name)}",
        "tree: tree.xml",
        "weights: weights.txt",
        "fasta: rcrs.fasta",
        "gff: mtdna.gff",
        "aacTable: mtdna.aac.txt",
    ]
    if (output_dir / "rules.csv").is_file():
        yaml_lines.append("alignmentRules: rules.csv")
    (output_dir / "tree.yaml").write_text(
        "\n".join(yaml_lines) + "\n", encoding="utf-8"
    )

    audit = {
        "schema": "theytree-mt-haplogrep3-v1",
        "id": tree_id,
        "version": resolved_version,
        "nodes": len(parent_of),
        "xml_root": xml_root,
        "rerooted_to_rcrs": rerooted,
        "unique_polymorphisms": len(weights),
        "support_files": copied_support,
    }
    (output_dir / "audit.json").write_text(
        json.dumps(audit, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return audit


def _load_y_inputs(
    *,
    snapshot: Path | None,
    nodes_path: Path | None,
    mutations_path: Path | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if snapshot is not None:
        if snapshot.suffix.lower() == ".zip":
            with zipfile.ZipFile(snapshot) as zf:
                names = zf.namelist()
                struct_candidates = sorted(
                    n
                    for n in names
                    if "tree_structure" in n.lower() and n.lower().endswith(".csv")
                )
                snp_candidates = sorted(
                    n
                    for n in names
                    if "tree_snp_relations" in n.lower() and n.lower().endswith(".csv")
                )
                if not struct_candidates or not snp_candidates:
                    raise ValueError(
                        f"Zip snapshot {snapshot} must contain tree_structure*.csv and tree_snp_relations*.csv."
                    )
                with zf.open(struct_candidates[0]) as sf:
                    nodes = _read_delimited(
                        io.TextIOWrapper(sf, encoding="utf-8-sig"), ","
                    )
                with zf.open(snp_candidates[0]) as mf:
                    mutations = _read_delimited(
                        io.TextIOWrapper(mf, encoding="utf-8-sig"), ","
                    )
                return nodes, mutations
        if snapshot.is_dir():
            n_candidates = sorted(snapshot.glob("nodes.*"))
            m_candidates = sorted(snapshot.glob("mutations.*"))
            if not n_candidates or not m_candidates:
                raise ValueError(
                    f"Snapshot directory {snapshot} must contain nodes.* and mutations.*"
                )
            return _read_records(n_candidates[0]), _read_records(m_candidates[0])
        with _open_text(snapshot) as handle:
            data = json.load(handle)
        if (
            not isinstance(data, Mapping)
            or "nodes" not in data
            or "mutations" not in data
        ):
            raise ValueError(
                f"Snapshot file {snapshot} must contain 'nodes' and 'mutations'."
            )
        return [dict(r) for r in data["nodes"]], [dict(r) for r in data["mutations"]]
    if nodes_path is None or mutations_path is None:
        raise ValueError("Provide either --snapshot or both --nodes and --mutations.")
    return _read_records(nodes_path), _read_records(mutations_path)


def _write_deterministic_tar_gz(
    archive: Path, payload_files: Mapping[str, bytes]
) -> tuple[str, int, dict[str, dict[str, Any]]]:
    """Write a deterministic ``.tar.gz`` and return ``(sha256, size, file_manifest)``."""
    listing: dict[str, dict[str, Any]] = {}
    with (
        archive.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        for rel in sorted(payload_files):
            data = payload_files[rel]
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tar.addfile(info, io.BytesIO(data))
            listing[rel] = {
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
    raw_bytes = archive.read_bytes()
    return hashlib.sha256(raw_bytes).hexdigest(), len(raw_bytes), listing


def write_y_pack(
    output_dir: Path,
    *,
    version: str,
    release_date: str = "",
    doi: str = "10.5281/zenodo.23127326",
    release_tag: str | None = None,
) -> dict[str, Any]:
    """Package converted Yleaf files into deterministic CC-BY-4.0 tree + positions modules."""
    tag = release_tag or f"yleaf-theytree-{version}-1"
    notice = (
        "# TheYtree Y-DNA Data Attribution\n\n"
        f"Derived from TheYtree paternal Y-DNA data package `{version}`"
        + (f" ({release_date})" if release_date else "")
        + ".\n"
        "- Source: TheYtree (https://www.theytree.com)\n"
        f"- DOI: https://zenodo.org/records/{doi.rsplit('.', 1)[-1]} ({doi})\n"
        "- License: CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)\n"
        "- Changes: converted to native Yleaf tree.json and per-build 7-column SNP\n"
        "  tables (hg19, hg38, t2t/CP086569.2) plus ancient transition-filtered tables,\n"
        "  filtering paragroup '*' entries and bad-region markers.\n"
    ).encode("utf-8")

    tree_payload: dict[str, bytes] = {
        "NOTICE-TheYtree.md": notice,
        "tree.json": (output_dir / "tree.json").read_bytes(),
        "audit.json": (output_dir / "audit.json").read_bytes(),
    }
    positions_payload: dict[str, bytes] = {
        "NOTICE-TheYtree.md": notice,
    }
    for build in BUILDS:
        for suffix in ("", "_ancient"):
            rel = f"positions/{build}{suffix}.txt"
            positions_payload[rel] = (output_dir / rel).read_bytes()

    tree_archive = output_dir / f"theytree-tree-{version}.tar.gz"
    pos_archive = output_dir / f"theytree-positions-{version}.tar.gz"
    tree_sha, tree_size, tree_listing = _write_deterministic_tar_gz(
        tree_archive, tree_payload
    )
    pos_sha, pos_size, pos_listing = _write_deterministic_tar_gz(
        pos_archive, positions_payload
    )

    (output_dir / "NOTICE-TheYtree.md").write_bytes(notice)
    (output_dir / "SHA256SUMS").write_text(
        f"{pos_sha}  {pos_archive.name}\n{tree_sha}  {tree_archive.name}\n",
        encoding="utf-8",
        newline="\n",
    )
    notice_line = (
        f"TheYtree (https://www.theytree.com), {version}, DOI {doi}, CC BY 4.0."
    )
    release_base = (
        f"https://github.com/WGSExtract/wgsextract-cli/releases/download/{tag}"
    )
    entry = {
        "name": "TheYtree",
        "version": version,
        "date": release_date,
        "license": "CC-BY-4.0",
        "source": f"https://zenodo.org/records/{doi.rsplit('.', 1)[-1]}",
        "doi": doi,
        "terms": f"TheYtree {version} ({doi}) is licensed under CC BY 4.0.",
        "builds": list(BUILDS),
        "data": "modules",
        "tree": "tree.json",
        "positions": "positions/{build}.txt",
        "positions_ancient": "positions/{build}_ancient.txt",
        "qc": "none",
        "modules": {
            "tree": {
                "folder": "theytree-tree",
                "license": "CC-BY-4.0",
                "source": f"TheYtree {version} ({doi})",
                "notice": notice_line,
                "url": f"{release_base}/{tree_archive.name}",
                "sha256": tree_sha,
                "size": tree_size,
                "files": tree_listing,
            },
            "positions": {
                "folder": "theytree-positions",
                "license": "CC-BY-4.0",
                "source": f"TheYtree {version} ({doi})",
                "notice": notice_line,
                "url": f"{release_base}/{pos_archive.name}",
                "sha256": pos_sha,
                "size": pos_size,
                "files": pos_listing,
            },
        },
    }
    (output_dir / "trees_entry.json").write_text(
        json.dumps(entry, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return entry


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="kind", required=True)

    y_cmd = sub.add_parser(
        "y", help="Convert a TheYtree Y-DNA snapshot for native Yleaf."
    )
    y_cmd.add_argument(
        "--snapshot",
        type=Path,
        help="Combined JSON/gz or folder with nodes.* + mutations.*",
    )
    y_cmd.add_argument(
        "--nodes", type=Path, help="Y-DNA nodes file (JSON, JSONL, TSV, or .gz)"
    )
    y_cmd.add_argument(
        "--mutations", type=Path, help="Y-DNA mutations file (JSON, JSONL, TSV, or .gz)"
    )
    y_cmd.add_argument("--output", type=Path, required=True, help="Output directory")
    y_cmd.add_argument(
        "--exclude-mf", action="store_true", help="Exclude MagicCube (MF*) clades"
    )
    y_cmd.add_argument(
        "--prune-archaic",
        action="store_true",
        help="Prune Denisovans/Neanderthal outgroups",
    )
    y_cmd.add_argument(
        "--drop-orphans",
        action="store_true",
        help="Drop orphan nodes whose parent is missing from the tree table",
    )
    y_cmd.add_argument(
        "--include-under-observation",
        action="store_true",
        help="Include provisional SNPs",
    )
    y_cmd.add_argument(
        "--include-badregion", action="store_true", help="Include badregion=1 SNPs"
    )
    y_cmd.add_argument(
        "--hg19-fasta", type=Path, help="Optional hg19 reference FASTA for allele audit"
    )
    y_cmd.add_argument(
        "--hg38-fasta",
        type=Path,
        help="Optional GRCh38 reference FASTA for allele audit",
    )
    y_cmd.add_argument(
        "--t2t-fasta",
        type=Path,
        help="Optional CHM13v2.0 reference FASTA for allele audit",
    )
    y_cmd.add_argument(
        "--pack-version",
        help="Also write a deterministic theytree-tree-<version>.tar.gz pack and trees_entry.json",
    )
    y_cmd.add_argument(
        "--pack-date",
        default="",
        help="Release date for pack metadata (e.g. 2026-12-01)",
    )
    y_cmd.add_argument(
        "--pack-doi",
        default="10.5281/zenodo.23127326",
        help="Zenodo DOI recorded in NOTICE-TheYtree.md and trees_entry.json",
    )
    y_cmd.add_argument(
        "--pack-tag",
        default=None,
        help="GitHub release tag for pack URLs (defaults to yleaf-theytree-<version>-1)",
    )

    mt_cmd = sub.add_parser(
        "mt", help="Convert a TheYtree mtDNA snapshot for Haplogrep 3."
    )
    mt_cmd.add_argument(
        "--input", type=Path, required=True, help="mtDNA JSON/JSONL snapshot (or .gz)"
    )
    mt_cmd.add_argument("--output", type=Path, required=True, help="Output directory")
    mt_cmd.add_argument("--id", default="theytree-rcrs", help="Haplogrep tree id")
    mt_cmd.add_argument(
        "--version", help="Tree version (defaults to snapshot metadata or 1.0)"
    )
    mt_cmd.add_argument(
        "--name", default="TheYtree MT Tree", help="Human-readable tree name"
    )
    mt_cmd.add_argument(
        "--rcrs-node", help="Haplogroup node representing rCRS (default: H2a2a1)"
    )
    mt_cmd.add_argument(
        "--rcrs-fasta",
        type=Path,
        help="Optional rCRS FASTA to bundle alongside tree.yaml",
    )
    mt_cmd.add_argument(
        "--support-dir",
        type=Path,
        help="Optional folder with rCRS FASTA/GFF/AAC/rules.csv",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.kind == "y":
        nodes, mutations = _load_y_inputs(
            snapshot=args.snapshot, nodes_path=args.nodes, mutations_path=args.mutations
        )
        fastas = {
            b: p
            for b, p in (
                ("hg19", args.hg19_fasta),
                ("hg38", args.hg38_fasta),
                ("t2t", args.t2t_fasta),
            )
            if p is not None
        }
        audit = build_y_tree(
            nodes,
            mutations,
            args.output,
            exclude_mf=args.exclude_mf,
            prune_archaic=args.prune_archaic,
            drop_orphans=args.drop_orphans,
            include_under_observation=args.include_under_observation,
            include_badregion=args.include_badregion,
            fastas=fastas or None,
        )
        if args.pack_version:
            entry = write_y_pack(
                args.output,
                version=args.pack_version,
                release_date=args.pack_date,
                doi=args.pack_doi,
                release_tag=args.pack_tag,
            )
            audit["pack"] = {
                "tree_archive": f"theytree-tree-{args.pack_version}.tar.gz",
                "tree_sha256": entry["modules"]["tree"]["sha256"],
                "tree_size": entry["modules"]["tree"]["size"],
                "positions_archive": f"theytree-positions-{args.pack_version}.tar.gz",
                "positions_sha256": entry["modules"]["positions"]["sha256"],
                "positions_size": entry["modules"]["positions"]["size"],
            }
        print(json.dumps(audit, indent=2))
        return 0

    suffixes = [s.lower() for s in args.input.suffixes]
    fmt = (
        suffixes[-2]
        if len(suffixes) >= 2 and suffixes[-1] == ".gz"
        else (suffixes[-1] if suffixes else "")
    )
    if fmt in {".jsonl", ".ndjson"}:
        payload: Any = _read_records(args.input)
    else:
        with _open_text(args.input) as handle:
            payload = json.load(handle)
    audit = build_mt_tree(
        payload,
        args.output,
        tree_id=args.id,
        version=args.version,
        name=args.name,
        rcrs_node=args.rcrs_node,
        rcrs_fasta=args.rcrs_fasta,
        support_dir=args.support_dir,
    )
    print(json.dumps(audit, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
