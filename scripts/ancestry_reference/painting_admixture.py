"""The `painting-admixture` step of build.py: chip-site K=7 and K=12 ADMIXTURE
allele-frequency tables for chromosome painting (#3231).

The base reference (``wgsextract-ancestry-hgdp1kg-v1.npz``) holds K=7 and K=12
ADMIXTURE allele frequencies at 187k LD-pruned sites, which suit whole genomes
but cover only 20k–37k sites on a consumer microarray. This step estimates the
same K=7 and K=12 ADMIXTURE components' allele frequencies at the union of
WGSE's chip templates (``All_SNPs_GRCh38_ref.tab.gz``, ~1.48M biallelic SNVs
with MAF >= 1%) using fixed-Q EM against the training samples' ADAMIXTURE Q
matrices (``work/adamixture/train/train.{k}.Q``) and gnomAD's SHAPEIT5-phased
HGDP+1KG genotypes.

Using ADMIXTURE K=7 and K=12 frequencies at the chip sites means:
- Continental (K=7) chromosome painting matches the genome-wide K=7 table on
  both whole genomes and microarrays.
- Sub-continental (K=12) chromosome painting works on microarrays as well as
  whole genomes.

    pixi run -e dev -x python -m scripts.ancestry_reference.build \\
        painting-admixture --work DIR --phased DIR \\
        --sites All_SNPs_GRCh38_ref.tab.gz \\
        --base wgsextract-ancestry-hgdp1kg-v1.npz --config FILE

``--phased`` holds ``chr{1..22}.bcf`` and their ``.csi`` from
``gs://gcp-public-data--gnomad/resources/hgdp_1kg/phased_haplotypes_v2/``
(19 GB). Prints the file's SHA-256 for src/wgsextract_cli/core/ancestry_reference.py.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from scripts.ancestry_reference.build import _sha256, read_metadata
from scripts.ancestry_reference.dense import (
    _CHUNK,
    MIN_MAF,
    PHASED,
    TEMPER,
    _haplotypes,
    chip_sites,
)
from scripts.ancestry_reference.package import _components, _lift

VERSION = 3
_EXTRACTION_VERSION = 1
NAME = f"wgsextract-ancestry-painting-hgdp1kg-v{VERSION}.npz"
EM_ITERATIONS = 40
EM_TOL = 1e-4


def estimate_p_em(
    alt_dosage: np.ndarray,
    ref_dosage: np.ndarray,
    q: np.ndarray,
    *,
    iterations: int = EM_ITERATIONS,
    tol: float = EM_TOL,
) -> np.ndarray:
    """Fixed-Q ADMIXTURE EM for allele frequencies ``P`` (sites x K).

    ``alt_dosage`` and ``ref_dosage`` are ``(sites, samples)`` float32 arrays
    holding the observed alt and ref allele counts per diploid sample (each in
    ``{0, 1, 2}``, summing to 2 when called and 0 when missing). ``q`` is
    ``(samples, K)`` float32 with rows summing to 1.

    Uses the standard ADMIXTURE M-step with a Beta(0.5, 0.5) Jeffreys prior
    (``(num + 0.5) / (den + 1.0)``) to avoid boundary 0/1 frequencies.
    """
    q32 = np.asarray(q, dtype=np.float32)
    called = alt_dosage + ref_dosage
    # Initialise with Q-weighted allele frequencies.
    p = (alt_dosage @ q32 + 0.5) / (called @ q32 + 1.0)
    p = np.clip(p, 1e-4, 1.0 - 1e-4).astype(np.float32)
    qt = np.ascontiguousarray(q32.T)
    eps = np.float32(1e-7)
    for _ in range(iterations):
        mu = np.clip(p @ qt, eps, np.float32(1.0) - eps)
        a_term = (alt_dosage / mu) @ q32
        r_term = (ref_dosage / (np.float32(1.0) - mu)) @ q32
        num = p * a_term
        den = num + (np.float32(1.0) - p) * r_term
        p_new = np.clip(
            (num + np.float32(0.5)) / (den + np.float32(1.0)),
            np.float32(1e-6),
            np.float32(1.0 - 1e-6),
        )
        if float(np.max(np.abs(p_new - p))) < tol:
            p = p_new
            break
        p = p_new
    result: np.ndarray = np.asarray(p, dtype=np.float32)
    return result


def chromosome(
    bcf: Path,
    chrom: int,
    positions: np.ndarray,
    samples: list[str],
    q_by_k: dict[int, np.ndarray],
) -> dict[str, Any]:
    """Extract chip-site genotypes on ``chrom`` and fit fixed-Q EM frequencies
    for every K in ``q_by_k``."""
    work = bcf.with_name(f"chr{chrom}.admixture_dense")
    work.mkdir(exist_ok=True)
    (work / "sites.tsv").write_text(
        "".join(f"chr{chrom}\t{p}\n" for p in positions),
        encoding="utf-8",
        newline="\n",
    )
    (work / "samples.txt").write_text(
        "".join(f"{s}\n" for s in samples),
        encoding="utf-8",
        newline="\n",
    )
    view = subprocess.Popen(
        [
            "bcftools",
            "view",
            "-R",
            str(work / "sites.tsv"),
            "-S",
            str(work / "samples.txt"),
            "-m2",
            "-M2",
            "-v",
            "snps",
            "-Ou",
            str(bcf),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    query = subprocess.Popen(
        ["bcftools", "query", "-f", "%POS\t%REF\t%ALT\t[%GT]\n"],
        stdin=view.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert view.stdout is not None and query.stdout is not None
    view.stdout.close()

    pos: list[int] = []
    ref: list[str] = []
    alt: list[str] = []
    alt_totals: list[np.ndarray] = []
    call_totals: list[np.ndarray] = []
    p_chunks: dict[int, list[np.ndarray]] = {k: [] for k in q_by_k}
    lines: list[bytes] = []
    n_samples = len(samples)

    def flush() -> None:
        h = _haplotypes(lines).reshape(len(lines), n_samples, 2)
        alt_d = (h == 1).sum(axis=2, dtype=np.int16).astype(np.float32)
        ref_d = (h == 0).sum(axis=2, dtype=np.int16).astype(np.float32)
        alt_totals.append(alt_d.sum(axis=1))
        call_totals.append((alt_d + ref_d).sum(axis=1))
        for k, q in q_by_k.items():
            p = estimate_p_em(alt_d, ref_d, q)
            p_chunks[k].append(
                np.round(np.clip(p, 0.0, 1.0) * 65535.0).astype(np.uint16)
            )
        lines.clear()

    try:
        for line in query.stdout:
            p_str, r, a, gt = line.rstrip(b"\r\n").split(b"\t")
            pos.append(int(p_str))
            ref.append(r.decode())
            alt.append(a.decode())
            lines.append(gt)
            if len(lines) == _CHUNK:
                flush()
        if lines:
            flush()
    finally:
        query.stdout.close()
        query_rc = query.wait()
        view_rc = view.wait()
    if query_rc or view_rc:
        raise SystemExit(f"bcftools failed on {bcf}")
    print(f"  chr{chrom}: {len(pos):,} biallelic chip SNVs fitted", flush=True)

    out: dict[str, Any] = {
        "chrom": chrom,
        "pos": np.array(pos, dtype=np.int32),
        "ref": ref,
        "alt": alt,
        "alt_total": np.concatenate(alt_totals)
        if alt_totals
        else np.zeros(0, np.float32),
        "call_total": np.concatenate(call_totals)
        if call_totals
        else np.zeros(0, np.float32),
    }
    for k in q_by_k:
        out[f"P{k}"] = (
            np.concatenate(p_chunks[k])
            if p_chunks[k]
            else np.zeros((0, k), dtype=np.uint16)
        )
    return out


def _extract(
    cache: Path,
    phased: Path,
    sites: Path,
    samples: list[str],
    q_by_k: dict[int, np.ndarray],
    threads: int,
) -> dict[str, Any]:
    """Run per-chromosome extraction + EM, cached in ``cache`` so liftover or
    packaging reruns skip the slow BCF scan."""
    bcfs = [phased / f"chr{c}.bcf" for c in range(1, 23)]
    identity = json.dumps(
        {
            "version": _EXTRACTION_VERSION,
            "sites": _sha256(sites),
            "phased": [(_sha256(bcf), _sha256(Path(f"{bcf}.csi"))) for bcf in bcfs],
            "samples": samples,
            "ks": sorted(q_by_k),
            "q_sha256": {
                str(k): hashlib.sha256(
                    np.ascontiguousarray(q_by_k[k], dtype=np.float32).tobytes()
                ).hexdigest()
                for k in sorted(q_by_k)
            },
            "em_iterations": EM_ITERATIONS,
            "em_tol": EM_TOL,
        }
    )
    reuse = False
    if cache.is_file():
        with np.load(cache, allow_pickle=False) as data:
            reuse = "identity" in data and str(data["identity"]) == identity
    if not reuse:
        by_chrom = chip_sites(sites)
        with ProcessPoolExecutor(threads) as pool:
            parts = list(
                pool.map(
                    chromosome,
                    bcfs,
                    range(1, 23),
                    [by_chrom[c] for c in range(1, 23)],
                    [samples] * 22,
                    [q_by_k] * 22,
                )
            )
        save: dict[str, Any] = {
            "identity": np.array(identity),
            "chrom": np.concatenate(
                [np.full(len(p["pos"]), p["chrom"], np.uint8) for p in parts]
            ),
            "pos": np.concatenate([p["pos"] for p in parts]),
            "ref": np.array([r for p in parts for r in p["ref"]], dtype="S1"),
            "alt": np.array([a for p in parts for a in p["alt"]], dtype="S1"),
            "alt_total": np.concatenate([p["alt_total"] for p in parts]),
            "call_total": np.concatenate([p["call_total"] for p in parts]),
            "chip_total": np.array(sum(len(v) for v in by_chrom.values())),
        }
        for k in q_by_k:
            save[f"P{k}"] = np.concatenate([p[f"P{k}"] for p in parts])
        np.savez(cache, **save)

    with np.load(cache, allow_pickle=False) as data:
        loaded: dict[str, Any] = {
            "chrom": data["chrom"],
            "pos": data["pos"],
            "ref": data["ref"].astype(str).tolist(),
            "alt": data["alt"].astype(str).tolist(),
            "alt_total": data["alt_total"],
            "call_total": data["call_total"],
            "chip_total": int(data["chip_total"]),
        }
        for k in q_by_k:
            loaded[f"P{k}"] = data[f"P{k}"]
        return loaded


def build_painting_admixture(
    work: Path,
    phased: Path,
    sites: Path,
    base: Path,
    ks: list[int],
    fastas: dict[str, str],
    threads: int,
) -> Path:
    meta = read_metadata(work)
    fam = work / "sets" / "train.fam"
    if not fam.is_file():
        raise SystemExit(f"training sample list not found: {fam}")
    train_samples = [
        line.split()[1]
        for line in fam.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    in_panel = set(
        subprocess.run(
            ["bcftools", "query", "-l", str(phased / "chr22.bcf")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
    )
    keep_idx = [i for i, s in enumerate(train_samples) if s in in_panel]
    samples = [train_samples[i] for i in keep_idx]

    with np.load(base, allow_pickle=False) as data:
        base_info = json.loads(str(data["info"]))

    q_by_k: dict[int, np.ndarray] = {}
    components: dict[str, list[dict[str, object]]] = {}
    for k in ks:
        q_path = work / "adamixture" / "train" / f"train.{k}.Q"
        if not q_path.is_file():
            raise SystemExit(f"ADAMIXTURE Q matrix not found: {q_path}")
        q_full = np.loadtxt(q_path, dtype=np.float32)
        if q_full.shape != (len(train_samples), k):
            raise SystemExit(
                f"{q_path}: expected shape ({len(train_samples)}, {k}), got {q_full.shape}"
            )
        comps = _components(k, q_full, train_samples, meta)
        base_comps = base_info["components"][str(k)]
        if [c["name"] for c in comps] != [c["name"] for c in base_comps]:
            raise SystemExit(
                f"K={k} component order in {q_path} does not match {base.name}"
            )
        components[str(k)] = base_comps
        q_by_k[k] = q_full[keep_idx]

    print(
        f"training samples in the phased panel: {len(samples)} / {len(train_samples)}"
    )
    extracted = _extract(
        work / "painting-admixture-cache.npz", phased, sites, samples, q_by_k, threads
    )
    af = extracted["alt_total"] / np.maximum(extracted["call_total"], 1.0)
    keep = (np.minimum(af, 1.0 - af) >= MIN_MAF) & (extracted["call_total"] > 0)
    print(
        f"chip sites: {extracted['chip_total']:,}; biallelic SNVs in the panel: "
        f"{len(extracted['pos']):,}; MAF >= {MIN_MAF:.0%}: {int(keep.sum()):,}"
    )
    chrom = extracted["chrom"][keep]
    pos = extracted["pos"][keep]
    ref = [r for r, flag in zip(extracted["ref"], keep, strict=True) if flag]
    alt = [a for a, flag in zip(extracted["alt"], keep, strict=True) if flag]

    arrays: dict[str, np.ndarray] = {
        "chrom_GRCh38": chrom,
        "pos_GRCh38": pos,
        "ref": np.array(ref, dtype="S1"),
        "alt": np.array(alt, dtype="S1"),
    }
    for k in ks:
        arrays[f"P{k}"] = extracted[f"P{k}"][keep]

    lifted = {}
    for build in ("GRCh37", "CHM13"):
        arrays[f"chrom_{build}"], arrays[f"pos_{build}"] = _lift(
            work, build, fastas[build], chrom, pos, ref
        )
        lifted[build] = int((arrays[f"pos_{build}"] > 0).sum())

    info = {
        "version": VERSION,
        "purpose": "chromosome painting of chip-density inputs with ADMIXTURE K=7 and K=12 (#3231)",
        "source": "gnomAD HGDP+1KG phased haplotypes v2 (SHAPEIT5), "
        + PHASED
        + "; CC0 1.0",
        "sites_from": "union of WGSE's chip templates (All_SNPs_GRCh38_ref.tab.gz), "
        f"biallelic SNVs with MAF >= {MIN_MAF} over the training samples",
        "base_name": base.name,
        "base_sha256": _sha256(base),
        "training_samples": len(samples),
        "ks": ks,
        "components": components,
        "sites": int(len(pos)),
        "lifted": lifted,
        "method": "fixed-Q ADMIXTURE EM against work/adamixture/train/train.{k}.Q "
        f"(up to {EM_ITERATIONS} iterations, tol={EM_TOL}, Beta(0.5, 0.5) prior)",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "temper": TEMPER,
    }
    arrays["info"] = np.array(json.dumps(info))
    out = work / NAME
    archive_entries: dict[str, Any] = arrays
    np.savez_compressed(out, **archive_entries)
    print(
        json.dumps(
            {k: v for k, v in info.items() if k != "components"},
            indent=1,
        )
    )
    print(f"{out}: {out.stat().st_size:,} bytes, sha256 {_sha256(out)}")
    return out
