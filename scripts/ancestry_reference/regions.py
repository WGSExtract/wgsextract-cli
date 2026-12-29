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

from scripts.ancestry_reference import aadr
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

REGIONS_V2_VERSION = 2
NAME_V2 = f"wgsextract-ancestry-regions-v{REGIONS_V2_VERSION}.npz"
# A region needs at least this many unrelated individuals, so that no published
# frequency rests on a handful of people and no individual genotype is implied.
MIN_PER_REGION = 10

# The v2 view keeps every v1 region, whose frequencies are taken from the
# published v1 file, and adds these. They are built from the AADR Human Origins
# present-day samples the licence register clears (see aadr.py), named by
# (name, gnomAD genetic region, source AADR Group IDs).
#
# None of them reuses a v1 source population. That is deliberate: a mixture fit
# compares the columns against each other, so a new region that duplicated an
# existing one would leave the two to split a sample's share arbitrarily and
# widen both intervals. Finnic (Karelian, Veps), Lebanese and Hmong were left
# out for being near-duplicates of v1's Finnish, Levantine and Southwest
# Chinese highland, and Greek_WGA for being whole-genome-amplified material of
# a population already represented.
#
# For the same reason as ADMIXED above, a region must stand for one ancestry,
# so historically admixed populations are not sources however well sampled they
# are: Kazakh, Karakalpak, Uzbek and Kyrgyz (Siberian with Iranian), Bashkir,
# the Volga Tatars and Chuvash (European with Siberian), Nogai, and Tajik.
# Held-out genomes from those populations confirmed it, taking almost none of
# the share of a region built from them: the fit describes them as mixtures of
# the others instead, which is what they are. Greek was folded into the Balkan
# region and the Sayan Turkic groups into the South Siberian one after the same
# test showed each pair splitting a sample's share arbitrarily.
#
# A region also has to be identifiable at the ~14.8k sites this file uses, far
# fewer than the base panel's 187k, so every candidate had to earn its place on
# the measurement v1 published: take its own samples' largest share in at least
# half of the leave-one-out trials. That test governs rather than the held-out
# whole-genome one below, which covers only a third of the new regions and at
# two or three genomes each cannot settle whether one of them belongs; the
# leave-one-out has twenty to sixty samples per region and is the measurement
# v1's published 82% comes from. Fourteen candidates failed it and are not
# here. East African Nilotic (Masai) and Tai (Thai, Lao) lost to Horn of
# African and Southern Chinese Tai-Kadai, both being admixed with them;
# Baltic (Lithuanian, Estonian) and Central European (Czech, Hungarian) were
# not separable from v1's Finnish, Eastern European and Western European,
# though real genomes from them did land on the right region when they had
# their own column. A later pilot ruled out the site count as the cause: at
# 410,442 sites, 28 times the number here, both still score exactly 0.00, so
# the columns are collinear with their neighbours rather than short of
# information (docs/ancestry-regions-v3-scope.md). Egyptian,
# Assyrian and Anatolian (Turkish) each sat between Levantine, Iranian and the
# Caucasus and were described as mixtures of them; Scandinavian and Icelandic
# and East Slavic were not separable from v1's British and Irish, Western
# European and Eastern European; Northwest African (Moroccan) and Southeast
# African Bantu-speaking (Malawi) duplicated v1's North African and East and
# Southern African Bantu-speaking closely enough to split the share with them;
# Ossetian lost to North Caucasian; and Gansu and Qinghai (Bonan, Yugur) and
# Burmese are themselves historically admixed, so they lost to the unadmixed
# neighbours they are mixtures of. Their samples are simply unused: v1's
# columns are reused as published and so cannot absorb array samples.
NEW_REGIONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # Africa
    ("Horn of African", "AFR", ("Somali",)),
    # Europe
    ("Balkan and Aegean", "EUR", (
        "Bulgarian", "Serbian_Serb", "Romanian", "Moldavian", "Greek",
    )),
    ("Volga Uralic", "EUR", ("Mordovian", "Udmurt", "Komi_Zyrian")),
    # The Caucasus and the Near East
    ("South Caucasian", "EUR", ("Georgian", "Armenian", "Azeri")),
    ("Northeast Caucasian", "EUR", ("Lak", "Tabasaran", "Ingushian")),
    ("Iranian", "MID", ("Iranian", "Iranian_Non_Zoroastrian")),
    ("Iranian Zoroastrian", "MID", ("Iranian_Zoroastrian",)),
    ("South Arabian", "MID", (
        "Yemeni_Desert", "Yemeni_Desert2-2", "Yemeni_Highlands", "Yemeni_Northwest",
    )),
    # Central and North Asia
    ("Mongolian", "EAS", ("Mongol", "Buryat", "Khamnegan", "Kalmyk")),
    ("South Siberian Turkic", "EAS", (
        "Altaian", "Khakass", "Tubalar", "Tuvinian", "Tofalar",
    )),
    ("Yeniseian (Ket)", "EAS", ("Ket",)),
    ("Samoyedic and Ob-Ugric", "EAS", ("Nganasan", "Selkup", "Khanty")),
    ("Amur Tungusic", "EAS", ("Ulchi", "Nanai", "Nivh")),
    ("Northeast Siberian", "EAS", ("Chukchi", "Eskimo_Naukan", "Yukagir_Tundra")),
    # East and Southeast Asia
    ("Tibetan", "EAS", ("Tibetan",)),
    ("Southern Chinese Tai-Kadai", "EAS", ("Zhuang", "Dong", "Maonan", "Mulam")),
    ("Austroasiatic", "EAS", ("Khmer", "Mon", "Htin_Mal", "Kuy_Suay")),
    ("Tibeto-Burman Southeast Asian", "EAS", ("Akha", "Karen_Sgaw")),
    ("Austronesian (Taiwan and Borneo)", "EAS", ("Ami", "Dusun")),
    ("Micronesian", "OCE", ("Micronesian",)),
    # The Americas
    ("Indigenous Oaxacan", "AMR", ("Mixe", "Mixtec", "Zapotec")),
)  # fmt: skip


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
    frequencies: np.ndarray = (alt + 0.5) / (called + 1.0)
    return frequencies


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


