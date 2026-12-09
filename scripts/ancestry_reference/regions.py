"""The `regions` and `validate-regions` steps of build.py: the regional view of
`ancestry admixture`.

K=7 and K=12 are unsupervised: ADAMIXTURE learns components, which are named
afterwards. The regional view is supervised: each region is a named group of
reference populations, and its allele frequencies are those of its training
samples. A sample is then fitted as a mixture of the regions with the same
projection as K=7 and K=12 (src/wgsextract_cli/core/ancestry.py).

Admixed populations (the 1000 Genomes African Caribbean, African American and
Latin American samples, and HGDP's Colombians, Hazara and Uygur) are not
sources: a region must stand for one ancestry, and admixed samples are
described as mixtures of the others. They are still in the validation.

The output, ``wgsextract-ancestry-regions-hgdp1kg-v1.npz``, holds only the
regional frequencies, row for row aligned with the base reference's sites,
and the base reference's SHA-256: the base file (and the polygenic scores
pinned to it) stays as it is.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from scripts.ancestry_reference.build import (
    HERE,
    SEED,
    _sha256,
    read_bed,
    read_metadata,
)

REGIONS_VERSION = 1
# (name, gnomAD genetic region, source populations), in display order.
# Region names say where the reference samples come from, not an ethnicity.
REGIONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("Senegambian", "AFR", ("GWD", "Mandenka")),
    ("Sierra Leonean", "AFR", ("MSL",)),
    ("Nigerian", "AFR", ("YRI", "Yoruba", "ESN")),
    ("East and Southern African Bantu-speaking", "AFR", ("LWK", "BantuKenya", "BantuSouthAfrica")),
    ("Central African rainforest forager", "AFR", ("BiakaPygmy", "MbutiPygmy")),
    ("Southern African Khoe-San", "AFR", ("San",)),
    ("North African", "MID", ("Mozabite",)),
    ("Levantine", "MID", ("Druze", "Palestinian")),
    ("Arabian (Bedouin)", "MID", ("Bedouin",)),
    ("British and Irish", "EUR", ("GBR", "Orcadian")),
    ("Western European", "EUR", ("CEU", "French")),
    ("Finnish", "EUR", ("FIN",)),
    ("Eastern European", "EUR", ("Russian",)),
    ("Iberian", "EUR", ("IBS",)),
    ("Basque", "EUR", ("Basque",)),
    ("Italian", "EUR", ("TSI", "Tuscan", "Italian")),
    ("Sardinian", "EUR", ("Sardinian",)),
    ("North Caucasian", "EUR", ("Adygei",)),
    ("Gujarati", "CSA", ("GIH",)),
    ("South Indian", "CSA", ("ITU", "STU")),
    ("Bengali", "CSA", ("BEB",)),
    ("Punjabi and Sindhi", "CSA", ("PJL", "Sindhi")),
    ("Pashtun and Burusho", "CSA", ("Pathan", "Burusho")),
    ("Kalash", "CSA", ("Kalash",)),
    ("Baloch and Brahui", "CSA", ("Balochi", "Brahui", "Makrani")),
    ("Japanese", "EAS", ("JPT", "Japanese")),
    ("Northern Han Chinese", "EAS", ("CHB", "Han")),
    ("Southern Han Chinese", "EAS", ("CHS", "She")),
    ("Vietnamese and Cambodian", "EAS", ("KHV", "Cambodian")),
    ("Dai", "EAS", ("CDX", "Dai")),
    ("Southwest Chinese highland", "EAS", ("Yi", "Naxi", "Lahu", "Miao", "Tujia")),
    ("Mongolic and Tungusic", "EAS", ("Mongola", "Daur", "Hezhen", "Oroqen", "Xibo", "Tu")),
    ("Siberian (Yakut)", "EAS", ("Yakut",)),
    ("Indigenous North and Central American", "AMR", ("Pima", "Maya")),
    ("Indigenous Amazonian", "AMR", ("Karitiana", "Surui")),
    ("Papuan", "OCE", ("Papuan",)),
    ("Melanesian (Bougainville)", "OCE", ("Melanesian",)),
)  # fmt: skip
ADMIXED = ("ACB", "ASW", "CLM", "Colombian", "MXL", "PEL", "PUR", "Hazara", "Uygur")
NAME = f"wgsextract-ancestry-regions-hgdp1kg-v{REGIONS_VERSION}.npz"
# Leave-one-out validation fits at most this many samples per population.
VALIDATE_PER_POPULATION = 12


def _check_grouping(populations: set[str]) -> None:
    named = [p for _, _, pops in REGIONS for p in pops]
    duplicated = [p for p, n in Counter(named).items() if n > 1]
    if duplicated:
        raise SystemExit(f"populations in two regions: {duplicated}")
    unplaced = populations - set(named) - set(ADMIXED)
    missing = set(named) - populations
    if unplaced or missing:
        raise SystemExit(
            f"unplaced populations {sorted(unplaced)}; no samples for {sorted(missing)}"
        )


def allele_counts(
    genotypes: np.ndarray, rows: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Alt-allele and called-allele counts per site over the samples ``rows``."""
    g = genotypes[rows]
    alt = np.where(g > 0, g, 0).sum(axis=0, dtype=np.int64)
    called = 2 * (g >= 0).sum(axis=0, dtype=np.int64)
    return alt, called


