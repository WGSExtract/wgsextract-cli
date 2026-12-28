"""The `dense` step of build.py: chromosome painting's chip reference (#2353).

The base reference's 187k LD-pruned sites suit whole genomes, but a consumer
chip tests only 20k-37k of them, too few to paint with. This file holds each
region's allele frequencies at the sites the chips test: the union of WGSE's
chip templates (``All_SNPs_GRCh38_ref.tab.gz``), restricted to biallelic SNVs
with a minor allele frequency of at least 1% over the training samples.

The genotypes are gnomAD's SHAPEIT5-phased HGDP+1KG release (v2), the same
samples as the base reference; frequencies come from the base reference's
training split (build.split_samples) and its regions (regions.REGIONS), so
the file is row for row comparable with the regions file, whose SHA-256 it
records. Nearby chip sites are in linkage disequilibrium, so painting tempers
their emissions (``temper`` in the file's info), as the chr22 pilot chose.

    pixi run -e dev -x python -m scripts.ancestry_reference.build dense \\
        --work DIR --phased DIR --sites All_SNPs_GRCh38_ref.tab.gz \\
        --regions-file wgsextract-ancestry-regions-hgdp1kg-v1.npz --config FILE

``--phased`` holds ``chr{1..22}.bcf`` and their ``.csi`` from
``gs://gcp-public-data--gnomad/resources/hgdp_1kg/phased_haplotypes_v2/``
(19 GB). Prints the file's SHA-256 for src/wgsextract_cli/core/ancestry_reference.py.
"""

from __future__ import annotations

import gzip
import json
import subprocess
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from scripts.ancestry_reference.build import _sha256, read_metadata, split_samples
from scripts.ancestry_reference.package import _lift
from scripts.ancestry_reference.regions import ADMIXED, REGIONS, frequency

DENSE_VERSION = 1
_EXTRACTION_VERSION = 1
NAME = f"wgsextract-ancestry-painting-hgdp1kg-v{DENSE_VERSION}.npz"
PHASED = "gs://gcp-public-data--gnomad/resources/hgdp_1kg/phased_haplotypes_v2/"
MIN_MAF = 0.01
# Emission exponent for these sites: the chr22 pilot's best on chips (#2353).
TEMPER = 0.25
_CHUNK = 4096


def chip_sites(path: Path) -> dict[int, np.ndarray]:
    """Autosomal GRCh38 positions of the chip templates' union, by chromosome."""
    by_chrom: dict[int, list[int]] = defaultdict(list)
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                continue
            chrom, pos = line.split("\t", 2)[:2]
            chrom = chrom.removeprefix("chr")
            if chrom.isdigit() and 1 <= int(chrom) <= 22:
                by_chrom[int(chrom)].append(int(pos))
    return {c: np.unique(np.array(p, dtype=np.int64)) for c, p in by_chrom.items()}


def _haplotypes(lines: list[bytes]) -> np.ndarray:
    """(lines, haplotypes) alt-allele indicators; 255 marks a missing allele."""
    gts = b"".join(line.translate(None, b"|/") for line in lines)
    h = np.frombuffer(gts, dtype=np.uint8).reshape(len(lines), -1) - 48
    h[h > 1] = 255
    return h


