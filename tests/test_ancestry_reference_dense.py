"""The dense chip painting reference's build steps (scripts/ancestry_reference/dense.py)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "scripts/ancestry_reference/build.py"
sys.path.insert(0, str(ROOT))

from scripts.ancestry_reference import dense  # noqa: E402
from scripts.ancestry_reference.regions import ADMIXED, REGIONS  # noqa: E402

needs_bcftools = pytest.mark.skipif(
    shutil.which("bcftools") is None or shutil.which("samtools") is None,
    reason="The dense steps need bcftools and samtools on PATH",
)


def _object(name: str, size: int = 1) -> dict[str, object]:
    return {"name": dense.PHASED + name, "size": size, "md5": None}


def test_select_phased_pairs_each_chromosome_with_its_index() -> None:
    objects = [
        _object("hgdp1kg.chr2.bcf"), _object("hgdp1kg.chr2.bcf.csi"),
        _object("hgdp1kg.chr22.bcf"), _object("hgdp1kg.chr22.bcf.csi"),
        _object("hgdp1kg.chrX.bcf"), _object("README.txt"),
    ]  # fmt: skip
    files = dense.select_phased(objects, [2, 22])
    assert [o["name"].rsplit("/", 1)[-1] for o in files[2]] == [
        "hgdp1kg.chr2.bcf",
        "hgdp1kg.chr2.bcf.csi",
    ]
    assert files[22][0]["name"].endswith("chr22.bcf")


@pytest.mark.parametrize(
    ("names", "problem"),
    [
        (["a.chr22.bcf"], "chr22"),
        (["a.chr22.bcf", "a.chr22.bcf.csi", "b.chr22.bcf"], "b.chr22.bcf"),
        (["a.chr2.bcf", "a.chr2.bcf.csi"], "chr22: no BCF"),
    ],
)
def test_select_phased_refuses_missing_or_ambiguous_files(
    names: list[str], problem: str
) -> None:
    with pytest.raises(SystemExit, match=problem):
        dense.select_phased([_object(n) for n in names], [22])


class _Dropped(io.BytesIO):
    """A response whose connection resets after its bytes."""

    def read(self, n: int | None = -1) -> bytes:
        data = super().read(n)
        if not data:
            raise OSError("connection reset")
        return data


class _Server:
    """Serves ``body`` from a byte offset; the first response stops at ``cut``."""

    def __init__(
        self, body: bytes, cut: int | None = None, *, ignore_range: bool = False
    ) -> None:
        self.body, self.cut, self.ignore_range = body, cut, ignore_range
        self.starts: list[int] = []

    def __call__(self, url: str, start: int) -> io.BytesIO:
        self.starts.append(start)
        if start and self.ignore_range:
            self.ignore_range = False
            raise dense.RangeIgnored("200 for a range request")
        if self.cut is not None:
            cut, self.cut = self.cut, None
            return _Dropped(self.body[start:cut])
        return io.BytesIO(self.body[start:])


def _md5(body: bytes) -> str:
    return base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode()


def test_download_resumes_after_a_dropped_connection(tmp_path: Path) -> None:
    body = bytes(range(256)) * 40
    server = _Server(body, cut=1000)
    dest = tmp_path / "x.bcf"
    dense.download(
        "u", len(body), _md5(body), dest, opener=server, sleep=lambda _: None
    )
    assert dest.read_bytes() == body
    assert server.starts == [0, 1000]
    assert [p.name for p in tmp_path.iterdir()] == ["x.bcf"]


def test_download_resumes_a_partial_file_from_an_earlier_run(tmp_path: Path) -> None:
    body = b"abcdefghij" * 10
    (tmp_path / "x.bcf.7.partial").write_bytes(body[:37])
    server = _Server(body)
    dense.download(
        "u", len(body), _md5(body), tmp_path / "x.bcf", opener=server, generation="7"
    )
    assert server.starts == [37]
    assert (tmp_path / "x.bcf").read_bytes() == body


def test_download_never_resumes_another_generation(tmp_path: Path) -> None:
    body = b"abcdefghij" * 10
    (tmp_path / "x.bcf.6.partial").write_bytes(b"old object bytes")
    server = _Server(body)
    dense.download(
        "u", len(body), _md5(body), tmp_path / "x.bcf", opener=server, generation="7"
    )
    assert server.starts == [0]
    assert [p.name for p in tmp_path.iterdir()] == ["x.bcf"]


@pytest.mark.parametrize("partial", [b"x" * 37, b"y" * 500])
def test_download_starts_over_when_it_cannot_resume(
    tmp_path: Path, partial: bytes
) -> None:
    """A server that ignores Range, or a partial file longer than the object,
    restarts the download instead of failing this run and every later one."""
    body = b"abcdefghij" * 10
    (tmp_path / "x.bcf.0.partial").write_bytes(partial)
    server = _Server(body, ignore_range=True)
    dense.download("u", len(body), _md5(body), tmp_path / "x.bcf", opener=server)
    assert server.starts[-1] == 0
    assert (tmp_path / "x.bcf").read_bytes() == body


def test_download_without_an_md5_checks_the_size(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = b"abcdefghij"
    dense.download("u", len(body), None, tmp_path / "x", opener=_Server(body))
    assert (tmp_path / "x").read_bytes() == body
    assert "has no MD5" in capsys.readouterr().out
    with pytest.raises(RuntimeError, match="got 10 bytes, not 11"):
        dense.download("u", 11, None, tmp_path / "y", opener=_Server(body))


def test_download_deletes_a_file_that_fails_its_md5(tmp_path: Path) -> None:
    body = b"abcdefghij"
    with pytest.raises(RuntimeError, match="MD5 mismatch"):
        dense.download(
            "u", len(body), _md5(b"other"), tmp_path / "x", opener=_Server(body)
        )
    assert not list(tmp_path.iterdir())


def test_chip_sites_keeps_sorted_unique_autosomal_positions(tmp_path: Path) -> None:
    target = tmp_path / "All_SNPs_GRCh38_ref.tab.gz"
    with gzip.open(target, "wt", encoding="utf-8") as f:
        f.write("##version\n#CHROM\tPOS\tID\n")
        f.write("chr22\t300\trs3\n22\t100\trs1\n22\t100\trs1b\n1\t5\t.\n")
        f.write("X\t9\t.\nMT\t7\t.\nchr23\t1\t.\n")
    sites = dense.chip_sites(target)
    assert sorted(sites) == [1, 22]
    assert sites[22].tolist() == [100, 300]


# --- dense and package-dense end to end ------------------------------------------

# Every region's first population trains with one sample; an admixed sample
# trains nothing; two 1000 Genomes samples are held out.
TRAIN = [(f"t{j}", pops[0]) for j, (_, _, pops) in enumerate(REGIONS)] + [
    ("adm", ADMIXED[0])
]
HOLDOUT = [("h1", "GBR"), ("h2", "GBR")]
SAMPLES = [s for s, _ in TRAIN + HOLDOUT]


def _gts(default: str, **calls: str) -> str:
    return "\t".join(calls.get(s, default) for s in SAMPLES)


# (pos, ref, alt, genotypes): the expected outcome is in each comment.
RECORDS = [
    (100, "A", "G", _gts("0|0", t0="1|1", h1="1|0")),  # kept: MAF 2/74
    (200, "C", "T", _gts("0|0")),  # dropped: monomorphic
    (300, "G", "A", _gts("0|1")),  # dropped: split multi-allelic
    (300, "G", "C", _gts("0|0")),
    (400, "AT", "A", _gts("0|1")),  # dropped: not an SNV
    (500, "T", "C", _gts("0|1")),  # dropped: not a chip site
    (600, "A", "C", _gts("0|1", h2="1|1")),  # kept: every training sample het
    (700, "G", "A", _gts("0|1")),  # dropped: shares its position with an indel
    (700, "GT", "G", _gts("0|0")),
]


def _work(tmp_path: Path) -> tuple[Path, Path]:
    work = tmp_path / "work"
    for sub in ("data", "sets", "phased", "chains"):
        (work / sub).mkdir(parents=True)
    (work / "data/gnomad_meta_v1.tsv").write_text(
        "s\thgdp_tgp_meta.Population\n"
        + "".join(f"{s}\t{p}\n" for s, p in TRAIN + HOLDOUT),
        encoding="utf-8",
    )
    # Held out in the reverse of the BCF's sample order: haplotypes must
    # follow this list, not the header.
    for name, rows in (("train", TRAIN), ("holdout", HOLDOUT[::-1])):
        (work / "sets" / f"{name}.txt").write_text(
            "".join(f"0\t{s}\n" for s, _ in rows), encoding="utf-8"
        )
    vcf = tmp_path / "chr22.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr22,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(SAMPLES) + "\n"
        + "".join(f"chr22\t{p}\t.\t{r}\t{a}\t.\tPASS\t.\tGT\t{g}\n" for p, r, a, g in RECORDS),
        encoding="utf-8",
    )  # fmt: skip
    bcf = work / "phased" / "hgdp1kg.chr22.bcf"
    subprocess.run(["bcftools", "view", "-Ob", "-o", str(bcf), str(vcf)], check=True)
    subprocess.run(["bcftools", "index", str(bcf)], check=True)
    target = tmp_path / "All_SNPs_GRCh38_ref.tab.gz"
    with gzip.open(target, "wt", encoding="utf-8") as f:
        f.write("#CHROM\tPOS\tID\n")
        f.write("".join(f"chr22\t{p}\t.\n" for p in (100, 200, 300, 400, 600, 700)))
        f.write("chr1\t50\t.\nchrX\t60\t.\n")
    return work, target


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BUILD), *args],
        text=True, encoding="utf-8", capture_output=True, timeout=120,
    )  # fmt: skip


@needs_bcftools
def test_dense_step_counts_regions_and_keeps_held_out_haplotypes(
    tmp_path: Path,
) -> None:
    import numpy as np

    work, target = _work(tmp_path)
    result = _run(
        "dense", "--work", str(work), "--chip-sites", str(target), "--chrom", "22"
    )
    assert result.returncode == 0, result.stderr
    summary = json.loads((work / "dense/summary.json").read_text(encoding="utf-8"))
    assert summary["training_samples"] == len(REGIONS)
    assert summary["holdout_samples"] == 2
    assert summary["chromosomes"]["22"] == {
        "chip_sites": 6, "snv_records": 6, "multiallelic_dropped": 3, "kept": 2,
    }  # fmt: skip
    with np.load(work / "dense/chr22.npz", allow_pickle=False) as data:
        assert data["pos"].tolist() == [100, 600]
        assert data["ac"].shape == (2, len(REGIONS))
        assert data["ac"][0].tolist() == [2] + [0] * (len(REGIONS) - 1)
        assert data["an"].tolist() == [[2] * len(REGIONS)] * 2
        assert data["ac"][1].tolist() == [1] * len(REGIONS)
        assert data["holdout_samples"].tolist() == ["h2", "h1"]
        assert data["holdout_haplotypes"].tolist() == [[0, 0, 1, 0], [1, 1, 0, 1]]


@needs_bcftools
def test_package_dense_pins_the_regions_file_and_lifts_the_sites(
    tmp_path: Path,
) -> None:
    import numpy as np

    work, target = _work(tmp_path)
    assert _run("dense", "--work", str(work), "--chip-sites", str(target),
                "--chrom", "22").returncode == 0  # fmt: skip
    sequence = ["C"] * 700
    sequence[99] = sequence[599] = "A"
    entries = ["[ancestry_reference.fasta]"]
    for build in ("GRCh38", "GRCh37", "CHM13"):
        fasta = tmp_path / f"{build}.fa"
        fasta.write_text(f">chr22\n{''.join(sequence)}\n", encoding="utf-8")
        subprocess.run(["samtools", "faidx", str(fasta)], check=True)
        entries.append(f'{build} = "{fasta.name}"')
    config = tmp_path / "config.toml"
    config.write_text("\n".join(entries), encoding="utf-8")
    for chain in ("hg38ToHg19.over.chain.gz", "hg38ToHs1.over.chain.gz"):
        with gzip.open(work / "chains" / chain, "wt", encoding="utf-8") as f:
            f.write("chain 1 chr22 700 + 0 700 chr22 700 + 0 700 1\n700\n")
    regions = tmp_path / "regions.npz"
    info = {"base_sha256": "b" * 64, "regions": [{"name": n} for n, _, _ in REGIONS]}
    np.savez(regions, P=np.zeros((1, len(REGIONS)), np.uint16),
             info=np.array(json.dumps(info)))  # fmt: skip

    result = _run("package-dense", "--work", str(work), "--regions", str(regions),
                  "--config", str(config), "--chrom", "22")  # fmt: skip
    assert result.returncode == 0, result.stderr
    with np.load(work / dense.NAME, allow_pickle=False) as data:
        packaged = json.loads(str(data["info"]))
        p = data["P"].astype(float) / 65535
        assert data["pos_GRCh38"].tolist() == [100, 600]
        assert data["pos_CHM13"].tolist() == [100, 600]
    assert (
        packaged["regions_sha256"] == hashlib.sha256(regions.read_bytes()).hexdigest()
    )
    assert packaged["base_sha256"] == "b" * 64
    assert packaged["chromosomes"] == [22]
    assert packaged["lifted"] == {"GRCh37": 2, "CHM13": 2}
    assert packaged["inputs"]["chip_target"] == target.name
    assert (
        packaged["inputs"]["chip_target_sha256"]
        == hashlib.sha256(target.read_bytes()).hexdigest()
    )
    # Half a pseudo-allele each way, as the regions step: (alt + 0.5) / (called + 1).
    assert p[0, 0] == pytest.approx(2.5 / 3, abs=1e-4)
    assert p[0, 1] == pytest.approx(0.5 / 3, abs=1e-4)
    assert p[1].tolist() == pytest.approx([0.5] * len(REGIONS), abs=1e-4)


@needs_bcftools
def test_package_dense_refuses_a_regions_file_with_other_regions(
    tmp_path: Path,
) -> None:
    import numpy as np

    work, target = _work(tmp_path)
    assert _run("dense", "--work", str(work), "--chip-sites", str(target),
                "--chrom", "22").returncode == 0  # fmt: skip
    config = tmp_path / "config.toml"
    entries = ["[ancestry_reference.fasta]"]
    for build in ("GRCh38", "GRCh37", "CHM13"):
        (tmp_path / f"{build}.fa").write_text(">chr22\nA\n", encoding="utf-8")
        subprocess.run(["samtools", "faidx", str(tmp_path / f"{build}.fa")], check=True)
        entries.append(f'{build} = "{build}.fa"')
    config.write_text("\n".join(entries), encoding="utf-8")
    regions = tmp_path / "regions.npz"
    np.savez(regions, info=np.array(json.dumps({"regions": [{"name": "Elsewhere"}]})))
    result = _run("package-dense", "--work", str(work), "--regions", str(regions),
                  "--config", str(config), "--chrom", "22")  # fmt: skip
    assert result.returncode != 0
    assert "holds other regions than regions.py" in result.stderr


def test_dense_steps_report_missing_inputs(tmp_path: Path) -> None:
    result = _run("dense", "--work", str(tmp_path))
    assert result.returncode == 2
    assert "dense requires --chip-sites" in result.stderr
    result = _run("package-dense", "--work", str(tmp_path))
    assert result.returncode == 2
    assert "package-dense requires --regions" in result.stderr
    result = _run("dense", "--work", str(tmp_path), "--chrom", "23")
    assert result.returncode == 2
    assert "--chrom takes autosomes" in result.stderr


@needs_bcftools
def test_package_dense_refuses_chromosomes_built_from_other_inputs(
    tmp_path: Path,
) -> None:
    """A chromosome left over from a run with another chip target or sample
    split must not be packaged under this run's identity."""
    import numpy as np

    work, target = _work(tmp_path)
    assert _run("dense", "--work", str(work), "--chip-sites", str(target),
                "--chrom", "22").returncode == 0  # fmt: skip
    with np.load(work / "dense/chr22.npz", allow_pickle=False) as data:
        arrays = {name: data[name] for name in data.files}
    identity = json.loads(str(arrays["identity"]))
    arrays["identity"] = np.array(
        json.dumps({**identity, "chip_target_sha256": "0" * 64})
    )
    np.savez(work / "dense/chr21.npz", **arrays)
    config = tmp_path / "config.toml"
    entries = ["[ancestry_reference.fasta]"]
    for build in ("GRCh38", "GRCh37", "CHM13"):
        (tmp_path / f"{build}.fa").write_text(">chr22\nA\n", encoding="utf-8")
        subprocess.run(["samtools", "faidx", str(tmp_path / f"{build}.fa")], check=True)
        entries.append(f'{build} = "{build}.fa"')
    config.write_text("\n".join(entries), encoding="utf-8")
    regions = tmp_path / "regions.npz"
    info = {"regions": [{"name": n} for n, _, _ in REGIONS]}
    np.savez(regions, info=np.array(json.dumps(info)))
    result = _run("package-dense", "--work", str(work), "--regions", str(regions),
                  "--config", str(config), "--chrom", "21", "22")  # fmt: skip
    assert result.returncode != 0
    assert "chr22.npz was built from other inputs" in result.stderr