def frequency(alt: np.ndarray, called: np.ndarray) -> np.ndarray:
    """Alt-allele frequency with half a pseudo-allele each way, so that an
    allele absent from a small region isn't impossible there."""
    return (alt + 0.5) / (called + 1.0)


def _quantise(p: np.ndarray) -> np.ndarray:
    rounded: np.ndarray = np.round(np.clip(p, 0, 1) * 65535)
    return rounded.astype(np.uint16)


def _base_sites(base: Path) -> tuple[np.ndarray, np.ndarray]:
    with np.load(base, allow_pickle=False) as data:
        return data["chrom_GRCh38"], data["pos_GRCh38"]


def build_regions(work: Path, base: Path) -> Path:
    meta = read_metadata(work)
    genotypes, samples, bim = read_bed(work / "sets" / "train")
    chrom, pos = _base_sites(base)
    if len(bim) != len(pos) or any(
        int(b[0].removeprefix("chr")) != c or int(b[3]) != p
        for b, c, p in zip(bim, chrom, pos, strict=True)
    ):
        raise SystemExit(f"{work}/sets/train.bim doesn't hold {base.name}'s sites")
    population = [meta[s]["hgdp_tgp_meta.Population"] for s in samples]
    _check_grouping(set(population))
    by_population: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(population):
        by_population[p].append(i)
    columns = []
    regions: list[dict[str, Any]] = []
    for name, region, pops in REGIONS:
        rows = np.array([i for p in pops for i in by_population[p]])
        alt, called = allele_counts(genotypes, rows)
        columns.append(frequency(alt, called))
        regions.append({
            "name": name,
            "region": region,
            "populations": {p: len(by_population[p]) for p in pops},
        })  # fmt: skip
    info = {
        "version": REGIONS_VERSION,
        "base_sha256": _sha256(base),
        "base_name": base.name,
        "sites": len(pos),
        "training_samples": sum(sum(r["populations"].values()) for r in regions),
        "method": "supervised: each region's alt-allele frequency over its training "
        "samples, (alt + 0.5) / (called + 1)",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "admixed_not_sources": list(ADMIXED),
        "regions": regions,
    }  # fmt: skip
    out = work / NAME
    np.savez_compressed(
        out, P=_quantise(np.stack(columns, axis=1)), info=np.array(json.dumps(info))
    )
    print(json.dumps({k: v for k, v in info.items() if k != "regions"}, indent=1))
    print(f"{len(regions)} regions")
    print(f"{out}: {out.stat().st_size:,} bytes, sha256 {_sha256(out)}")
    return out


# --- Validation ----------------------------------------------------------------


_FULL: np.ndarray | None = None


def _init_worker(full: np.ndarray) -> None:
    global _FULL
    _FULL = full


def _fit(args: tuple[int, np.ndarray | None, np.ndarray]) -> np.ndarray:
    """Proportions of ``dosage`` against the regions, with region ``j``'s
    frequencies replaced by ``column`` if one is given."""
    import sys

    sys.path.insert(0, str(HERE.parents[1] / "src"))
    from wgsextract_cli.core import ancestry

    j, column, dosage = args
    assert _FULL is not None
    p = _FULL
    if column is not None:
        p = p.copy()
        p[:, j] = column
    have = dosage >= 0
    projection = ancestry.project(
        p[have], ancestry.hard_call_likelihoods(dosage[have]), bootstrap=0
    )
    proportions: np.ndarray = projection.proportions
    return proportions