# --- The v2 view ----------------------------------------------------------------


def _v1_columns(
    regions_v1: Path, base: Path
) -> tuple[list[dict[str, Any]], np.ndarray]:
    """The published v1 regions and their quantised frequencies.

    v1's columns are reused exactly as published rather than rebuilt, so that
    the existing regions do not move under current users, and because rebuilding
    them would need the Hail export the v1 file was made from.
    """
    with np.load(regions_v1, allow_pickle=False) as data:
        info = json.loads(str(data["info"]))
        p = data["P"]
    if info["base_sha256"] != _sha256(base):
        raise SystemExit(f"{regions_v1.name} was not built from {base.name}")
    return info["regions"], p


def _check_grouping_v2(available: dict[str, list[str]]) -> None:
    named = [group for _, _, groups in NEW_REGIONS for group in groups]
    if duplicated := [g for g, n in Counter(named).items() if n > 1]:
        raise SystemExit(f"AADR groups in two regions: {sorted(duplicated)}")
    if missing := [g for g in named if g not in available]:
        raise SystemExit(f"no eligible samples for {sorted(missing)}")
    reused = {p for _, _, pops in REGIONS for p in pops} & set(named)
    if reused:
        raise SystemExit(f"new regions reuse v1 source populations: {sorted(reused)}")
    thin = {
        name: total
        for name, _, groups in NEW_REGIONS
        if (total := sum(len(available[g]) for g in groups)) < MIN_PER_REGION
    }
    if thin:
        raise SystemExit(f"regions below {MIN_PER_REGION} individuals: {thin}")


