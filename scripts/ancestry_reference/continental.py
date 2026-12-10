"""The `painting-continental` step of build.py: chromosome painting's one file.

Painting shows the seven gnomAD continental groups, not regions: on real
held-out haplotype mosaics, region-level painting is right on 9-56% of the
genome and almost never confident, at any site set
(docs/ancestry-painting-v2-options.md). Each group's frequency is the
sample-weighted mean of its v1 regions', as painting computed it at run time
before this file existed, so painting's results don't change.

The file is derived from two published files, with no new extraction:

- ``P_base``: the groups at the base reference's 187,417 sites, row for row
  with it (from ``wgsextract-ancestry-regions-hgdp1kg-v1.npz``, which matches
  the base row for row). Whole genomes paint here, untempered.
- ``P`` with its own sites: the groups at the chip reference's 1.48M sites
  (from ``wgsextract-ancestry-painting-hgdp1kg-v1.npz``), with the same
  coordinates and alleles. Chip-density inputs paint here, tempered by
  ``info.temper``.

    pixi run -e dev -x python -m scripts.ancestry_reference.build \\
        painting-continental --work DIR --base wgsextract-ancestry-hgdp1kg-v1.npz \\
        --regions-file wgsextract-ancestry-regions-hgdp1kg-v1.npz \\
        --painting-v1 wgsextract-ancestry-painting-hgdp1kg-v1.npz

Prints the file's SHA-256 for src/wgsextract_cli/core/ancestry_reference.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from scripts.ancestry_reference.build import _sha256

VERSION = 2
NAME = f"wgsextract-ancestry-painting-hgdp1kg-v{VERSION}.npz"
# The gnomAD genetic regions, as painting names them.
GROUP_NAMES = {
    "AFR": "Sub-Saharan African",
    "MID": "Middle Eastern and North African",
    "EUR": "European",
    "CSA": "Central and South Asian",
    "EAS": "East Asian",
    "AMR": "Indigenous American",
    "OCE": "Oceanian",
}
_SITE_ARRAYS = (
    "chrom_GRCh38", "pos_GRCh38", "chrom_GRCh37", "pos_GRCh37",
    "chrom_CHM13", "pos_CHM13", "ref", "alt",
)  # fmt: skip


def groups(regions: list[dict[str, Any]]) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """(regions, groups) weights, each column summing to 1, and each group's
    record: its name, gnomAD code and member regions with their training
    sample counts. Groups follow the regions' order of first appearance."""
    codes = list(dict.fromkeys(r["region"] for r in regions))
    weights = np.zeros((len(regions), len(codes)))
    records = []
    for g, code in enumerate(codes):
        members = {
            r["name"]: int(sum(r["populations"].values()))
            for r in regions
            if r["region"] == code
        }
        total = sum(members.values())
        for j, r in enumerate(regions):
            if r["region"] == code:
                weights[j, g] = members[r["name"]] / total
        records.append(
            {"name": GROUP_NAMES.get(code, code), "region": code, "regions": members}
        )
    return weights, records


def _quantise(p: np.ndarray) -> np.ndarray:
    quantised: np.ndarray = np.round(np.clip(p, 0, 1) * 65535).astype(np.uint16)
    return quantised


def build_continental(
    work: Path, base: Path, regions_file: Path, painting_v1: Path
) -> Path:
    with np.load(regions_file, allow_pickle=False) as data:
        regions_info = json.loads(str(data["info"]))
        regions_p = data["P"].astype(np.float64) / 65535.0
        has_rows = "rows" in data.files
    with np.load(painting_v1, allow_pickle=False) as data:
        dense_info = json.loads(str(data["info"]))
        dense = {name: data[name] for name in data.files if name != "info"}
    base_sha256 = _sha256(base)
    if regions_info["base_sha256"] != base_sha256:
        raise SystemExit(f"{regions_file.name} wasn't built for {base.name}")
    if dense_info["regions_sha256"] != _sha256(regions_file):
        raise SystemExit(f"{painting_v1.name} wasn't built for {regions_file.name}")
    if has_rows:
        raise SystemExit(f"{regions_file.name} must match the base row for row (v1)")
    weights, records = groups(regions_info["regions"])
    arrays: dict[str, Any] = {name: dense[name] for name in _SITE_ARRAYS}
    arrays["P"] = _quantise(dense["P"].astype(np.float64) / 65535.0 @ weights)
    arrays["P_base"] = _quantise(regions_p @ weights)
    info = {
        "version": VERSION,
        "purpose": "chromosome painting by continental group (#2353): whole "
        "genomes at the base sites (P_base), chip-density inputs at the chip "
        "sites (P)",
        "source": dense_info["source"],
        "sites_from": dense_info["sites_from"],
        "base_name": base.name,
        "base_sha256": base_sha256,
        "derived_from": {
            regions_file.name: _sha256(regions_file),
            painting_v1.name: _sha256(painting_v1),
        },
        "training_samples": dense_info["training_samples"],
        "base_training_samples": regions_info["training_samples"],
        "groups": records,
        "admixed_not_sources": regions_info["admixed_not_sources"],
        "sites": int(len(arrays["P"])),
        "base_sites": int(len(arrays["P_base"])),
        "lifted": dense_info["lifted"],
        "method": "each group's frequency is the training-sample-weighted mean "
        "of its regions' (alt + 0.5) / (called + 1)",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "temper": dense_info["temper"],
    }
    arrays["info"] = np.array(json.dumps(info))
    out = work / NAME
    np.savez_compressed(out, **arrays)
    print(json.dumps({k: v for k, v in info.items() if k != "groups"}, indent=1))
    print(f"{out}: {out.stat().st_size:,} bytes, sha256 {_sha256(out)}")
    return out
