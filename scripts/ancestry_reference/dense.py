"""The dense chip painting reference (issue #2353): the regional view's allele
frequencies at the sites consumer chips test.

Chromosome painting (`ancestry admixture --paint`) paints from the base
reference's 187k LD-pruned sites, but only 23k-37k of them are on a given
chip, so chips paint far less accurately than whole genomes. This builds a
second, optional reference with each region's allele frequencies at the
union of WGSE's chip templates (``microarray/All_SNPs_GRCh38_ref.tab.gz``).

Source: gnomAD's phased HGDP+1KG haplotypes, v2 (SHAPEIT5-phased BCFs, one per
chromosome; CC0 1.0). Its samples are the base reference's, with two
contaminated samples removed and some populations relabelled; the regions
and the training/held-out split come from the base reference's v1 metadata
and ``sets/`` by sample ID, so neither the relabelling nor the removal
changes which samples train which region.

Steps (build.py):

- ``fetch-phased [--chrom N ...]``: a resumable, MD5-checked download of the
  BCFs and their indexes into ``WORK/phased/``, with a ``manifest.json``.
  ``--chrom 22`` alone is the pilot (about 0.28 GB).
- ``dense --chip-sites FILE [--chrom N ...]``: per chromosome, the chip sites'
  biallelic SNVs, each region's alt and called allele counts over its
  training samples (``bcftools +fill-tags``), kept at a minor allele
  frequency of at least MIN_MAF over all training samples, with positions
  that have more than one record dropped (split multi-allelic sites,
  including a SNV beside an indel); and the held-out
  samples' phased haplotypes at the same sites, for validation by
  simulation. Written to ``WORK/dense/chrN.npz``, stamped with the inputs
  that made it, and a site-count summary.
- ``package-dense --regions FILE --config FILE [--chrom N ...]``: the
  reference file, with the sites on GRCh38, GRCh37 and T2T-CHM13 (lifted
  and allele-checked as the base reference is), the regions' frequencies as
  uint16, and the regions file's SHA-256, which pins the two together.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

import numpy as np

from scripts.ancestry_reference.build import (
    BUCKET,
    _http,
    _sha256,
    read_metadata,
)
from scripts.ancestry_reference.regions import REGIONS, frequency

DENSE_VERSION = 1
NAME = f"wgsextract-ancestry-painting-hgdp1kg-v{DENSE_VERSION}.npz"
PHASED = "resources/hgdp_1kg/phased_haplotypes_v2/"
AUTOSOMES = tuple(range(1, 23))
MIN_MAF = 0.01
_CHUNK = 8 << 20
_ATTEMPTS = 5
# A BCF's chromosome, from its file name: "chr22" not followed by a digit.
_CHROM = re.compile(r"chr(\d+|X|Y)(?![0-9A-Za-z])")

# --- fetch-phased --------------------------------------------------------------


def _list(prefix: str) -> list[dict[str, Any]]:
    """The bucket's objects under ``prefix``: name, size, generation and
    (when GCS has one; composite objects don't) base64 MD5."""
    items: list[dict[str, Any]] = []
    token = None
    while True:
        query = {
            "prefix": prefix,
            "fields": "items(name,size,generation,md5Hash),nextPageToken",
        }
        if token:
            query["pageToken"] = token
        url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o?"
        with urllib.request.urlopen(
            url + urllib.parse.urlencode(query), timeout=120
        ) as r:
            page = json.load(r)
        items += [
            {
                "name": i["name"],
                "size": int(i["size"]),
                "generation": str(i["generation"]),
                "md5": i.get("md5Hash"),
            }
            for i in page.get("items", [])
        ]
        token = page.get("nextPageToken")
        if not token:
            return items


def select_phased(
    objects: Iterable[dict[str, Any]], chromosomes: Iterable[int]
) -> dict[int, list[dict[str, Any]]]:
    """Each chromosome's BCF and its index (``.csi``) among ``objects``.
    Exactly one of each is required: guessing between two would build from
    the wrong file without saying so."""
    found: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for o in objects:
        base = o["name"].rsplit("/", 1)[-1]
        kind = (
            "bcf"
            if base.endswith(".bcf")
            else "csi"
            if base.endswith(".bcf.csi")
            else None
        )
        match = _CHROM.search(base)
        if kind and match and match.group(1).isdigit():
            found.setdefault(int(match.group(1)), {"bcf": [], "csi": []})[kind].append(
                o
            )
    out: dict[int, list[dict[str, Any]]] = {}
    problems = []
    for c in chromosomes:
        files = found.get(c, {"bcf": [], "csi": []})
        if len(files["bcf"]) != 1 or len(files["csi"]) != 1:
            names = [o["name"] for o in files["bcf"] + files["csi"]]
            problems.append(f"chr{c}: {names or 'no BCF'}")
        else:
            out[c] = [files["bcf"][0], files["csi"][0]]
    if problems:
        raise SystemExit(
            "need exactly one BCF and one .bcf.csi per chromosome under "
            f"gs://{BUCKET}/{PHASED}; " + "; ".join(problems)
        )
    return out


Opener = Callable[[str, int], BinaryIO]


class RangeIgnored(OSError):
    """The server sent the whole object for a request from a byte offset."""


def _open_from(url: str, start: int) -> BinaryIO:
    """The object from byte ``start``; a response that ignored the Range
    header is refused so that resuming can't append the file to itself."""
    request = urllib.request.Request(url)
    if start:
        request.add_header("Range", f"bytes={start}-")
    response = urllib.request.urlopen(request, timeout=120)
    if start and response.status != 206:
        response.close()
        raise RangeIgnored(f"{url}: no partial content for bytes={start}-")
    stream: BinaryIO = response
    return stream


def _md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode()


def download(
    url: str,
    size: int,
    md5: str | None,
    dest: Path,
    opener: Opener = _open_from,
    *,
    generation: str = "0",
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """``url`` to ``dest`` through a partial file named for the object's
    ``generation``, resuming it across attempts and runs, then checked
    against ``size`` and ``md5``. ``url`` must name that generation too, so
    a replaced object never resumes another one's bytes. A file that fails
    the check is deleted, so the next run starts over."""
    if dest.is_file() and dest.stat().st_size == size:
        if md5 is None or _md5(dest) == md5:
            return
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(f"{dest.name}.{generation}.partial")
    for stale in dest.parent.glob(f"{dest.name}.*.partial"):
        if stale != partial:
            stale.unlink()
    if md5 is None:
        print(f"warning: {dest.name} has no MD5; checking its size only", flush=True)
    for attempt in range(_ATTEMPTS):
        start = partial.stat().st_size if partial.is_file() else 0
        if start > size:
            partial.unlink()
            start = 0
        if start == size:
            break
        try:
            with opener(url, start) as r, partial.open("ab") as out:
                for chunk in iter(lambda: r.read(_CHUNK), b""):
                    out.write(chunk)
        except RangeIgnored:
            # Start over from byte 0 rather than fail every later run too.
            partial.unlink()
            continue
        except OSError:
            if attempt == _ATTEMPTS - 1:
                raise
            sleep(min(60.0, 2.0**attempt))
            continue
        if partial.stat().st_size == size:
            break
    got = partial.stat().st_size if partial.is_file() else 0
    if got != size:
        raise RuntimeError(f"{url}: got {got} bytes, not {size}")
    if md5 is not None and _md5(partial) != md5:
        partial.unlink()
        raise RuntimeError(f"{url}: MD5 mismatch; the partial file was deleted")
    partial.replace(dest)


def fetch_phased(work: Path, chromosomes: Iterable[int]) -> Path:
    files = select_phased(_list(PHASED), chromosomes)
    folder = work / "phased"
    manifest = []
    for c, objects in sorted(files.items()):
        for o in objects:
            dest = folder / o["name"].rsplit("/", 1)[-1]
            print(f"chr{c}: {dest.name} ({o['size'] / 1e9:.2f} GB)", flush=True)
            url = f"{_http(o['name'])}?generation={o['generation']}"
            download(url, o["size"], o["md5"], dest, generation=o["generation"])
            manifest.append({"chrom": c, "file": dest.name, **o})
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "manifest.json"
    known = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    merged = {m["file"]: m for m in known + manifest}
    path.write_text(json.dumps(list(merged.values()), indent=1), encoding="utf-8")
    total = sum(o["size"] for objects in files.values() for o in objects)
    print(f"{len(files)} chromosomes, {total / 1e9:.2f} GB in {folder}")
    return folder


# --- dense ---------------------------------------------------------------------


def chip_sites(target: Path) -> dict[int, np.ndarray]:
    """The autosomal positions of a chip target file (``#``-commented,
    tab-separated CHROM, POS, ...; plain or gzipped), sorted and unique."""
    import gzip

    opener = gzip.open if target.suffix == ".gz" else open
    by_chrom: dict[int, list[int]] = {}
    with opener(target, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            chrom, pos = line.split("\t", 2)[:2]
            name = chrom.removeprefix("chr")
            if name.isdigit() and 1 <= int(name) <= 22:
                by_chrom.setdefault(int(name), []).append(int(pos))
    return {c: np.unique(np.array(p, dtype=np.int64)) for c, p in by_chrom.items()}


def _samples(path: Path) -> list[str]:
    """Sample IDs from a build.py ``sets/*.txt`` file (FID, IID per line)."""
    return [
        line.split()[1]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def region_groups(work: Path, panel: set[str]) -> tuple[dict[str, int], list[str]]:
    """Each training sample's region index, and the held-out samples, among
    the samples in the phased ``panel``. Admixed populations have no region
    (regions.py), so their samples train nothing."""
    meta = read_metadata(work)
    region_of = {p: j for j, (_, _, pops) in enumerate(REGIONS) for p in pops}
    groups = {
        s: region_of[meta[s]["hgdp_tgp_meta.Population"]]
        for s in _samples(work / "sets" / "train.txt")
        if s in panel and meta[s]["hgdp_tgp_meta.Population"] in region_of
    }
    holdout = [s for s in _samples(work / "sets" / "holdout.txt") if s in panel]
    empty = [REGIONS[j][0] for j in range(len(REGIONS)) if j not in groups.values()]
    if empty:
        raise SystemExit(f"no training samples in the phased panel for {empty}")
    return groups, holdout


def _bcftools(*args: str) -> str:
    return subprocess.run(
        ["bcftools", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _contig(bcf: Path, chrom: int) -> str:
    for line in _bcftools("index", "-s", str(bcf)).splitlines():
        name = line.split("\t", 1)[0]
        if name.removeprefix("chr") == str(chrom):
            return name
    raise SystemExit(f"{bcf.name} has no records on chromosome {chrom}")


def _records(
    bcf: Path, sites: Path, groups: Path, holdout: list[str], regions: int
) -> Iterator[str]:
    """The query lines of the chip sites' biallelic records, SNVs and indels
    alike (so that a SNV sharing its position with an indel can be dropped):
    POS, REF, ALT, each region's AC and AN, then (with held-out samples)
    their GTs run together, in the order of ``holdout``."""
    counts = "".join(f"\t%AC_g{j}\t%AN_g{j}" for j in range(regions))
    genotypes = "\t[%GT]" if holdout else ""
    query = ["bcftools", "query", "-f", f"%POS\t%REF\t%ALT{counts}{genotypes}\n"]
    if holdout:
        query[2:2] = ["-s", ",".join(holdout)]
    view = subprocess.Popen(
        ["bcftools", "view", "-T", str(sites), "-m2", "-M2", "-Ou", str(bcf)],
        stdout=subprocess.PIPE,
    )  # fmt: skip
    fill = subprocess.Popen(
        ["bcftools", "+fill-tags", "-Ou", "-", "--", "-S", str(groups), "-t", "AN,AC"],
        stdin=view.stdout, stdout=subprocess.PIPE,
    )  # fmt: skip
    assert view.stdout is not None and fill.stdout is not None
    view.stdout.close()
    out = subprocess.Popen(
        query, stdin=fill.stdout, stdout=subprocess.PIPE, text=True, encoding="utf-8"
    )
    fill.stdout.close()
    assert out.stdout is not None
    yield from out.stdout
    codes = [p.wait() for p in (view, fill, out)]
    if any(codes):
        raise SystemExit(f"bcftools failed on {bcf.name} (exit codes {codes})")


def _haplotypes(gt: str, samples: int) -> np.ndarray:
    """``0|1``-style phased calls run together, as (2 x samples) 0/1 alleles."""
    raw = np.frombuffer(gt.encode(), dtype=np.uint8)
    if raw.size != 3 * samples or np.any(raw[1::3] != ord("|")):
        raise SystemExit(f"expected {samples} phased biallelic calls, got {gt[:30]!r}")
    alleles = np.stack((raw[0::3], raw[2::3]), axis=1).reshape(-1) - ord("0")
    if np.any(alleles > 1):
        raise SystemExit(f"unexpected allele in {gt[:30]!r}")
    return alleles.astype(np.uint8)


def dense_chromosome(
    bcf: Path, chrom: int, positions: np.ndarray, groups: dict[str, int],
    holdout: list[str], out: Path, identity: dict[str, Any],
) -> dict[str, int]:  # fmt: skip
    """One chromosome's counts and held-out haplotypes at the chip sites,
    written to ``out`` with the ``identity`` of the inputs that made it;
    returns its site counts."""
    regions = len(REGIONS)
    out.parent.mkdir(parents=True, exist_ok=True)
    pos: list[int] = []
    ref: list[str] = []
    alt: list[str] = []
    counts: list[list[int]] = []
    haps: list[np.ndarray] = []
    if len(positions):
        contig = _contig(bcf, chrom)
        sites = out.with_suffix(".sites.tsv")
        sites.write_text(
            "".join(f"{contig}\t{p}\n" for p in positions), encoding="utf-8"
        )
        group_file = out.with_suffix(".groups.tsv")
        group_file.write_text(
            "".join(f"{s}\tg{j}\n" for s, j in groups.items()), encoding="utf-8"
        )
        for line in _records(bcf, sites, group_file, holdout, regions):
            fields = line.rstrip("\n").split("\t")
            pos.append(int(fields[0]))
            ref.append(fields[1])
            alt.append(fields[2])
            counts.append([int(x) for x in fields[3 : 3 + 2 * regions]])
            if holdout:
                haps.append(_haplotypes(fields[3 + 2 * regions], len(holdout)))
        sites.unlink()
        group_file.unlink()
    position = np.array(pos, dtype=np.int64)
    ac_an = np.array(counts, dtype=np.int64).reshape(len(pos), regions, 2)
    ac, an = ac_an[..., 0], ac_an[..., 1]
    total = ac.sum(axis=1) / np.maximum(an.sum(axis=1), 1)
    snv = np.array(
        [len(r) == 1 and len(a) == 1 for r, a in zip(ref, alt, strict=True)], dtype=bool
    )
    # A position twice is a split multi-allelic site (SNVs, or a SNV and an
    # indel): which allele is "alt" depends on the record, so none is kept.
    _, first, seen = np.unique(position, return_index=True, return_counts=True)
    single = np.zeros(len(pos), dtype=bool)
    single[first[seen == 1]] = True
    keep = (
        snv & single & (np.minimum(total, 1 - total) >= MIN_MAF) & (an.min(axis=1) > 0)
    )
    hap = (
        np.array(haps, dtype=np.uint8)[keep]
        if holdout
        else np.zeros((int(keep.sum()), 0), np.uint8)
    )
    np.savez_compressed(
        out,
        pos=position[keep].astype(np.int32),
        ref=np.array(ref, dtype="S1")[keep],
        alt=np.array(alt, dtype="S1")[keep],
        ac=ac[keep].astype(np.uint16),
        an=an[keep].astype(np.uint16),
        holdout_haplotypes=hap,
        holdout_samples=np.array(holdout, dtype=str),
        identity=np.array(json.dumps(identity, sort_keys=True)),
    )
    return {
        "chip_sites": len(positions),
        "snv_records": int(snv.sum()),
        "multiallelic_dropped": int((snv & ~single).sum()),
        "kept": int(keep.sum()),
    }


def inputs_identity(work: Path, target: Path) -> dict[str, Any]:
    """What a ``dense`` output depends on besides its BCF: the chip target,
    the training/held-out split and the sample metadata. package-dense
    refuses to combine chromosomes whose identities differ."""
    return {
        "chip_target": target.name,
        "chip_target_sha256": _sha256(target),
        "train_sha256": _sha256(work / "sets" / "train.txt"),
        "holdout_sha256": _sha256(work / "sets" / "holdout.txt"),
        "metadata_sha256": _sha256(work / "data" / "gnomad_meta_v1.tsv"),
        "min_maf": MIN_MAF,
    }


def build_dense(work: Path, target: Path, chromosomes: Iterable[int]) -> dict[str, Any]:
    sites = chip_sites(target)
    identity = inputs_identity(work, target)
    folder = work / "phased"
    summary: dict[str, Any] = {**identity, "chromosomes": {}}
    groups: dict[str, int] | None = None
    holdout: list[str] = []
    for c in chromosomes:
        bcfs = [
            p
            for p in folder.glob("*.bcf")
            if (m := _CHROM.search(p.name)) and m.group(1) == str(c)
        ]
        if len(bcfs) != 1:
            raise SystemExit(f"need one chr{c} BCF in {folder}; run fetch-phased first")
        if groups is None:
            panel = set(_bcftools("query", "-l", str(bcfs[0])).split())
            groups, holdout = region_groups(work, panel)
            summary["training_samples"] = len(groups)
            summary["holdout_samples"] = len(holdout)
        counts = dense_chromosome(
            bcfs[0], c, sites.get(c, np.zeros(0, np.int64)), groups, holdout,
            work / "dense" / f"chr{c}.npz", identity,
        )  # fmt: skip
        summary["chromosomes"][str(c)] = counts
        print(f"chr{c}: {counts}", flush=True)
    out = work / "dense" / "summary.json"
    known = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
    if all(known.get(k) == v for k, v in identity.items()):
        summary["chromosomes"] = {
            **known.get("chromosomes", {}),
            **summary["chromosomes"],
        }
    summary["totals"] = {
        key: sum(v[key] for v in summary["chromosomes"].values())
        for key in ("chip_sites", "snv_records", "multiallelic_dropped", "kept")
    }
    out.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(
        f"totals over {len(summary['chromosomes'])} chromosomes: {summary['totals']}\n{out}"
    )
    return summary


# --- package-dense -------------------------------------------------------------


def _quantise(p: np.ndarray) -> np.ndarray:
    rounded: np.ndarray = np.round(np.clip(p, 0, 1) * 65535)
    return rounded.astype(np.uint16)


def package_dense(
    work: Path, regions: Path, fastas: dict[str, str], chromosomes: Iterable[int]
) -> Path:
    from scripts.ancestry_reference.package import (
        _fasta_contigs,
        _lift,
        _reference_bases,
    )

    with np.load(regions, allow_pickle=False) as data:
        regions_info = json.loads(str(data["info"]))
    names = [r["name"] for r in regions_info["regions"]]
    if names != [name for name, _, _ in REGIONS]:
        raise SystemExit(f"{regions.name} holds other regions than regions.py")
    chroms, pos, ref, alt, ac, an = [], [], [], [], [], []
    included = []
    identity: dict[str, Any] | None = None
    for c in sorted(set(chromosomes)):
        path = work / "dense" / f"chr{c}.npz"
        if not path.is_file():
            raise SystemExit(f"{path} is missing; run the dense step first")
        with np.load(path, allow_pickle=False) as data:
            made_from = (
                json.loads(str(data["identity"])) if "identity" in data.files else None
            )
            if made_from is None or (identity is not None and made_from != identity):
                raise SystemExit(
                    f"{path.name} was built from other inputs (chip target, sample "
                    "split or metadata) than the chromosomes before it; rerun the "
                    "dense step for every chromosome"
                )
            identity = made_from
            chroms.append(np.full(len(data["pos"]), c, dtype=np.uint8))
            pos.append(data["pos"])
            ref.append(data["ref"])
            alt.append(data["alt"])
            ac.append(data["ac"])
            an.append(data["an"])
        included.append(c)
    chrom = np.concatenate(chroms)
    position = np.concatenate(pos).astype(np.int32)
    ref_alleles = [b.decode() for b in np.concatenate(ref)]
    grch38 = fastas["GRCh38"]
    contigs = _fasta_contigs(grch38, chrom)
    bases = _reference_bases(
        grch38,
        [(contigs[int(c)], int(p)) for c, p in zip(chrom, position, strict=True)],
    )
    if bases != ref_alleles:
        wrong = sum(b != r for b, r in zip(bases, ref_alleles, strict=True))
        raise SystemExit(f"{wrong} reference alleles don't match the GRCh38 FASTA")
    arrays: dict[str, np.ndarray] = {
        "chrom_GRCh38": chrom, "pos_GRCh38": position,
        "ref": np.concatenate(ref), "alt": np.concatenate(alt),
    }  # fmt: skip
    lifted = {}
    for build in ("GRCh37", "CHM13"):
        arrays[f"chrom_{build}"], arrays[f"pos_{build}"] = _lift(
            work, build, fastas[build], chrom, position, ref_alleles
        )
        lifted[build] = int((arrays[f"pos_{build}"] > 0).sum())
    alt_counts = np.concatenate(ac).astype(np.int64)
    called = np.concatenate(an).astype(np.int64)
    arrays["P"] = _quantise(frequency(alt_counts, called))
    assert identity is not None
    summary_path = work / "dense" / "summary.json"
    summary = (
        json.loads(summary_path.read_text(encoding="utf-8"))
        if summary_path.is_file()
        else {}
    )
    info = {
        "version": DENSE_VERSION,
        "source": "gnomAD HGDP+1KG phased haplotypes v2 (SHAPEIT5), "
        f"gs://{BUCKET}/{PHASED}; CC0 1.0",
        "regions_name": regions.name,
        "regions_sha256": _sha256(regions),
        "base_sha256": regions_info.get("base_sha256"),
        "chromosomes": included,
        "sites": len(position),
        "lifted": lifted,
        "inputs": identity,
        "training_samples": summary.get("training_samples"),
        "method": "supervised: each region's alt-allele frequency over its training "
        "samples (the base reference's split), (alt + 0.5) / (called + 1)",
        "p_encoding": "uint16, alt-allele frequency * 65535",
        "regions": names,
    }
    arrays["info"] = np.array(json.dumps(info))
    out = work / NAME
    archive_entries: dict[str, Any] = arrays
    np.savez_compressed(out, **archive_entries)
    print(json.dumps({k: v for k, v in info.items() if k != "regions"}, indent=1))
    print(f"{out}: {out.stat().st_size:,} bytes, sha256 {_sha256(out)}")
    return out
