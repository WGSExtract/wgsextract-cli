"""Build the `ancestry admixture` reference (issue #620) from gnomAD's HGDP+1KG release.

Run each step in order with this folder's Pixi environment (Hail, Java,
ADAMIXTURE, plink2), on a machine with ~10 GB of RAM:

    pixi run -m scripts/ancestry_reference/pixi.toml python \
        scripts/ancestry_reference/build.py STEP --work DIR

Steps:

- ``fetch``: the LD-pruned genotypes of the 4,151 HGDP+1KG samples (a Hail
  MatrixTable, ~7 GB in ~200k objects) and the sample metadata from gnomAD's
  public bucket (``gs://gcp-public-data--gnomad``, served over HTTPS).
- ``export``: the MatrixTable's autosomal biallelic SNVs as PLINK files (Hail).
- ``prepare``: sample QC as Koenig et al.'s PCA (no gnomAD hard filter,
  unrelated, not a PCA outlier; gnomAD's own outlier QC drops whole HGDP
  populations, such as the Papuans, so it isn't used), a held-out tenth of each 1000 Genomes population for validation,
  and variant QC on the training samples (call rate >= 98%, MAF >= 1%).
- ``train``: ADAMIXTURE at each K (default 7 and 12) on the training samples,
  and on training + held-out samples (the "full" fit validation compares
  against).
- ``package --config FILE``: the reference file: sites on GRCh38, GRCh37 and T2T-CHM13
  (lifted over with Hail, alleles checked against each FASTA), P quantised to
  uint16 per K, component labels and the reference populations' mean
  proportions, and a PCA of the training samples for later scoring (#617).
  Prints its SHA-256 for src/wgsextract_cli/core/ancestry_reference.py.
  Supply the local FASTA paths in the configuration file's
  ``[ancestry_reference.fasta]`` table (keys ``GRCh38``, ``GRCh37``, ``CHM13``).
- ``regions --base FILE``: the regional view's file (regions.py): each named
  region's allele frequencies over its training samples, aligned with the
  base reference FILE (the package step's .npz) and pinned to its SHA-256.
  Prints its SHA-256 for src/wgsextract_cli/core/ancestry_reference.py.
- ``validate-regions``: leave-one-out and held-out fits against the regions,
  written to ``regions-validation.json``.
- ``regions-v2 --base FILE --regions-v1 FILE --aadr DIR --sgdp-metadata FILE``:
  the wider regional view (regions.py). Keeps v1's regions with their
  published frequencies and adds the ones the AADR Human Origins present-day
  samples support, at the sites the two panels share, so the file names its
  own rows into the base reference. ``--sgdp-metadata`` is needed for that
  release's per-individual access gate.
- ``validate-regions-v2 --regions-v2 FILE ...``: leave-one-out fits for the
  new regions, written to ``regions-v2-validation.json``. Add ``--bootstrap``
  for interval widths.
- ``dense --phased DIR --sites FILE --regions-file FILE --config FILE``:
  chromosome painting's chip reference (dense.py): each region's frequencies at
  the chip templates' sites, from gnomAD's phased HGDP+1KG genotypes.
- ``painting-continental --base FILE --regions-file FILE --painting-v1 FILE``:
  chromosome painting's one file (continental.py): the seven continental
  groups at the base sites and the chip sites, derived from the published v1
  regions file and the dense step's file.
- ``painting-admixture --base FILE --phased DIR --sites FILE --config FILE``:
  chip-site K=7 and K=12 ADMIXTURE allele-frequency tables for chromosome
  painting (painting_admixture.py, #3231), estimated by fixed-Q EM against the
  training samples' ADAMIXTURE Q matrices and gnomAD's phased HGDP+1KG BCFs.

The base data are gnomAD v3.1 HGDP+1KG (Koenig et al. 2024, Genome Research),
released by gnomAD without access restrictions under CC0 1.0. The v2 view also
uses the AADR Human Origins release; which of its contributing studies the
panel may use, and why, is recorded in ``docs/ancestry-regions-sources.md``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

BUCKET = "gcp-public-data--gnomad"
ROOT = "release/3.1/secondary_analyses/hgdp_1kg/"
MT = ROOT + "pca_preprocessing/ld_pruned.mt/"
META = ROOT + "metadata_and_qc/gnomad_meta_v1.tsv"
OUTLIERS = ROOT + "pca/pca_outliers.txt"
RELATED = ROOT + "pca_preprocessing/related_sample_ids.ht/"
HERE = Path(__file__).resolve().parent
if not __package__:
    sys.path.insert(0, str(HERE.parents[1]))
HOLDOUT_FRACTION = 0.1
SEED = 620
# Held out too: the 1000 Genomes sample whose public 30x CRAM validates the
# whole pipeline, from reads to proportions.
FORCED_HOLDOUT = ("HG00096",)
REFERENCE_VERSION = 1
CHAINS = {
    "GRCh37": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/liftOver/hg38ToHg19.over.chain.gz",
    "CHM13": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/liftOver/hg38ToHs1.over.chain.gz",
}


def _http(name: str) -> str:
    return f"https://storage.googleapis.com/{BUCKET}/{urllib.parse.quote(name)}"


def _list(prefix: str) -> list[tuple[str, int]]:
    items: list[tuple[str, int]] = []
    token = None
    while True:
        query = {"prefix": prefix, "fields": "items(name,size),nextPageToken"}
        if token:
            query["pageToken"] = token
        url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o?"
        with urllib.request.urlopen(
            url + urllib.parse.urlencode(query), timeout=60
        ) as r:
            page = json.load(r)
        items += [(i["name"], int(i["size"])) for i in page.get("items", [])]
        token = page.get("nextPageToken")
        if not token:
            return items


def _download(name: str, size: int, dest: Path) -> None:
    if dest.is_file() and dest.stat().st_size == size:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    for attempt in range(5):
        try:
            with urllib.request.urlopen(_http(name), timeout=120) as r:
                partial.write_bytes(r.read())
            break
        except OSError:
            if attempt == 4:
                raise
    if partial.stat().st_size != size:
        raise RuntimeError(f"{name}: got {partial.stat().st_size} bytes, not {size}")
    partial.replace(dest)


def fetch(work: Path) -> None:
    data = work / "data"
    objects = _list(MT)
    with ThreadPoolExecutor(32) as pool:
        list(
            pool.map(
                lambda o: _download(
                    o[0], o[1], data / "ld_pruned.mt" / o[0][len(MT) :]
                ),
                objects,
            )
        )
    for name in (META, OUTLIERS):
        (size,) = [s for n, s in _list(name) if n == name]
        _download(name, size, data / Path(name).name)
    for name, size in _list(RELATED):
        _download(name, size, data / "related_sample_ids.ht" / name[len(RELATED) :])
    print(f"{len(objects)} MatrixTable objects in {data / 'ld_pruned.mt'}")


def export(work: Path, threads: int) -> None:
    """The genotypes as PLINK files, and the related samples gnomAD's PCA
    left out (Koenig et al. 2024) as a list."""
    (work / "plink").mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-c",
         "import hail as hl, sys; hl.init(master='local[2]', quiet=True); "
         "t = hl.read_table(sys.argv[1]); "
         "open(sys.argv[2], 'w').write(''.join(s + '\\n' for s in sorted(t.aggregate(hl.agg.collect(t.node.s)))))",
         str(work / "data" / "related_sample_ids.ht"),
         str(work / "data" / "related_sample_ids.txt")],
        check=True,
    )  # fmt: skip
    subprocess.run(
        [sys.executable, str(HERE / "export_plink.py"),
         str(work / "data" / "ld_pruned.mt"), str(work / "plink" / "hgdp1kg"),
         str(threads)],
        check=True,
    )  # fmt: skip


def _plink(*args: str) -> None:
    subprocess.run(["plink2", "--silent", *args], check=True)


def read_metadata(work: Path) -> dict[str, dict[str, str]]:
    with open(work / "data" / "gnomad_meta_v1.tsv", encoding="utf-8", newline="") as f:
        return {row["s"]: row for row in csv.DictReader(f, delimiter="\t")}


def split_samples(
    work: Path, samples: list[str], meta: dict[str, dict[str, str]]
) -> tuple[list[str], list[str], list[str]]:
    """(kept, train, holdout) of ``samples``, as Koenig et al.'s PCA: no gnomAD
    hard filter, unrelated, not a PCA outlier, with a genetic region; a seeded
    tenth of each 1000 Genomes population held out for validation. The dense
    step reuses it, so its frequencies come from the same training samples."""
    outliers = set(
        (work / "data" / "pca_outliers.txt").read_text(encoding="utf-8").split()
    )
    related = set(
        (work / "data" / "related_sample_ids.txt").read_text(encoding="utf-8").split()
    )
    kept = [
        s
        for s in samples
        if s in meta
        and meta[s]["sample_filters.hard_filtered"] == "false"
        and s not in related
        and s not in outliers
        and meta[s]["hgdp_tgp_meta.Genetic.region"] not in ("", "NA")
    ]
    by_population: dict[str, list[str]] = defaultdict(list)
    for s in kept:
        if meta[s]["hgdp_tgp_meta.Project"] == "1000 Genomes":
            by_population[meta[s]["hgdp_tgp_meta.Population"]].append(s)
    rng = random.Random(SEED)
    holdout: set[str] = set()
    for population in sorted(by_population):
        members = sorted(by_population[population])
        holdout.update(rng.sample(members, round(len(members) * HOLDOUT_FRACTION)))
    holdout |= {s for s in FORCED_HOLDOUT if s in kept}
    train = [s for s in kept if s not in holdout]
    return kept, train, sorted(holdout)


def prepare(work: Path) -> None:
    plink = work / "plink"
    meta = read_metadata(work)
    fam = [
        line.split()[1]
        for line in (plink / "hgdp1kg.fam").read_text(encoding="utf-8").splitlines()
    ]
    kept, train, holdout = split_samples(work, fam, meta)
    sets = work / "sets"
    sets.mkdir(exist_ok=True)
    for name, samples in (
        ("train", train),
        ("holdout", holdout),
        ("all", kept),
    ):
        (sets / f"{name}.txt").write_text(
            "".join(f"0\t{s}\n" for s in samples), encoding="utf-8"
        )
    _plink("--bfile", str(plink / "hgdp1kg"), "--keep", str(sets / "train.txt"),
           "--geno", "0.02", "--maf", "0.01", "--write-snplist", "--out",
           str(sets / "train"))  # fmt: skip
    for name in ("train", "holdout", "all"):
        _plink("--bfile", str(plink / "hgdp1kg"), "--keep", str(sets / f"{name}.txt"),
               "--extract", str(sets / "train.snplist"), "--make-bed",
               "--out", str(sets / name))  # fmt: skip
    regions = Counter(meta[s]["hgdp_tgp_meta.Genetic.region"] for s in train)
    print(f"samples: {len(fam)} -> {len(kept)} kept, {len(train)} train, "
          f"{len(holdout)} held out; train regions {dict(sorted(regions.items()))}")  # fmt: skip
    print(f"sites: {sum(1 for _ in open(sets / 'train.snplist', encoding='utf-8'))}")


def _validate_fit_outputs(work: Path, name: str, k: int, outputs: list[Path]) -> None:
    for path, suffix in zip(outputs, ("bim", "fam"), strict=True):
        with (work / "sets" / f"{name}.{suffix}").open() as handle:
            rows = sum(1 for _ in handle)
        values = np.loadtxt(path, ndmin=2)
        if values.shape != (rows, k) or not np.isfinite(values).all():
            raise ValueError(f"Incomplete fit output: {path}")


def train(work: Path, ks: list[int], threads: int, which: list[str]) -> None:
    for name in which:
        for k in ks:
            out = work / "adamixture" / name
            out.mkdir(parents=True, exist_ok=True)
            complete = out / f"{name}.{k}.complete"
            outputs = [out / f"{name}.{k}.{suffix}" for suffix in ("P", "Q")]
            if complete.is_file() and all(path.is_file() for path in outputs):
                continue
            complete.unlink(missing_ok=True)
            try:
                _validate_fit_outputs(work, name, k, outputs)
            except (OSError, ValueError):
                pass  # Missing or partial legacy outputs must be fitted again.
            else:
                complete.write_text("complete\n", encoding="utf-8")
                continue
            subprocess.run(
                ["adamixture", "--data_path", str(work / "sets" / f"{name}.bed"),
                 "--save_dir", str(out), "--name", name, "-k", str(k),
                 "-t", str(threads), "--seed", str(SEED), "--n_inits", "3"],
                check=True,
            )  # fmt: skip
            _validate_fit_outputs(work, name, k, outputs)
            complete.write_text("complete\n", encoding="utf-8")


def read_bed(prefix: Path) -> tuple[np.ndarray, list[str], list[list[str]]]:
    """(samples x sites) alt-allele dosages, -1 for missing; Hail writes A1 =
    alt, so a PLINK hom-A1 call (00) is 2 alt alleles."""
    samples = [
        line.split()[1]
        for line in prefix.with_suffix(".fam").read_text(encoding="utf-8").splitlines()
    ]
    bim = [
        line.split()
        for line in prefix.with_suffix(".bim").read_text(encoding="utf-8").splitlines()
    ]
    n, m = len(samples), len(bim)
    raw = np.fromfile(prefix.with_suffix(".bed"), dtype=np.uint8)
    assert raw[:3].tolist() == [0x6C, 0x1B, 0x01], "not a SNP-major PLINK .bed"
    per = (n + 3) // 4
    packed = raw[3:].reshape(m, per)
    codes = np.stack([(packed >> s) & 3 for s in (0, 2, 4, 6)], axis=2).reshape(m, -1)[
        :, :n
    ]
    lookup = np.array([2, -1, 1, 0], dtype=np.int8)
    return lookup[codes].T.copy(), samples, bim


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def reference_fastas(config: Path) -> dict[str, str]:
    with config.open("rb") as stream:
        settings = tomllib.load(stream).get("ancestry_reference", {})
    entries = settings.get("fasta") if isinstance(settings, dict) else None
    fastas = {}
    for build in ("GRCh38", "GRCh37", "CHM13"):
        value = entries.get(build) if isinstance(entries, dict) else None
        if not isinstance(value, str) or not value:
            raise ValueError(f"{config}: set {build} in [ancestry_reference.fasta]")
        path = config.parent / Path(value).expanduser()
        if not path.is_file():
            raise ValueError(f"{config}: {build} FASTA not found: {path}")
        if not Path(f"{path}.fai").is_file():
            raise ValueError(
                f"{config}: {build} FASTA index not found beside {path}; "
                "index the FASTA with samtools faidx"
            )
        fastas[build] = str(path)
    return fastas


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "step",
        choices=(
            "fetch", "export", "prepare", "train", "package", "regions",
            "validate-regions", "regions-v2", "validate-regions-v2", "dense",
            "painting-continental", "painting-admixture",
        ),
    )  # fmt: skip
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--k", type=int, nargs="+", default=[7, 12])
    parser.add_argument("--sets", nargs="+", default=["train", "all"])
    parser.add_argument("--config", type=Path, help="Local FASTA config for package")
    parser.add_argument(
        "--base", type=Path, help="The package step's .npz, for the regions step"
    )
    parser.add_argument(
        "--regions-v1", type=Path, help="The published v1 regions .npz, for regions-v2"
    )
    parser.add_argument(
        "--aadr", type=Path, help="Directory holding the AADR Human Origins release"
    )
    parser.add_argument(
        "--sgdp-metadata", type=Path, help="SGDP_metadata.txt, for its access gate"
    )
    parser.add_argument(
        "--regions-v2", type=Path, help="The regions-v2 step's .npz, to validate"
    )
    parser.add_argument(
        "--bootstrap", type=int, default=0, help="Bootstrap replicates for intervals"
    )
    parser.add_argument("--phased", type=Path, help="Phased BCFs, for the dense step")
    parser.add_argument(
        "--sites", type=Path, help="All_SNPs_GRCh38_ref.tab.gz, for the dense step"
    )
    parser.add_argument(
        "--regions-file", type=Path, help="The regions step's .npz, for the dense step"
    )
    parser.add_argument(
        "--painting-v1",
        type=Path,
        help="The dense step's .npz, for the painting-continental step",
    )
    args = parser.parse_args()
    if args.step == "fetch":
        fetch(args.work)
    elif args.step == "export":
        export(args.work, args.threads)
    elif args.step == "prepare":
        prepare(args.work)
    elif args.step == "train":
        train(args.work, args.k, args.threads, args.sets)
    elif args.step == "regions":
        if args.base is None or not args.base.is_file():
            parser.error("regions requires --base with the package step's .npz")
        from scripts.ancestry_reference.regions import build_regions

        build_regions(args.work, args.base)
    elif args.step == "regions-v2":
        missing = [
            flag
            for flag, value in (
                ("--base", args.base),
                ("--regions-v1", args.regions_v1),
                ("--aadr", args.aadr),
                ("--sgdp-metadata", args.sgdp_metadata),
            )
            if value is None or not value.exists()
        ]
        if missing:
            parser.error(f"regions-v2 requires {', '.join(missing)}")
        from scripts.ancestry_reference.regions import build_regions_v2

        build_regions_v2(
            args.base, args.regions_v1, args.aadr, args.sgdp_metadata, args.work
        )
    elif args.step == "validate-regions-v2":
        missing = [
            flag
            for flag, value in (
                ("--base", args.base),
                ("--regions-v2", args.regions_v2),
                ("--aadr", args.aadr),
                ("--sgdp-metadata", args.sgdp_metadata),
            )
            if value is None or not value.exists()
        ]
        if missing:
            parser.error(f"validate-regions-v2 requires {', '.join(missing)}")
        from scripts.ancestry_reference.regions import validate_regions_v2

        validate_regions_v2(
            args.regions_v2,
            args.base,
            args.aadr,
            args.sgdp_metadata,
            args.threads,
            args.bootstrap,
        )
    elif args.step == "validate-regions":
        from scripts.ancestry_reference.regions import validate_regions

        validate_regions(args.work, args.threads)
    elif args.step == "dense":
        if None in (args.phased, args.sites, args.regions_file, args.config):
            parser.error(
                "dense requires --phased, --sites, --regions-file and --config"
            )
        from scripts.ancestry_reference.dense import build_dense

        build_dense(
            args.work,
            args.phased,
            args.sites,
            args.regions_file,
            reference_fastas(args.config),
            args.threads,
        )
    elif args.step == "painting-continental":
        missing = [
            flag
            for flag, value in (
                ("--base", args.base),
                ("--regions-file", args.regions_file),
                ("--painting-v1", args.painting_v1),
            )
            if value is None or not value.is_file()
        ]
        if missing:
            parser.error(f"painting-continental requires {', '.join(missing)}")
        from scripts.ancestry_reference.continental import build_continental

        build_continental(args.work, args.base, args.regions_file, args.painting_v1)
    elif args.step == "painting-admixture":
        missing = [
            flag
            for flag, value in (
                ("--base", args.base),
                ("--phased", args.phased),
                ("--sites", args.sites),
                ("--config", args.config),
            )
            if value is None or not value.exists()
        ]
        if missing:
            parser.error(f"painting-admixture requires {', '.join(missing)}")
        from scripts.ancestry_reference.painting_admixture import (
            build_painting_admixture,
        )

        build_painting_admixture(
            args.work,
            args.phased,
            args.sites,
            args.base,
            args.k,
            reference_fastas(args.config),
            args.threads,
        )
    else:
        if args.config is None:
            parser.error(
                "package requires --config with an [ancestry_reference.fasta] table"
            )
        try:
            fastas = reference_fastas(args.config)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        from scripts.ancestry_reference.package import package

        package(args.work, args.k, fastas)


if __name__ == "__main__":
    main()
