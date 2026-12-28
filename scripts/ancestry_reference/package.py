"""The `package` step of build.py: one .npz file with everything `ancestry admixture`
(and later polygenic scores, #617) needs. Loaded with allow_pickle=False."""

from __future__ import annotations

import gzip
import json
import subprocess
import tempfile
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from scripts.ancestry_reference.build import (
    CHAINS,
    REFERENCE_VERSION,
    _sha256,
    read_bed,
    read_metadata,
)

# Component names (ADMIXTURE components are unordered, so they are
# recognised by the reference population with the highest mean share). Named
# after the reference groups where they are most common, not an ethnicity.
# K=7: by that population's gnomAD genetic region.
REGION_NAMES = {
    "AFR": "Sub-Saharan African",
    "AMR": "Indigenous American",
    "CSA": "Central and South Asian",
    "EAS": "East Asian",
    "EUR": "European",
    "MID": "Middle Eastern",
    "OCE": "Oceanian",
}
# K=12 splits regions; its components are recognised by the populations that
# carry them most.
NAMES_12 = {
    ("Dai", "CDX", "KHV", "Cambodian", "Lahu"): "Southeast Asian",
    ("Oroqen", "JPT", "Japanese", "Yakut", "Daur", "Hezhen"): "Northeast Asian",
    ("Mandenka", "GWD", "MSL"): "West African (Senegambia)",
    ("ESN", "Yoruba", "YRI", "LWK", "BantuKenya"): "West-Central and East African",
    ("San", "MbutiPygmy", "BiakaPygmy"): "Central and Southern African forager",
    ("Pima", "Maya"): "Indigenous American (North and Central)",
    ("Surui", "Karitiana"): "Indigenous American (Amazonian)",
    ("ITU", "STU", "GIH", "BEB"): "South Asian",
    ("Kalash", "Brahui", "Balochi", "Makrani"): "Central Asian and Iranian plateau",
    ("Bedouin", "Mozabite", "Druze", "Palestinian"): "Middle Eastern and Mediterranean",
    ("FIN", "Orcadian", "Russian", "GBR", "CEU"): "Northern European",
    ("Papuan", "Melanesian"): "Oceanian",
}
PCS = 10
_COMPLEMENT = str.maketrans("ACGT", "TGCA")


def _chain(work: Path, build: str) -> Path:
    path = work / "chains" / Path(CHAINS[build]).name
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(CHAINS[build], path)
    return path


def _reference_bases(fasta: str, loci: list[tuple[str, int]]) -> list[str]:
    """The base at each locus (contigs named as the FASTA names them)."""
    # A regions file, not /dev/stdin, which Windows doesn't have.
    with tempfile.TemporaryDirectory() as tmp:
        regions = Path(tmp) / "regions.txt"
        regions.write_text("".join(f"{c}:{p}-{p}\n" for c, p in loci), encoding="utf-8")
        out = subprocess.run(
            ["samtools", "faidx", fasta, "-r", str(regions), "-n", "1000"],
            capture_output=True, text=True, encoding="utf-8", check=True,
        ).stdout  # fmt: skip
    return [line.upper() for line in out.splitlines() if not line.startswith(">")]


def _fasta_contigs(fasta: str, chrom: NDArray[np.uint8]) -> dict[int, str]:
    names = {
        line.split("\t")[0]
        for line in Path(fasta + ".fai").read_text(encoding="utf-8").splitlines()
    }
    return {
        int(c): f"chr{c}" if f"chr{c}" in names else str(c) for c in np.unique(chrom)
    }


def _lift(
    work: Path,
    build: str,
    fasta: str,
    chrom: NDArray[np.uint8],
    pos: NDArray[np.int32],
    ref: list[str],
) -> tuple[NDArray[np.uint8], NDArray[np.int32]]:
    """(chrom, pos) on ``build``, 0 where a site doesn't lift one-to-one onto
    the same strand with the same reference base."""
    from pyliftover import LiftOver

    lift = LiftOver(str(_chain(work, build)))
    out_chrom = np.zeros(len(pos), dtype=np.uint8)
    out_pos = np.zeros(len(pos), dtype=np.int32)
    for i, (c, p) in enumerate(zip(chrom, pos, strict=True)):
        hits = lift.convert_coordinate(f"chr{c}", int(p) - 1)
        if not hits or len(hits) != 1 or hits[0][2] != "+":
            continue
        target = hits[0][0].removeprefix("chr")
        if target.isdigit() and 1 <= int(target) <= 22:
            out_chrom[i], out_pos[i] = int(target), hits[0][1] + 1
    lifted = np.flatnonzero(out_pos)
    if not lifted.size:
        return out_chrom, out_pos
    contigs = _fasta_contigs(fasta, out_chrom[lifted])
    bases = _reference_bases(
        fasta, [(contigs[int(out_chrom[i])], int(out_pos[i])) for i in lifted]
    )
    for index, base in zip(lifted, bases, strict=True):
        if base != ref[index]:
            out_chrom[index] = out_pos[index] = 0
    return out_chrom, out_pos


def _quantise(p: np.ndarray) -> np.ndarray:
    rounded: np.ndarray = np.round(np.clip(p, 0, 1) * 65535)
    return rounded.astype(np.uint16)


