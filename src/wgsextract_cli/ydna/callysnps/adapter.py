# SPDX-License-Identifier: GPL-3.0-or-later
"""Adapt WGS Extract Y-DNA tree/marker evidence to the native callYsnps scorer."""

from __future__ import annotations

import gzip
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from wgsextract_cli.ydna.yleaf_native.markers import Call, Marker
from wgsextract_cli.ydna.yleaf_native.tree import Node, Tree

from .scorer import (
    HaplogroupScore,
    ScoringConfig,
    SnpCall,
    score_haplogroups,
    top_scoring_haplogroups,
)

CREDIT = (
    "callYsnps (Ted Kandell, Open Genomes Foundation; native Python port of "
    "tedkandell/callYsnps, GPL-3.0)"
)

_BUNDLED_YFULL_TMRCA = Path(__file__).resolve().parent / "yfull_tmrca.tsv.gz"


def load_tmrca_table(
    *,
    tree_id: str,
    tree_dir: Path | None = None,
    tmrca_file: Path | None = None,
) -> tuple[dict[str, int], str | None]:
    """Load a haplogroup -> TMRCA (years BP) map if available for ``tree_id``.

    Search order:
    1. Explicit ``tmrca_file`` (two-column TSV: haplogroup, tmrca_years).
    2. ``tmrca.tsv`` or ``haplogroupTMRCAtable.tsv`` inside ``tree_dir``.
    3. Bundled CC-BY-4.0 YFull TMRCA table when ``tree_id == "yfull"``.
    """
    candidates: list[tuple[Path, str]] = []
    if tmrca_file is not None:
        candidates.append((tmrca_file, str(tmrca_file)))
    if tree_dir is not None:
        for name in ("tmrca.tsv", "tmrca.tsv.gz", "haplogroupTMRCAtable.tsv"):
            path = tree_dir / name
            if path.is_file():
                candidates.append((path, f"tree:{name}"))
                break
    if tree_id == "yfull" and _BUNDLED_YFULL_TMRCA.is_file():
        candidates.append((_BUNDLED_YFULL_TMRCA, "bundled:yfull_tmrca.tsv.gz"))

    for path, source in candidates:
        table: dict[str, int] = {}
        opener = gzip.open if path.suffix == ".gz" else Path.open
        with opener(path, "rt", encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                try:
                    table[parts[0]] = int(float(parts[1]))
                except ValueError:
                    continue
        if table:
            return table, source
    return {}, None


def _tree_paths(tree: Tree) -> dict[str, str]:
    """Build canonical single-parent ``A>B>C`` paths for every node in ``tree``."""
    paths: dict[str, str] = {}
    for name, node in tree.node_mapping.items():
        if name == Tree.ROOT_KEY:
            continue
        chain: list[str] = []
        cur: Node | None = node
        while cur is not None and cur.name != Tree.ROOT_KEY:
            chain.append(cur.name)
            cur = cur.parent
        if chain:
            chain.reverse()
            paths[name] = ">".join(chain)
    return paths


def calls_to_snp_calls(
    tree: Tree,
    markers: Iterable[Marker],
    calls: Mapping[int, Call],
    *,
    min_reads: int = 1,
) -> list[SnpCall]:
    """Convert native Yleaf marker calls into ``SnpCall`` rows for callYsnps."""
    paths = _tree_paths(tree)
    snp_calls: list[SnpCall] = []
    for marker in markers:
        if marker.haplogroup.endswith("~"):
            continue
        path = paths.get(marker.haplogroup)
        if not path:
            continue
        call = calls.get(marker.pos)
        if call is None or call.assumed_reference or call.description:
            continue

        anc = marker.ancestral.upper()
        der = marker.derived.upper()
        observed = call.base.upper()
        if observed not in (anc, der):
            continue

        if call.allele_depths is not None:
            derived_reads = call.allele_depths.get(der, 0)
            ancestral_reads = call.allele_depths.get(anc, 0)
            total_reads = derived_reads + ancestral_reads
            effective_depth = (
                min(total_reads, call.dp_cap)
                if call.dp_cap is not None
                else total_reads
            )
            if effective_depth < min_reads:
                continue
            geno = der if derived_reads >= ancestral_reads else anc
        else:
            if call.reads < min_reads:
                continue
            geno = observed
            total_reads = call.reads
            primary_reads = int(round(total_reads * (call.percentage / 100.0)))
            other_reads = max(0, total_reads - primary_reads)
            if geno == der:
                derived_reads = primary_reads
                ancestral_reads = other_reads
            else:
                ancestral_reads = primary_reads
                derived_reads = other_reads

        if total_reads <= 0:
            continue
        percent_derived = derived_reads / total_reads
        if percent_derived >= 0.5 and (total_reads > 2 or percent_derived == 1.0):
            state = "+"
        elif (percent_derived == 0.5 and total_reads == 2) or (
            0.0 < percent_derived < 0.5
        ):
            state = "?"
        else:
            state = "-"

        snp_calls.append(
            SnpCall(
                haplogroup=marker.haplogroup,
                path=path,
                state=state,
                genotype=geno,
                ancestral_allele=anc,
                derived_allele=der,
                ancestral_reads=ancestral_reads,
                derived_reads=derived_reads,
            )
        )
    return snp_calls


def _candidate_dict(row: HaplogroupScore) -> dict[str, Any]:
    return {
        "haplogroup": row.haplogroup,
        "score": row.score,
        "derived_snps": row.derived_snps,
        "total_snps": row.total_snps,
        "potential_adna_damage": row.potential_adna_damage,
        "short_path": row.short_path,
        "path": row.full_path,
    }


def prediction(
    tree: Tree,
    markers: Iterable[Marker],
    calls: Mapping[int, Call],
    *,
    tmrca: Mapping[str, int] | None = None,
    tmrca_source: str | None = None,
    config: ScoringConfig | None = None,
    min_reads: int = 1,
    top: int = 5,
) -> dict[str, Any]:
    """Run the native callYsnps scorer and return a JSON-serializable summary."""
    cfg = config or ScoringConfig()
    snp_calls = calls_to_snp_calls(tree, markers, calls, min_reads=min_reads)
    scored = score_haplogroups(snp_calls, tmrca=tmrca, config=cfg)
    ranked = top_scoring_haplogroups(scored, top=top)
    if not ranked:
        return {
            "haplogroup": "NA",
            "status": "no_positive_evidence",
            "score": None,
            "potential_adna_damage": None,
            "derived_snps": 0,
            "total_snps": 0,
            "path": "",
            "sample_age": cfg.sample_age or None,
            "tmrca_available": bool(tmrca),
            "tmrca_source": tmrca_source,
            "scored_snp_count": len(snp_calls),
            "candidates": [],
            "top_candidates": [],
        }

    top_score = ranked[0].score
    tied = [row for row in ranked if row.score == top_score]
    primary = tied[0]
    return {
        "haplogroup": primary.haplogroup if len(tied) == 1 else "NA",
        "status": "called" if len(tied) == 1 else "tie",
        "score": primary.score,
        "potential_adna_damage": primary.potential_adna_damage,
        "derived_snps": primary.derived_snps,
        "total_snps": primary.total_snps,
        "path": primary.full_path,
        "sample_age": cfg.sample_age or None,
        "tmrca_available": bool(tmrca),
        "tmrca_source": tmrca_source,
        "scored_snp_count": len(snp_calls),
        "candidates": [_candidate_dict(row) for row in tied],
        "top_candidates": [_candidate_dict(row) for row in ranked],
    }
