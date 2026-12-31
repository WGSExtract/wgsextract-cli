"""The maintainer-only reference builder uses explicitly configured assemblies."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

BUILD = Path(__file__).resolve().parents[1] / "scripts/ancestry_reference/build.py"

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None


def _run_build(*argv: str) -> subprocess.CompletedProcess[str]:
    from scripts.ancestry_reference import build as build_mod

    stdout = io.StringIO()
    stderr = io.StringIO()
    saved_argv = list(sys.argv)
    returncode = 0
    try:
        sys.argv = [str(BUILD), *argv]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            build_mod.main()
    except SystemExit as exc:
        if exc.code is None:
            returncode = 0
        elif isinstance(exc.code, int):
            returncode = exc.code
        else:
            stderr.write(f"{exc.code}\n")
            returncode = 1
    except Exception as exc:
        stderr.write(f"{type(exc).__name__}: {exc}\n")
        returncode = 1
    finally:
        sys.argv[:] = saved_argv
    return subprocess.CompletedProcess(
        [sys.executable, str(BUILD), *argv],
        returncode,
        stdout.getvalue(),
        stderr.getvalue(),
    )


@pytest.mark.parametrize(
    ("input_state", "error"),
    [
        ("no-config", "package requires --config"),
        ("no-fasta", "GRCh38 FASTA not found"),
        ("no-index", "index the FASTA with samtools faidx"),
    ],
)
def test_package_reports_missing_local_reference_inputs(
    tmp_path: Path, input_state: str, error: str
) -> None:
    args = ["package", "--work", str(tmp_path)]
    if input_state != "no-config":
        config = tmp_path / "config.toml"
        config.write_text(
            '[ancestry_reference.fasta]\nGRCh38 = "assembly.fa"\n', encoding="utf-8"
        )
        args.extend(["--config", str(config)])
    if input_state == "no-index":
        (tmp_path / "assembly.fa").write_bytes(b">chr1\nA\n")
    result = _run_build(*args)
    assert result.returncode == 2
    assert error in result.stderr


@pytest.fixture
def package_inputs(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("samtools") is None:
        pytest.skip("Builder needs samtools on PATH")
    if sys.platform == "win32":
        pytest.skip("Builder uses /dev/stdin")
    work = tmp_path / "work"
    for subdir in ("data", "sets", "chains", "adamixture/train"):
        (work / subdir).mkdir(parents=True)

    config = tmp_path / "config.toml"
    entries = ["[ancestry_reference.fasta]"]
    for build, contig in (("GRCh38", "1"), ("GRCh37", "chr1"), ("CHM13", "1")):
        fasta = tmp_path / f"{build}.fa"
        fasta.write_bytes(f">{contig}\n{'A' * 12}\n".encode("ascii"))
        if _pysam is not None:
            _pysam.faidx(str(fasta))
        else:
            subprocess.run(["samtools", "faidx", str(fasta)], check=True)
        entries.append(f"{build} = {json.dumps(fasta.name)}")
    config.write_text("\n".join(entries), encoding="utf-8")
    for chain in ("hg38ToHg19.over.chain.gz", "hg38ToHs1.over.chain.gz"):
        with gzip.open(work / "chains" / chain, "wt", encoding="utf-8") as stream:
            stream.write("chain 1 chr1 12 + 0 12 chr1 12 + 0 12 1\n12\n")

    regions = ("AFR", "AMR", "CSA", "EAS", "EUR", "MID", "OCE")
    (work / "data/gnomad_meta_v1.tsv").write_text(
        "s\thgdp_tgp_meta.Population\thgdp_tgp_meta.Genetic.region\n"
        + "".join(f"s{i}\tpop{i % 7}\t{regions[i % 7]}\n" for i in range(12)),
        encoding="utf-8",
    )
    (work / "sets/train.fam").write_text(
        "".join(f"0 s{i} 0 0 0 0\n" for i in range(12)), encoding="utf-8"
    )
    (work / "sets/train.bim").write_text(
        "".join(f"1 snp{i} 0 {i + 1} G A\n" for i in range(12)), encoding="utf-8"
    )
    # SNP-major PLINK, one hom-alt sample per site and hom-ref elsewhere.
    (work / "sets/train.bed").write_bytes(
        b"\x6c\x1b\x01"
        + bytes(
            255 ^ (3 << (2 * (site % 4))) if byte == site // 4 else 255
            for site in range(12)
            for byte in range(3)
        )
    )
    (work / "adamixture/train/train.7.P").write_text(
        (" ".join(["0.1"] * 7) + "\n") * 12, encoding="utf-8"
    )
    (work / "adamixture/train/train.7.Q").write_text(
        "".join(
            " ".join(str(int(component == sample % 7)) for component in range(7)) + "\n"
            for sample in range(12)
        ),
        encoding="utf-8",
    )

    return work, config


def test_package_accepts_configured_numeric_grch38_contigs(
    package_inputs: tuple[Path, Path],
) -> None:
    work, config = package_inputs
    result = _run_build(
        "package",
        "--work",
        str(work),
        "--config",
        str(config),
        "--k",
        "7",
    )
    assert result.returncode == 0, result.stderr
    assert json.JSONDecoder().raw_decode(result.stdout)[0]["lifted"] == {
        "GRCh37": 12,
        "CHM13": 12,
    }


@pytest.mark.parametrize("fault", ["reference", "order"])
def test_optimized_package_rejects_inconsistent_bim(
    package_inputs: tuple[Path, Path], fault: str
) -> None:
    work, config = package_inputs
    bim = work / "sets/train.bim"
    rows = bim.read_text(encoding="utf-8").splitlines(keepends=True)
    if fault == "reference":
        rows[0] = rows[0].replace("G A", "G T")
        message = "GRCh38 reference alleles"
    else:
        rows.reverse()
        message = "genome order"
    bim.write_text("".join(rows), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-O",
            str(BUILD),
            "package",
            "--work",
            str(work),
            "--config",
            str(config),
            "--k",
            "7",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.skipif(shutil.which("bcftools") is None, reason="Builder needs bcftools")
def test_dense_counts_follow_reassigned_samples(tmp_path: Path) -> None:
    import numpy as np

    from scripts.ancestry_reference.dense import _extract

    sites = tmp_path / "sites.gz"
    chromosomes = [f"chr{i}" for i in range(1, 23)]
    with gzip.open(sites, "wt", encoding="ascii") as stream:
        stream.writelines(f"{c}\t10\n" for c in chromosomes)
    vcf = tmp_path / "phased.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={c},length=100>\n" for c in chromosomes)
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\ta\tb\n"
        + "".join(f"{c}\t10\t.\tA\tC\t.\t.\t.\tGT\t0|0\t1|1\n" for c in chromosomes),
        encoding="ascii",
    )
    bcf = tmp_path / "phased.bcf"
    subprocess.run(["bcftools", "view", "-Ob", "-o", str(bcf), str(vcf)], check=True)
    subprocess.run(["bcftools", "index", str(bcf)], check=True)
    for chrom in chromosomes:
        shutil.copyfile(bcf, tmp_path / f"{chrom}.bcf")
        shutil.copyfile(f"{bcf}.csi", tmp_path / f"{chrom}.bcf.csi")
    cache = tmp_path / "dense-counts.npz"
    args = (cache, tmp_path, sites, ["a", "b"])
    before = _extract(*args, np.array([0, 0, 1, 1]), 1)
    after = _extract(*args, np.array([1, 1, 0, 0]), 1)
    assert before[4].tolist() == [[0, 2]] * 22
    assert after[4].tolist() == [[2, 0]] * 22


def _write_bed(
    prefix: Path, dosages: list[list[int]], sites: list[tuple[int, int]]
) -> None:
    """A SNP-major PLINK set of (samples x sites) alt dosages (-1 missing);
    A1 is the alt allele, as Hail writes it."""
    code = {2: 0b00, -1: 0b01, 1: 0b10, 0: 0b11}
    n = len(dosages)
    body = bytearray()
    for j in range(len(sites)):
        packed = [0] * ((n + 3) // 4)
        for i in range(n):
            packed[i // 4] |= code[dosages[i][j]] << (2 * (i % 4))
        body += bytes(packed)
    prefix.with_suffix(".bed").write_bytes(b"\x6c\x1b\x01" + bytes(body))
    prefix.with_suffix(".fam").write_text(
        "".join(f"0 s{i} 0 0 0 0\n" for i in range(n)), encoding="utf-8"
    )
    prefix.with_suffix(".bim").write_text(
        "".join(f"{c} snp{j} 0 {p} A G\n" for j, (c, p) in enumerate(sites)),
        encoding="utf-8",
    )


def test_regions_step_builds_supervised_frequencies_pinned_to_the_base(
    tmp_path: Path,
) -> None:
    import numpy as np

    sys.path.insert(0, str(BUILD.parents[2]))
    from scripts.ancestry_reference.regions import ADMIXED, NAME, REGIONS

    work = tmp_path / "work"
    (work / "data").mkdir(parents=True)
    (work / "sets").mkdir()
    populations = [p for _, _, pops in REGIONS for p in pops] + list(ADMIXED)
    # Two samples per population; at site 0 the first region's samples carry
    # 2, 1 alt alleles and everyone else none; site 1 is missing for sample 0.
    first = set(REGIONS[0][2])
    samples = [p for p in populations for _ in range(2)]
    dosages = []
    for i, p in enumerate(samples):
        site0 = (2 if i % 2 == 0 else 1) if p in first else 0
        dosages.append([site0, -1 if i == 0 else 1, 0])
    sites = [(1, 100), (1, 200), (2, 50)]
    _write_bed(work / "sets" / "train", dosages, sites)
    (work / "data/gnomad_meta_v1.tsv").write_text(
        "s\thgdp_tgp_meta.Population\n"
        + "".join(f"s{i}\t{p}\n" for i, p in enumerate(samples)),
        encoding="utf-8",
    )
    base = tmp_path / "base.npz"
    np.savez(
        base,
        chrom_GRCh38=np.array([c for c, _ in sites], dtype=np.uint8),
        pos_GRCh38=np.array([p for _, p in sites], dtype=np.int32),
    )

    # Keep one real script-subprocess build case so bootstrap and __main__ stay covered.
    result = subprocess.run(
        [sys.executable, str(BUILD), "regions", "--work", str(work), "--base", str(base)],
        text=True, encoding="utf-8", capture_output=True, timeout=60,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    with np.load(work / NAME, allow_pickle=False) as data:
        p = data["P"].astype(float) / 65535
        info = json.loads(str(data["info"]))
    assert p.shape == (3, len(REGIONS))
    assert info["base_sha256"] == hashlib.sha256(base.read_bytes()).hexdigest()
    assert [r["name"] for r in info["regions"]] == [name for name, _, _ in REGIONS]
    # Admixed populations are not sources.
    assert info["training_samples"] == 2 * (len(populations) - len(ADMIXED))
    n_first = 2 * len(first)
    # Half a pseudo-allele each way: (alt + 0.5) / (called + 1).
    assert p[0, 0] == pytest.approx((1.5 * n_first + 0.5) / (2 * n_first + 1), abs=1e-4)
    assert p[0, 1] == pytest.approx(0.5 / (2 * 2 * len(REGIONS[1][2]) + 1), abs=1e-4)
    assert p[1, 0] == pytest.approx(
        (n_first - 1 + 0.5) / (2 * (n_first - 1) + 1), abs=1e-4
    )


def test_regions_step_refuses_a_base_with_other_sites(tmp_path: Path) -> None:
    import numpy as np

    work = tmp_path / "work"
    (work / "data").mkdir(parents=True)
    (work / "sets").mkdir()
    _write_bed(work / "sets" / "train", [[0, 1]], [(1, 100), (1, 200)])
    (work / "data/gnomad_meta_v1.tsv").write_text(
        "s\thgdp_tgp_meta.Population\ns0\tGBR\n", encoding="utf-8"
    )
    base = tmp_path / "base.npz"
    np.savez(base, chrom_GRCh38=np.array([1, 1], dtype=np.uint8),
             pos_GRCh38=np.array([100, 201], dtype=np.int32))  # fmt: skip
    result = _run_build("regions", "--work", str(work), "--base", str(base))
    assert result.returncode != 0
    assert "doesn't hold base.npz's sites" in result.stderr


def _npz(path: Path, **arrays) -> str:
    import numpy as np

    np.savez_compressed(path, **arrays)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_regions_v2_validation_refuses_swapped_base_alleles(tmp_path: Path) -> None:
    import numpy as np

    from scripts.ancestry_reference.regions import validate_regions_v2

    base = tmp_path / "base.npz"
    sites = {"chrom_GRCh37": [1, 1], "pos_GRCh37": [100, 200]}
    pinned = _npz(base, **sites, ref=["A", "G"], alt=["C", "T"])
    panel = tmp_path / "regions-v2.npz"
    _npz(
        panel,
        info=json.dumps(
            {"base_sha256": pinned, "regions": [{"name": "A", "region": "EUR"}]}
        ),
        rows=np.array([0, 1]),
        P=np.array([[1000], [3000]], dtype=np.uint16),
    )
    _npz(base, **sites, ref=["C", "G"], alt=["A", "T"])
    with pytest.raises(SystemExit, match="was not built from base.npz"):
        validate_regions_v2(panel, base, tmp_path, tmp_path / "sgdp.tsv", 1)


def test_painting_continental_step_derives_the_groups_from_the_v1_files(
    tmp_path: Path,
) -> None:
    import numpy as np

    sites = {
        f"{k}_{b}": np.array(v, dtype=t)
        for b in ("GRCh38", "GRCh37", "CHM13")
        for k, v, t in (("chrom", [1, 1, 2], np.uint8), ("pos", [10, 20, 30], np.int32))
    } | {"ref": np.array([b"A", b"C", b"G"]), "alt": np.array([b"G", b"T", b"A"])}
    base = tmp_path / "base.npz"
    base_sha = _npz(base, info=np.array("{}"), **sites)
    regions = [
        {"name": "West", "region": "AFR", "populations": {"YRI": 30}},
        {"name": "Isles", "region": "EUR", "populations": {"GBR": 10}},
        {"name": "East", "region": "AFR", "populations": {"LWK": 10}},
    ]
    p = np.array([[0, 65535, 65535], [65535, 0, 0], [32768, 32768, 0]], np.uint16)
    regions_file = tmp_path / "regions-v1.npz"
    regions_sha = _npz(
        regions_file,
        P=p,
        info=np.array(json.dumps({"base_sha256": base_sha, "regions": regions,
                                  "training_samples": 50,
                                  "admixed_not_sources": ["ASW"]})),
    )  # fmt: skip
    chip = np.array([[65535, 0, 65535], [0, 0, 0]], np.uint16)
    painting_v1 = tmp_path / "painting-v1.npz"
    _npz(
        painting_v1,
        P=chip,
        info=np.array(json.dumps({"regions_sha256": regions_sha, "source": "gnomAD",
                                  "sites_from": "chips", "training_samples": 49,
                                  "lifted": {}, "temper": 0.25})),
        **{k: v[:2] for k, v in sites.items()},
    )  # fmt: skip
    work = tmp_path / "work"
    work.mkdir()
    result = _run_build(
        "painting-continental",
        "--work",
        str(work),
        "--base",
        str(base),
        "--regions-file",
        str(regions_file),
        "--painting-v1",
        str(painting_v1),
    )
    assert result.returncode == 0, result.stderr
    with np.load(work / "wgsextract-ancestry-painting-hgdp1kg-v2.npz") as data:
        info = json.loads(str(data["info"]))
        base_p = data["P_base"] / 65535
        chip_p = data["P"] / 65535
        assert list(data["pos_GRCh38"]) == [10, 20]
    # AFR is 3:1 West:East by training samples; EUR is Isles alone.
    assert [g["name"] for g in info["groups"]] == ["Sub-Saharan African", "European"]
    assert info["groups"][0]["regions"] == {"West": 30, "East": 10}
    assert np.allclose(base_p[:, 0], [0.25, 0.75, 0.375], atol=1e-4)
    assert np.allclose(base_p[:, 1], [1.0, 0.0, 0.5], atol=1e-4)
    assert np.allclose(chip_p, [[1.0, 0.0], [0.0, 0.0]], atol=1e-4)
    assert info["base_sha256"] == base_sha
    assert info["temper"] == 0.25

    # A chip file built for another regions file is refused.
    _npz(painting_v1, P=chip, info=np.array(json.dumps({"regions_sha256": "x"})),
         **{k: v[:2] for k, v in sites.items()})  # fmt: skip
    refused = _run_build(
        "painting-continental",
        "--work",
        str(work),
        "--base",
        str(base),
        "--regions-file",
        str(regions_file),
        "--painting-v1",
        str(painting_v1),
    )
    assert refused.returncode != 0
    assert "wasn't built for regions-v1.npz" in refused.stderr


def test_aadr_eligible_skips_a_row_missing_only_the_last_column(tmp_path: Path) -> None:
    from scripts.ancestry_reference import aadr

    header = [
        "Genetic ID", "Individual ID", "Publication abbreviation", "Group ID",
        "Family relations", "Data type", "Date mean in BP",
    ]  # fmt: skip
    study = aadr.REICH_CC0[0]
    whole = ["S1", "I1", study, "Somali", "n/a", aadr.DATA_TYPE, "0"]
    truncated = ["S2", "I2", study, "Somali", "n/a", aadr.DATA_TYPE]
    anno = tmp_path / "panel.anno"
    anno.write_text(
        "".join("\t".join(row) + "\n" for row in (header, whole, truncated)),
        encoding="utf-8",
    )
    sgdp = tmp_path / "sgdp.tsv"
    sgdp.write_text("header\n", encoding="latin-1")

    kept, _ = aadr.eligible(anno, sgdp)

    assert kept == {"Somali": ["S1"]}


def test_bucket_listing_gives_up_on_a_stalled_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.ancestry_reference import build

    def stalled(url: str, timeout: float | None = None) -> io.BytesIO:
        assert timeout, "the listing request would wait forever"
        raise TimeoutError("timed out")

    monkeypatch.setattr(build.urllib.request, "urlopen", stalled)
    with pytest.raises(TimeoutError):
        build._list("prefix/")


@pytest.mark.parametrize(
    "leftover", ["P", "Q", "short-Q", "complete", "nonnumeric-P", "nonfinite-Q"]
)
def test_train_reruns_a_partly_restored_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leftover: str
) -> None:
    from scripts.ancestry_reference import build

    sets, out = tmp_path / "sets", tmp_path / "adamixture" / "train"
    sets.mkdir()
    out.mkdir(parents=True)
    (sets / "train.bim").write_text("1 a 0 1 G A\n1 b 0 2 G A\n", encoding="utf-8")
    (sets / "train.fam").write_text("0 s0 0 0 0 0\n" * 3, encoding="utf-8")
    p_file, q_file = out / "train.7.P", out / "train.7.Q"
    row = " ".join(["0.1"] * 7) + "\n"
    if leftover != "Q":
        p_file.write_text(row * 2, encoding="utf-8")
    if leftover != "P":
        q_file.write_text(row * (1 if leftover == "short-Q" else 3), encoding="utf-8")
    if leftover == "nonnumeric-P":
        p_file.write_text("broken\n", encoding="utf-8")
    if leftover == "nonfinite-Q":
        q_file.write_text((" ".join(["nan"] * 7) + "\n") * 3, encoding="utf-8")
    fits: list[list[str]] = []

    def fit(argv: list[str], *, check: bool) -> None:
        fits.append(argv)
        p_file.write_text(row * 2, encoding="utf-8")
        q_file.write_text(row * 3, encoding="utf-8")

    monkeypatch.setattr(build.subprocess, "run", fit)
    build.train(tmp_path, [7], 1, ["train"])
    build.train(tmp_path, [7], 1, ["train"])

    assert len(fits) == (leftover != "complete")
    assert (out / "train.7.complete").is_file()


def test_dense_waits_for_view_when_query_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np

    from scripts.ancestry_reference import dense

    scripts = {
        "view": "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)",
        "query": "import sys; sys.stdin.buffer.read(1); sys.exit(3)",
    }
    popen = subprocess.Popen
    children: dict[str, subprocess.Popen[bytes]] = {}

    def start(argv: list[str], **options: Any) -> subprocess.Popen[bytes]:
        children[argv[1]] = popen([sys.executable, "-c", scripts[argv[1]]], **options)
        return children[argv[1]]

    monkeypatch.setattr(dense.subprocess, "Popen", start)
    try:
        with pytest.raises(SystemExit, match="bcftools failed"):
            dense.chromosome(
                tmp_path / "chr1.bcf", 1, np.array([1]), ["s0"], np.array([0, 0])
            )
        assert children["view"].returncode is not None
    finally:
        for child in children.values():
            child.kill()
            child.wait()


def test_regions_v2_counts_only_the_samples_in_the_genotype_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np

    from scripts.ancestry_reference import regions

    base = tmp_path / "base.npz"
    base_sha = _npz(
        base,
        chrom_GRCh38=np.array([1], dtype=np.uint8),
        pos_GRCh38=np.array([10], dtype=np.int32),
    )
    v1 = tmp_path / "v1.npz"
    old = {"name": "Old", "region": "AFR", "populations": {"YRI": 5}}
    _npz(
        v1,
        P=np.array([[1]], np.uint16),
        info=np.array(json.dumps({"base_sha256": base_sha, "regions": [old]})),
    )
    present = [f"S{i}" for i in range(regions.MIN_PER_REGION)]
    aadr = regions.aadr
    monkeypatch.setattr(
        aadr, "eligible", lambda *_: ({"Somali": [*present, "absent"]}, Counter())
    )
    monkeypatch.setattr(aadr, "read_snp", lambda _: ({}, 1))
    monkeypatch.setattr(
        aadr, "shared_sites", lambda *_: (np.array([0]), np.array([0]), np.array([1]))
    )
    monkeypatch.setattr(aadr, "read_ind", lambda _: present)
    monkeypatch.setattr(
        aadr,
        "read_geno",
        lambda _, __, picked, *___: np.ones((len(picked), 1), np.int8),
    )
    monkeypatch.setattr(regions, "NEW_REGIONS", (("Horn", "AFR", ("Somali",)),))

    out = regions.build_regions_v2(base, v1, tmp_path, tmp_path / "sgdp", tmp_path)

    with np.load(out, allow_pickle=False) as data:
        info = json.loads(str(data["info"]))
    assert info["regions"][1]["populations"] == {"Somali": len(present)}
    assert info["training_samples"] == 5 + len(present)


def test_painting_admixture_em_recovers_component_frequencies() -> None:
    import numpy as np

    from scripts.ancestry_reference.painting_admixture import estimate_p_em

    rng = np.random.default_rng(42)
    n_sites, n_samples, k = 120, 1200, 4
    true_p = rng.uniform(0.05, 0.95, size=(n_sites, k)).astype(np.float32)
    q = rng.dirichlet(np.full(k, 0.2), size=n_samples).astype(np.float32)
    mu = true_p @ q.T
    alt = rng.binomial(2, mu).astype(np.float32)
    ref = (2.0 - alt).astype(np.float32)
    # Introduce 5% missing genotypes.
    missing = rng.random((n_sites, n_samples)) < 0.05
    alt[missing] = 0.0
    ref[missing] = 0.0

    est = estimate_p_em(alt, ref, q)
    assert est.shape == (n_sites, k)
    assert np.all((est > 0.0) & (est < 1.0))
    assert float(np.mean(np.abs(est - true_p))) < 0.025