def _pca(genotypes: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Allele frequencies, SNP loadings and sample scores of the standardised
    genotypes (missing calls at the mean), as plink --pca does; in chunks of
    sites to bound memory."""
    called = (genotypes >= 0).sum(axis=0)
    freq = np.where(genotypes > 0, genotypes, 0).sum(axis=0, dtype=np.int64) / (
        2 * called
    )
    scale = np.sqrt(2 * freq * (1 - freq))

    def chunk(start: int, stop: int) -> np.ndarray:
        g = genotypes[:, start:stop].astype(np.float32)
        x = (g - 2 * freq[start:stop]) / scale[start:stop]
        x[genotypes[:, start:stop] < 0] = 0
        return x.astype(np.float32)

    step = 10_000
    n, m = genotypes.shape
    gram = np.zeros((n, n), dtype=np.float64)
    for start in range(0, m, step):
        x = chunk(start, start + step)
        gram += x @ x.T
    values, vectors = np.linalg.eigh(gram)
    order = np.argsort(values)[::-1][:PCS]
    values, vectors = values[order], vectors[:, order]
    loadings = np.concatenate(
        [(chunk(s, s + step).T @ vectors) / np.sqrt(values) for s in range(0, m, step)]
    )
    scores = vectors * np.sqrt(values)
    return (
        freq.astype(np.float32),
        loadings.astype(np.float32),
        scores.astype(np.float32),
    )


def _components(
    k: int, q: np.ndarray, samples: list[str], meta: dict[str, dict[str, str]]
) -> list[dict[str, object]]:
    by_population: dict[str, list[int]] = defaultdict(list)
    for i, s in enumerate(samples):
        by_population[meta[s]["hgdp_tgp_meta.Population"]].append(i)
    populations = sorted(by_population)
    means = np.array([q[by_population[p]].mean(axis=0) for p in populations])
    components: list[dict[str, object]] = []
    for j in range(k):
        top = [populations[i] for i in np.argsort(-means[:, j])[:5]]
        region = meta[samples[by_population[top[0]][0]]]["hgdp_tgp_meta.Genetic.region"]
        name = (
            REGION_NAMES[region]
            if k == 7
            else next((v for pops, v in NAMES_12.items() if top[0] in pops), None)
        )
        if name is None:
            raise SystemExit(
                f"K={k} component {j}: no name for {top}; add one to NAMES"
            )
        components.append({
            "name": name,
            "region": region,
            "top_populations": {p: round(float(means[populations.index(p), j]), 3) for p in top},
        })  # fmt: skip
    if len({c["name"] for c in components}) != k:
        raise SystemExit(f"K={k}: two components got one name: {components}")
    return components


def package(work: Path, ks: list[int], fastas: dict[str, str]) -> None:
    meta = read_metadata(work)
    genotypes, samples, bim = read_bed(work / "sets" / "train")
    chrom = np.array([int(b[0].removeprefix("chr")) for b in bim], dtype=np.uint8)
    pos = np.array([int(b[3]) for b in bim], dtype=np.int32)
    alt = [b[4] for b in bim]
    ref = [b[5] for b in bim]
    order = np.lexsort((pos, chrom))
    if not np.array_equal(order, np.arange(len(order))):
        raise SystemExit("sites must be in genome order")
    grch38 = fastas["GRCh38"]
    contigs = _fasta_contigs(grch38, chrom)
    bases = _reference_bases(
        grch38, [(contigs[int(c)], int(p)) for c, p in zip(chrom, pos, strict=True)]
    )
    if bases != ref:
        raise SystemExit("GRCh38 reference alleles don't match hg38")
    arrays: dict[str, np.ndarray] = {
        "chrom_GRCh38": chrom, "pos_GRCh38": pos,
        "ref": np.array(ref, dtype="S1"), "alt": np.array(alt, dtype="S1"),
    }  # fmt: skip
    lifted = {}
    for build in ("GRCh37", "CHM13"):
        arrays[f"chrom_{build}"], arrays[f"pos_{build}"] = _lift(
            work, build, fastas[build], chrom, pos, ref
        )
        lifted[build] = int((arrays[f"pos_{build}"] > 0).sum())
    components = {}
    for k in ks:
        p = np.loadtxt(work / "adamixture" / "train" / f"train.{k}.P")
        q = np.loadtxt(work / "adamixture" / "train" / f"train.{k}.Q")
        arrays[f"P{k}"] = _quantise(p)
        components[str(k)] = _components(k, q, samples, meta)
    freq, loadings, scores = _pca(genotypes)
    arrays["pca_frequency"], arrays["pca_loadings"], arrays["pca_scores"] = (
        freq,
        loadings,
        scores,
    )
    arrays["pca_population"] = np.array(
        [meta[s]["hgdp_tgp_meta.Population"] for s in samples]
    )
    arrays["pca_region"] = np.array(
        [meta[s]["hgdp_tgp_meta.Genetic.region"] for s in samples]
    )
    info = {
        "version": REFERENCE_VERSION,
        "source": "gnomAD v3.1 HGDP+1KG LD-pruned genotypes (Koenig et al. 2024, Genome Research), "
        "gs://gcp-public-data--gnomad/release/3.1/secondary_analyses/hgdp_1kg/; CC0 1.0",
        "training_samples": len(samples),
        "sites": len(pos),
        "lifted": lifted,
        "trainer": "ADAMIXTURE 1.9.3 (BSD-3), seed 620, 3 initialisations",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "components": components,
    }
    arrays["info"] = np.array(json.dumps(info))
    out = work / f"wgsextract-ancestry-hgdp1kg-v{REFERENCE_VERSION}.npz"
    # These dynamic keys only name arrays; don't pass the allow_pickle option
    # because NumPy before 2.2 would serialize it as another entry.
    archive_entries: dict[str, Any] = arrays
    np.savez_compressed(out, **archive_entries)
    print(json.dumps({k: v for k, v in info.items() if k != "components"}, indent=1))
    print(f"{out}: {out.stat().st_size:,} bytes, sha256 {_sha256(out)}")
    with gzip.open(out.with_suffix(".components.json.gz"), "wt", encoding="utf-8") as f:
        json.dump(info["components"], f, indent=1)