def build_regions_v2(
    base: Path, regions_v1: Path, aadr_dir: Path, sgdp_metadata: Path, out_dir: Path
) -> Path:
    """Write the v2 regions file: v1's regions plus the Human Origins ones.

    The file holds only the sites the base panel and the array panel share, so
    it carries its own row index into the base reference rather than matching it
    row for row as v1 does.
    """
    available, dropped = aadr.eligible(
        aadr_dir / "v66.p1_HO.aadr.PUB.anno", sgdp_metadata
    )
    print(f"eligible AADR groups: {len(available)}")
    for why, n in dropped.most_common():
        print(f"  dropped {n:6d}  {why}")
    _check_grouping_v2(available)

    sites, total_sites = aadr.read_snp(aadr_dir / "v66.p1_HO.aadr.patch.PUB.snp")
    base_rows, array_rows, same = aadr.shared_sites(base, sites)
    print(f"shared sites: {len(base_rows):,} of {len(_base_sites(base)[0]):,}")

    v1_regions, v1_p = _v1_columns(regions_v1, base)
    columns = [
        v1_p[base_rows, j].astype(np.float64) / 65535.0 for j in range(v1_p.shape[1])
    ]
    regions = list(v1_regions)

    order = {
        gid: i
        for i, gid in enumerate(
            aadr.read_ind(aadr_dir / "v66.p1_HO.aadr.patch.PUB.ind")
        )
    }
    geno = aadr_dir / "v66.p1_HO.aadr.patch.PUB.geno"
    for name, region, groups in NEW_REGIONS:
        matched = {g: [gid for gid in available[g] if gid in order] for g in groups}
        picked = [order[gid] for g in groups for gid in matched[g]]
        if len(picked) < MIN_PER_REGION:
            raise SystemExit(
                f"{name}: only {len(picked)} individuals in the genotype file"
            )
        dosage = aadr.read_geno(geno, total_sites, picked, array_rows, same)
        alt, called = allele_counts(dosage, np.arange(len(picked)))
        columns.append(frequency(alt, called))
        regions.append({
            "name": name,
            "region": region,
            "populations": {g: len(matched[g]) for g in groups},
            "source": "aadr-ho-v66.p1",
        })  # fmt: skip
        print(f"  {name:36s} n={len(picked):4d}  {', '.join(groups)}")

    info = {
        "version": REGIONS_V2_VERSION,
        "base_sha256": _sha256(base),
        "base_name": base.name,
        "sites": len(base_rows),
        "base_sites": int(len(_base_sites(base)[0])),
        "training_samples": sum(sum(r["populations"].values()) for r in regions),
        "method": "supervised: each region's alt-allele frequency over its training "
        "samples, (alt + 0.5) / (called + 1). The v1 regions keep their published "
        "frequencies; the rest come from the AADR Human Origins present-day samples "
        "the licence register clears, at the sites the two panels share.",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "rows_encoding": "int32 row indices into the base reference's sites",
        "admixed_not_sources": list(ADMIXED),
        "sources": "docs/ancestry-regions-sources.md",
        "regions": regions,
    }  # fmt: skip
    out = out_dir / NAME_V2
    np.savez_compressed(
        out,
        P=_quantise(np.stack(columns, axis=1)),
        rows=base_rows.astype(np.int32),
        info=np.array(json.dumps(info)),
    )
    print(json.dumps({k: v for k, v in info.items() if k != "regions"}, indent=1))
    print(f"{len(regions)} regions ({len(v1_regions)} from v1, {len(NEW_REGIONS)} new)")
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


# --- Validating the v2 view -----------------------------------------------------

_V2: np.ndarray | None = None
_BOOTSTRAP = 0


def _init_v2(full: np.ndarray, bootstrap: int) -> None:
    global _V2, _BOOTSTRAP
    _V2, _BOOTSTRAP = full, bootstrap


def _fit_v2(
    args: tuple[int, np.ndarray | None, np.ndarray],
) -> tuple[np.ndarray, float]:
    """``dosage`` against the v2 regions, with region ``j``'s frequencies
    replaced by ``column`` so that the sample is left out of its own region.
    Returns the proportions and the width of region ``j``'s 95% interval."""
    import sys

    sys.path.insert(0, str(HERE.parents[1] / "src"))
    from wgsextract_cli.core import ancestry

    j, column, dosage = args
    assert _V2 is not None
    p = _V2
    if column is not None:
        p = p.copy()
        p[:, j] = column
    have = dosage >= 0
    fit = ancestry.project(
        p[have], ancestry.hard_call_likelihoods(dosage[have]), bootstrap=_BOOTSTRAP
    )
    width = float(fit.upper[j] - fit.lower[j]) if _BOOTSTRAP else 0.0
    return fit.proportions, width