def chromosome(
    bcf: Path, chrom: int, positions: np.ndarray, samples: list[str], group: np.ndarray
) -> dict[str, Any]:
    """Alt and called allele counts per region at ``chrom``'s chip sites.
    ``group`` gives each haplotype's region index (two per sample, in order)."""
    work = bcf.with_name(f"chr{chrom}.dense")
    work.mkdir(exist_ok=True)
    (work / "sites.tsv").write_text(
        "".join(f"chr{chrom}\t{p}\n" for p in positions), encoding="utf-8"
    )
    (work / "samples.txt").write_text(
        "".join(f"{s}\n" for s in samples), encoding="utf-8"
    )
    with subprocess.Popen(
        ["bcftools", "view", "-R", str(work / "sites.tsv"), "-S", str(work / "samples.txt"),
         "-m2", "-M2", "-v", "snps", "-Ou", str(bcf)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as view, subprocess.Popen(
        ["bcftools", "query", "-f", "%POS\t%REF\t%ALT\t[%GT]\n"],
        stdin=view.stdout, stdout=subprocess.PIPE,
    ) as query:  # fmt: skip
        assert view.stdout is not None and query.stdout is not None
        view.stdout.close()
        k = int(group.max()) + 1
        onehot = np.zeros((len(group), k), dtype=np.float32)
        onehot[np.arange(len(group)), group] = 1
        pos: list[int] = []
        ref: list[str] = []
        alt: list[str] = []
        alts: list[np.ndarray] = []
        calls: list[np.ndarray] = []
        lines: list[bytes] = []

        def flush() -> None:
            h = _haplotypes(lines)
            called = (h != 255).astype(np.float32)
            alts.append(np.where(h == 1, 1.0, 0.0).astype(np.float32) @ onehot)
            calls.append(called @ onehot)
            lines.clear()

        for line in query.stdout:
            p, r, a, gt = line.rstrip(b"\n").split(b"\t")
            pos.append(int(p))
            ref.append(r.decode())
            alt.append(a.decode())
            lines.append(gt)
            if len(lines) == _CHUNK:
                flush()
        if lines:
            flush()
        query_status = query.wait()
        view_status = view.wait()
    if query_status or view_status:
        raise SystemExit(f"bcftools failed on {bcf}")
    empty = np.zeros((0, k), dtype=np.float32)
    return {
        "chrom": chrom,
        "pos": np.array(pos, dtype=np.int32),
        "ref": ref,
        "alt": alt,
        "alt_count": np.concatenate(alts) if alts else empty,
        "called": np.concatenate(calls) if calls else empty,
    }


def _extract(
    cache: Path,
    phased: Path,
    sites: Path,
    samples: list[str],
    group: np.ndarray,
    threads: int,
) -> tuple[np.ndarray, np.ndarray, list[str], list[str], np.ndarray, np.ndarray, int]:
    """Every chromosome's counts, kept in ``cache``: the extraction is the slow
    part, so a rerun of the rest (the liftover, say) reuses it."""
    bcfs = [phased / f"chr{c}.bcf" for c in range(1, 23)]
    identity = json.dumps(
        {
            "version": _EXTRACTION_VERSION,
            "sites": _sha256(sites),
            "phased": [(_sha256(bcf), _sha256(Path(f"{bcf}.csi"))) for bcf in bcfs],
            "samples": samples,
            "group": group.tolist(),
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
                    [group] * 22,
                )
            )
        np.savez(
            cache,
            identity=np.array(identity),
            chrom=np.concatenate(
                [np.full(len(p["pos"]), p["chrom"], np.uint8) for p in parts]
            ),
            pos=np.concatenate([p["pos"] for p in parts]),
            ref=np.array([r for p in parts for r in p["ref"]], dtype="S1"),
            alt=np.array([a for p in parts for a in p["alt"]], dtype="S1"),
            alt_count=np.concatenate([p["alt_count"] for p in parts]).astype(np.int64),
            called=np.concatenate([p["called"] for p in parts]).astype(np.int64),
            chip_total=np.array(sum(len(v) for v in by_chrom.values())),
        )
    with np.load(cache, allow_pickle=False) as data:
        return (
            data["chrom"],
            data["pos"],
            data["ref"].astype(str).tolist(),
            data["alt"].astype(str).tolist(),
            data["alt_count"],
            data["called"],
            int(data["chip_total"]),
        )


def build_dense(
    work: Path,
    phased: Path,
    sites: Path,
    regions_file: Path,
    fastas: dict[str, str],
    threads: int,
) -> Path:
    meta = read_metadata(work)
    with np.load(regions_file, allow_pickle=False) as data:
        regions_info = json.loads(str(data["info"]))
    names = [r["name"] for r in regions_info["regions"]]
    if names != [name for name, _, _ in REGIONS]:
        raise SystemExit(f"{regions_file.name} doesn't hold regions.REGIONS")
    region_of = {p: j for j, (_, _, pops) in enumerate(REGIONS) for p in pops}
    in_panel = set(
        subprocess.run(
            ["bcftools", "query", "-l", str(phased / "chr22.bcf")],
            capture_output=True, text=True, check=True,
        ).stdout.split()
    )  # fmt: skip
    _, train, _ = split_samples(work, list(meta), meta)
    samples = [
        s
        for s in train
        if s in in_panel and meta[s]["hgdp_tgp_meta.Population"] in region_of
    ]
    counts = {
        name: sum(
            1 for s in samples if region_of[meta[s]["hgdp_tgp_meta.Population"]] == j
        )
        for j, name in enumerate(names)
    }
    print(f"training samples in the phased panel: {len(samples)} "
          f"(regions file: {regions_info['training_samples']})")  # fmt: skip
    group = np.repeat(
        [region_of[meta[s]["hgdp_tgp_meta.Population"]] for s in samples], 2
    )
    chrom, pos, ref, alt, alt_count, called, chip_total = _extract(
        work / "dense-counts.npz", phased, sites, samples, group, threads
    )
    af = alt_count.sum(1) / np.maximum(called.sum(1), 1)
    keep = np.minimum(af, 1 - af) >= MIN_MAF
    keep &= (called > 0).all(1)
    print(f"chip sites: {chip_total:,}; biallelic SNVs in "
          f"the panel: {len(pos):,}; MAF >= {MIN_MAF:.0%}: {int(keep.sum()):,}")  # fmt: skip
    chrom, pos = chrom[keep], pos[keep]
    ref = [r for r, k in zip(ref, keep, strict=True) if k]
    alt = [a for a, k in zip(alt, keep, strict=True) if k]
    p = frequency(alt_count[keep], called[keep])
    arrays: dict[str, np.ndarray] = {
        "chrom_GRCh38": chrom, "pos_GRCh38": pos,
        "ref": np.array(ref, dtype="S1"), "alt": np.array(alt, dtype="S1"),
        "P": np.round(np.clip(p, 0, 1) * 65535).astype(np.uint16),
    }  # fmt: skip
    lifted = {}
    for build in ("GRCh37", "CHM13"):
        arrays[f"chrom_{build}"], arrays[f"pos_{build}"] = _lift(
            work, build, fastas[build], chrom, pos, ref
        )
        lifted[build] = int((arrays[f"pos_{build}"] > 0).sum())
    info = {
        "version": DENSE_VERSION,
        "purpose": "chromosome painting of chip-density inputs (#2353)",
        "source": "gnomAD HGDP+1KG phased haplotypes v2 (SHAPEIT5), "
        + PHASED
        + "; CC0 1.0",
        "sites_from": "union of WGSE's chip templates (All_SNPs_GRCh38_ref.tab.gz), "
        f"biallelic SNVs with MAF >= {MIN_MAF} over the training samples",
        "regions_name": regions_file.name,
        "regions_sha256": _sha256(regions_file),
        "base_sha256": regions_info["base_sha256"],
        "training_samples": len(samples),
        "region_samples": counts,
        "admixed_not_sources": list(ADMIXED),
        "sites": int(len(pos)),
        "lifted": lifted,
        "method": "supervised: each region's alt-allele frequency over its training "
        "samples, (alt + 0.5) / (called + 1)",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "temper": TEMPER,
    }
    arrays["info"] = np.array(json.dumps(info))
    out = work / NAME
    archive_entries: dict[str, Any] = arrays
    np.savez_compressed(out, **archive_entries)
    print(
        json.dumps({k: v for k, v in info.items() if k != "region_samples"}, indent=1)
    )
    print(f"{out}: {out.stat().st_size:,} bytes, sha256 {_sha256(out)}")
    return out