def validate_regions(work: Path, threads: int) -> dict[str, Any]:
    """Each training sample (at most VALIDATE_PER_POPULATION a population)
    fitted against regions whose frequencies leave it out, and every held-out
    sample against the full regions. Reports, per population, the mean share
    of the sample's own region and of its own gnomAD genetic region, and how
    often its own region is the largest."""
    meta = read_metadata(work)
    genotypes, samples, _ = read_bed(work / "sets" / "train")
    held, held_samples, _ = read_bed(work / "sets" / "holdout")
    population = [meta[s]["hgdp_tgp_meta.Population"] for s in samples]
    region_of = {p: j for j, (_, _, pops) in enumerate(REGIONS) for p in pops}
    continent = np.array([r for _, r, _ in REGIONS])
    counts = []
    for _, _, pops in REGIONS:
        rows = np.array([i for i, p in enumerate(population) if p in pops])
        counts.append(allele_counts(genotypes, rows))
    full = np.stack([frequency(a, c) for a, c in counts], axis=1)
    rng = np.random.default_rng(SEED)
    jobs: list[tuple[str, str, tuple[int, np.ndarray | None, np.ndarray]]] = []
    by_population: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(population):
        if p in region_of:
            by_population[p].append(i)
    for p, members in sorted(by_population.items()):
        picked = rng.choice(
            members, min(len(members), VALIDATE_PER_POPULATION), replace=False
        )
        j = region_of[p]
        alt, called = counts[j]
        for i in picked:
            g = genotypes[i]
            column = frequency(alt - np.where(g > 0, g, 0), called - 2 * (g >= 0))
            jobs.append(("leave-one-out", p, (j, column, g.astype(np.int64))))
    for i, s in enumerate(held_samples):
        p = meta[s]["hgdp_tgp_meta.Population"]
        jobs.append(("held-out", p, (0, None, held[i].astype(np.int64))))
    with ProcessPoolExecutor(
        threads, initializer=_init_worker, initargs=(full,)
    ) as pool:
        fits = list(pool.map(_fit, [job for _, _, job in jobs], chunksize=2))
    results: dict[tuple[str, str], list[np.ndarray]] = defaultdict(list)
    for (kind, p, _), q in zip(jobs, fits, strict=True):
        results[(kind, p)].append(q)
    region_names = [name for name, _, _ in REGIONS]
    report: dict[str, Any] = {}
    for (kind, p), qs in sorted(results.items()):
        q = np.array(qs)
        mean = q.mean(axis=0)
        top = [region_names[j] for j in np.argsort(-mean)[:3]]
        entry: dict[str, Any] = {
            "n": len(qs),
            "top_regions": {name: round(float(mean[region_names.index(name)]), 3) for name in top},
        }  # fmt: skip
        if p in region_of:
            j = region_of[p]
            entry["own_region_share"] = round(float(q[:, j].mean()), 3)
            entry["own_region_largest"] = round(
                float((q.argmax(axis=1) == j).mean()), 3
            )
            entry["own_continent_share"] = round(
                float(q[:, continent == continent[j]].sum(axis=1).mean()), 3
            )
        report[f"{kind} {p}"] = entry
    sourced = [v for k, v in report.items() if "own_region_share" in v]
    weights = np.array([v["n"] for v in sourced])
    summary = {
        key: round(float(np.average([v[key] for v in sourced], weights=weights)), 3)
        for key in ("own_region_share", "own_region_largest", "own_continent_share")
    }
    out = work / "regions-validation.json"
    out.write_text(
        json.dumps({"summary": summary, "populations": report}, indent=1),
        encoding="utf-8",
    )
    width = max(len(k) for k in report)
    for key, entry in report.items():
        own = (
            f"own {entry['own_region_share']:.2f}  largest {entry['own_region_largest']:.2f}  "
            f"continent {entry['own_continent_share']:.2f}"
            if "own_region_share" in entry
            else " " * 48
        )
        print(f"{key:<{width}}  n={entry['n']:<3} {own}  {entry['top_regions']}")
    print(f"summary (sample-weighted over source populations): {summary}")
    print(f"{out}")
    return summary