def validate_regions_v2(
    regions_v2: Path,
    base: Path,
    aadr_dir: Path,
    sgdp_metadata: Path,
    threads: int,
    bootstrap: int = 0,
) -> dict[str, Any]:
    """Leave-one-out over the new regions' own samples.

    Held-out whole genomes cover the v1 regions, but most new regions have no
    population outside the array panel to hold out, so each of their samples is
    fitted against a panel whose own region excludes it. That is the same
    measurement v1 published, so the two are comparable.
    """
    with np.load(regions_v2, allow_pickle=False) as data:
        info = json.loads(str(data["info"]))
        if info.get("base_sha256") != _sha256(base):
            raise SystemExit(f"{regions_v2.name} was not built from {base.name}")
        full = data["P"].astype(np.float64) / 65535.0
        rows = data["rows"]
    names = [r["name"] for r in info["regions"]]
    continent = np.array([r["region"] for r in info["regions"]])

    available, _ = aadr.eligible(aadr_dir / "v66.p1_HO.aadr.PUB.anno", sgdp_metadata)
    sites, total_sites = aadr.read_snp(aadr_dir / "v66.p1_HO.aadr.patch.PUB.snp")
    base_rows, array_rows, same = aadr.shared_sites(base, sites)
    if not np.array_equal(base_rows.astype(np.int32), rows):
        raise SystemExit(f"{regions_v2.name} was built from different shared sites")
    order = {
        gid: i
        for i, gid in enumerate(
            aadr.read_ind(aadr_dir / "v66.p1_HO.aadr.patch.PUB.ind")
        )
    }
    geno = aadr_dir / "v66.p1_HO.aadr.patch.PUB.geno"

    rng = np.random.default_rng(SEED)
    jobs: list[tuple[str, tuple[int, np.ndarray | None, np.ndarray]]] = []
    for name, _, groups in NEW_REGIONS:
        j = names.index(name)
        picked_ids = [gid for g in groups for gid in available[g] if gid in order]
        dosage = aadr.read_geno(
            geno, total_sites, [order[gid] for gid in picked_ids], array_rows, same
        )
        alt, called = allele_counts(dosage, np.arange(len(picked_ids)))
        held = rng.choice(
            len(picked_ids),
            min(len(picked_ids), VALIDATE_PER_POPULATION * len(groups)),
            replace=False,
        )
        for i in held:
            g = dosage[i]
            column = frequency(alt - np.where(g > 0, g, 0), called - 2 * (g >= 0))
            jobs.append((name, (j, column, g.astype(np.int64))))
        print(f"  {name:36s} {len(held):4d} of {len(picked_ids)} left out in turn")

    with ProcessPoolExecutor(
        threads, initializer=_init_v2, initargs=(full, bootstrap)
    ) as pool:
        fits = list(pool.map(_fit_v2, [job for _, job in jobs], chunksize=2))

    per_region: dict[str, list[tuple[bool, float, float, bool]]] = defaultdict(list)
    for (name, _), (q, width) in zip(jobs, fits, strict=True):
        j = names.index(name)
        own = continent == continent[j]
        per_region[name].append(
            (int(np.argmax(q)) == j, float(q[j]), width, float(q[own].sum()) >= 0.5)
        )

    report = {
        name: {
            "n": len(v),
            "own_region_largest": round(float(np.mean([a for a, _, _, _ in v])), 3),
            "own_region_share": round(float(np.mean([b for _, b, _, _ in v])), 3),
            "own_region_ci_width": round(float(np.mean([c for _, _, c, _ in v])), 4),
            "own_continent_majority": round(float(np.mean([d for *_, d in v])), 3),
        }
        for name, v in per_region.items()
    }
    flat = [x for v in per_region.values() for x in v]
    summary = {
        "sites": int(full.shape[0]),
        "regions": len(names),
        "new_regions": len(NEW_REGIONS),
        "fits": len(flat),
        "own_region_largest": round(float(np.mean([a for a, _, _, _ in flat])), 3),
        "own_region_share": round(float(np.mean([b for _, b, _, _ in flat])), 3),
        "own_region_ci_width": round(float(np.mean([c for _, _, c, _ in flat])), 4),
        "own_continent_majority": round(float(np.mean([d for *_, d in flat])), 3),
    }
    out = regions_v2.parent / "regions-v2-validation.json"
    out.write_text(
        json.dumps({"summary": summary, "regions": report}, indent=1), encoding="utf-8"
    )
    width = max(len(k) for k in report)
    for name, entry in report.items():
        print(
            f"{name:<{width}}  n={entry['n']:<4} largest {entry['own_region_largest']:.2f}  "
            f"own {entry['own_region_share']:.2f}  continent "
            f"{entry['own_continent_majority']:.2f}  CI {entry['own_region_ci_width']:.3f}"
        )
    print(f"summary: {summary}")
    print(f"{out}")
    return summary
