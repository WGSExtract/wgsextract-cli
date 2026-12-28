"""A tiny ancestry reference and a sample drawn from it, for `ancestry admixture` tests.

A random 3-contig reference (chr1-chr3, standing in for GRCh38 with --build),
an ancestry reference .npz with SITES sites and random component frequencies
at K=7 and K=12, and one person whose alleles are drawn with known K=7
proportions; as reads (BAM), as a VCF and as a 23andMe-style raw file.
"""

from __future__ import annotations

import hashlib
import json
import random
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from tests.htslib_helpers import sam_to_bam

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

CONTIGS = ("chr1", "chr2", "chr3")
LENGTH = 400_000
SITES_PER_CONTIG = 1_000  # over 300 bp apart: a read covers one site
READ = 100
NAME = "wgsextract-ancestry-hgdp1kg-v1.npz"
_ACGT_BYTES = np.frombuffer(b"ACGT", dtype=np.uint8)


def _components(k: int) -> dict:
    return {
        "name": f"Component {k}",
        "region": "AFR",
        "top_populations": {"Yoruba": 0.9},
    }


def build(
    folder: Path,
    proportions: list[float],
    seed: int = 11,
    *,
    contigs: tuple[str, ...] = CONTIGS,
    length: int = LENGTH,
    sites_per_contig: int = SITES_PER_CONTIG,
) -> dict:
    """The reference genome, the ancestry reference (in ``folder/ancestry``, a library beside the FASTA) and
    the person's genotypes (0-2 alt copies per site)."""
    rng = random.Random(seed)
    seq_rng = np.random.default_rng(seed)
    nrng = np.random.default_rng(seed)
    folder.mkdir(parents=True, exist_ok=True)
    seqs = {
        c: bytes(_ACGT_BYTES[seq_rng.integers(0, 4, size=length)]).decode("ascii")
        for c in contigs
    }
    fasta = folder / "ref.fa"
    with fasta.open("w", encoding="utf-8") as f:
        for contig, seq in seqs.items():
            f.write(f">{contig}\n")
            f.writelines(seq[i : i + 60] + "\n" for i in range(0, length, 60))
    if _pysam is not None:
        _pysam.faidx(str(fasta))
    else:
        subprocess.run(["samtools", "faidx", str(fasta)], check=True)

    chrom, pos, ref, alt = [], [], [], []
    step = (length - 2 * READ) // sites_per_contig
    for c, contig in enumerate(contigs, 1):
        for i in range(sites_per_contig):
            p = READ + i * step + rng.randrange(step // 2)
            r = seqs[contig][p - 1]
            chrom.append(c)
            pos.append(p)
            ref.append(r)
            alt.append(rng.choice([b for b in "ACGT" if b != r]))
    n = len(pos)
    arrays: dict[str, np.ndarray] = {
        "chrom_GRCh38": np.array(chrom, dtype=np.uint8),
        "pos_GRCh38": np.array(pos, dtype=np.int32),
        "chrom_GRCh37": np.zeros(n, dtype=np.uint8),
        "pos_GRCh37": np.zeros(n, dtype=np.int32),
        "chrom_CHM13": np.zeros(n, dtype=np.uint8),
        "pos_CHM13": np.zeros(n, dtype=np.int32),
        "ref": np.array(ref, dtype="S1"),
        "alt": np.array(alt, dtype="S1"),
        "pca_frequency": np.full(n, 0.5, dtype=np.float32),
        "pca_loadings": np.zeros((n, 2), dtype=np.float32),
        "pca_scores": np.zeros((4, 2), dtype=np.float32),
        "pca_population": np.array(["A", "A", "B", "B"]),
        "pca_region": np.array(["AFR", "AFR", "EUR", "EUR"]),
    }
    frequencies = {}
    for k in (7, 12):
        p = nrng.beta(0.5, 0.5, size=(n, k))
        frequencies[k] = np.round(p * 65535) / 65535
        arrays[f"P{k}"] = np.round(p * 65535).astype(np.uint16)
    info = {
        "version": 1,
        "components": {
            str(k): [
                {**_components(j), "name": f"Component {j + 1} of {k}"}
                for j in range(k)
            ]
            for k in (7, 12)
        },
    }
    arrays["info"] = np.array(json.dumps(info))
    reflib = folder
    (reflib / "ancestry").mkdir()
    npz = reflib / "ancestry" / NAME
    with npz.open("wb") as f:
        np.savez_compressed(f, **arrays)  # type: ignore[arg-type]
    f_site = frequencies[7] @ np.array(proportions)
    genotypes = nrng.binomial(2, f_site)
    return {
        "fasta": fasta,
        "seqs": seqs,
        "contigs": contigs,
        "length": length,
        "reflib": reflib,
        "sha256": hashlib.sha256(npz.read_bytes()).hexdigest(),
        "sites": list(zip(chrom, pos, ref, alt, strict=True)),
        "genotypes": genotypes,
    }


def reads_bam(sample: dict, path: Path, depth: int, sites: int | None = None) -> Path:
    """An indexed BAM of single-end reads over the first ``sites`` sites."""
    rng = random.Random(5)
    contigs = sample.get("contigs", CONTIGS)
    length = sample.get("length", LENGTH)
    qual = "I" * READ
    cigar = f"{READ}M"
    rows: list[tuple[int, int, str]] = []
    n = 0
    for (c, pos, _ref, alt), g in list(
        zip(sample["sites"], sample["genotypes"], strict=True)
    )[:sites]:
        ref_id = c - 1
        contig = contigs[ref_id]
        seq = sample["seqs"][contig]
        half_g = g / 2
        for _ in range(depth):
            carries = rng.random() < half_g
            start = pos - rng.randrange(1, READ)
            read_seq = seq[start - 1 : start - 1 + READ]
            if carries:
                offset = pos - start
                read_seq = read_seq[:offset] + alt + read_seq[offset + 1 :]
            n += 1
            rows.append(
                (
                    ref_id,
                    start,
                    f"r{n}\t0\t{contig}\t{start}\t60\t{cigar}\t*\t0\t0\t"
                    f"{read_seq}\t{qual}\tRG:Z:rg\n",
                )
            )
    rows.sort(key=lambda item: (item[0], item[1]))
    header = ["@HD\tVN:1.6\tSO:coordinate\n"]
    header += [f"@SQ\tSN:{c}\tLN:{length}\n" for c in contigs]
    header.append("@RG\tID:rg\tSM:S\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    sam_bytes = ("".join(header) + "".join(row[2] for row in rows)).encode("ascii")
    try:
        res = subprocess.run(
            [
                "samtools",
                "view",
                "-b",
                "-1",
                "--write-index",
                "-o",
                f"{path}##idx##{path}.bai",
                "-",
            ],
            input=sam_bytes,
            check=False,
        )
    except OSError:
        pass  # The fallback uses the managed tool resolver.
    else:
        if res.returncode == 0:
            return path
    return Path(
        sam_to_bam(
            [line.rstrip("\n") for line in header]
            + [row[2].rstrip("\n") for row in rows],
            path,
        )
    )


def calls_vcf(
    sample: dict,
    path: Path,
    *,
    variants_only: bool,
    failed: frozenset[int] = frozenset(),
) -> Path:
    """A bgzipped, indexed single-sample VCF of the person's calls; the calls
    at site indexes ``failed`` carry a failing sample filter (FORMAT/FT)."""
    lines = [
        "##fileformat=VCFv4.2",
        *(f"##contig=<ID={c},length={sample['length']}>" for c in sample["contigs"]),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        *(
            ['##FORMAT=<ID=FT,Number=1,Type=String,Description="Sample filter">']
            if failed
            else []
        ),
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS",
    ]
    for i, ((c, pos, ref, alt), g) in enumerate(
        zip(sample["sites"], sample["genotypes"], strict=True)
    ):
        if variants_only and g == 0:
            continue
        gt = ("0/0", "0/1", "1/1")[g]
        sample_format = "GT"
        if failed:
            sample_format, gt = "GT:FT", f"{gt}:{'LowGQ' if i in failed else 'PASS'}"
        lines.append(
            f"{sample['contigs'][c - 1]}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\t{sample_format}\t{gt}"
        )
    plain = path.with_suffix("")
    plain.write_text("\n".join(lines) + "\n", encoding="utf-8")
    subprocess.run(["bgzip", "-f", str(plain)], check=True)
    subprocess.run(["tabix", "-p", "vcf", str(path)], check=True)
    return path


def raw_23andme(sample: dict, path: Path) -> Path:
    lines = [
        "# This data file generated by 23andMe",
        "# rsid\tchromosome\tposition\tgenotype",
    ]
    for i, ((c, pos, ref, alt), g) in enumerate(
        zip(sample["sites"], sample["genotypes"], strict=True)
    ):
        lines.append(f"rs{i}\t{c}\t{pos}\t{(ref + ref, ref + alt, alt + alt)[g]}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def regions_file(
    fixture: dict,
    dest: Path,
    extra: int = 3,
    seed: int = 5,
    rows: Sequence[int] | None = None,
    codes: Sequence[str] | None = None,
) -> str:
    """A regional view for ``fixture``'s reference at ``dest``: its first seven
    regions are the K=7 components (so the person's regional shares are the
    K=7 truth), then ``extra`` random ones, each in genetic region
    ``codes[j]`` (default AFR). Returns its SHA-256.

    With ``rows`` the file holds only those rows of the base reference and names
    them itself, as the v2 view does; without it the file matches the base row
    for row, as v1 does."""
    with np.load(fixture["reflib"] / "ancestry" / NAME) as data:
        p7 = data["P7"]
    rng = np.random.default_rng(seed)
    others = np.round(rng.beta(0.5, 0.5, size=(len(p7), extra)) * 65535)
    names = [f"Region {j + 1}" for j in range(7 + extra)]
    p = np.concatenate([p7, others.astype(np.uint16)], axis=1)
    info = {
        "version": 1 if rows is None else 2,
        "base_sha256": fixture["sha256"],
        "regions": [
            {
                "name": name,
                "region": codes[j] if codes else "AFR",
                "populations": {f"Pop{j}": 10},
            }
            for j, name in enumerate(names)
        ],
    }
    arrays: dict[str, np.ndarray] = {"info": np.array(json.dumps(info))}
    if rows is None:
        arrays["P"] = p
    else:
        picked = np.array(sorted(rows), dtype=np.int32)
        arrays["P"] = p[picked]
        arrays["rows"] = picked
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as f:
        np.savez_compressed(f, **arrays)
    return hashlib.sha256(dest.read_bytes()).hexdigest()


def painting_file(regions: Path, dest: Path, base: Path, temper: float = 0.25) -> str:
    """Chromosome painting's file at ``dest``, as build.py painting-continental
    makes it: the continental groups of the row-for-row regional view
    ``regions`` at the base reference's sites (``P_base``) and, standing in for
    the chip sites, at those same sites again (``P``), pinned to ``base``.
    Returns its SHA-256."""
    from scripts.ancestry_reference.continental import groups

    with np.load(base) as data:
        sites = {
            k: data[k]
            for k in data.files
            if k.startswith(("chrom_", "pos_", "ref", "alt"))
        }
    with np.load(regions) as data:
        p = data["P"].astype(np.float64) / 65535.0
        regions_info = json.loads(str(data["info"]))
    weights, records = groups(regions_info["regions"])
    columns = np.round(np.clip(p @ weights, 0, 1) * 65535).astype(np.uint16)
    info = {
        "version": 2,
        "base_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
        "groups": records,
        "temper": temper,
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as f:
        np.savez_compressed(
            f, P=columns, P_base=columns, info=np.array(json.dumps(info)), **sites
        )
    return hashlib.sha256(dest.read_bytes()).hexdigest()
