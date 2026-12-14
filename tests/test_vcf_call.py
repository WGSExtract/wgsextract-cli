"""``call all``: several variant types in one run, optionally merged."""

import gzip
import json
import os
import random
import shutil
import sys
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_htslib,
    sam_to_bam,
    snp_sample,
    write_fasta,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    cached_eager_parser,
    cached_lazy_parser,
    fast_bgzip_index_text,
    read_vcf_gt,
    read_vcf_rows,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vcf_pipeline_helpers import (
    run_cli_in_process as run_cli,
)
from wgsextract_cli.commands.vcf.merge import merge_vcfs
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_vcf_call_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)
    from wgsextract_cli.cli import parser as cli_parser

    real_build_parser = cli_parser.build_parser

    def _cached_build_parser(*, lazy: bool = False):
        monkeypatch.setattr(cli_parser, "build_parser", real_build_parser)
        try:
            return cached_lazy_parser() if lazy else cached_eager_parser()
        finally:
            monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)


_HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    "{info}"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
)


def _vcf(path: Path, sample: str, records: list[str], info: str = "") -> str:
    text = _HEADER.format(sample=sample, info=info) + "".join(records)
    return fast_bgzip_index_text(Path(f"{path}.gz"), text)


def _query(vcf: str, fmt: str) -> list[str]:
    if fmt == "%CHROM\n":
        return [row[0] for row in read_vcf_rows(vcf)]
    if fmt == "%POS\t%ALT[\t%GT]\n":
        return [
            "\t".join(
                [row[1], row[4], *(read_vcf_gt(row, i) for i in range(len(row) - 9))]
            )
            for row in read_vcf_rows(vcf)
        ]
    if fmt == "[%SAMPLE]\n":
        with gzip.open(vcf, "rt", encoding="utf-8") as stream:
            samples: list[str] = []
            count = 0
            for line in stream:
                if line.startswith("#CHROM\t"):
                    samples = line.rstrip("\r\n").split("\t")[9:]
                elif line and not line.startswith("#"):
                    count += 1
        return [sample for _ in range(count) for sample in samples]
    out = run_command(
        [get_tool_path("bcftools"), "query", "-f", fmt, vcf], capture_output=True
    )
    return out.stdout.splitlines()


@needs_htslib
@pytest.mark.parametrize(
    ("sample", "other"), [("HG002", "Sniffles"), (r"Sample \ name", "Other name ")]
)
def test_1865_merge_keeps_records_under_the_first_sample_even_with_spaces(
    tmp_path: Path, sample: str, other: str
) -> None:
    # Sniffles names its sample after the file, so an SV VCF's sample can
    # differ from the bcftools calls'; the merge must still be one sample.
    snps = _vcf(
        tmp_path / "snps.vcf",
        sample,
        ["chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
         "chr1\t500\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"],
    )  # fmt: skip
    sv = _vcf(
        tmp_path / "sv.vcf",
        other,
        ["chr1\t300\t.\tN\t<DEL>\t40\tPASS\tSVTYPE=DEL;END=400\tGT\t0/1\n"],
        info='##INFO=<ID=SVTYPE,Number=1,Type=String,Description="SV type">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n',
    )
    merged = str(tmp_path / "variants.vcf.gz")

    merge_vcfs([snps, sv], merged)

    assert _query(merged, "%POS\t%ALT[\t%GT]\n") == [
        "100\tG\t0/1",
        "300\t<DEL>\t0/1",
        "500\tT\t1/1",
    ]
    samples = run_command(
        [get_tool_path("bcftools"), "query", "-l", merged], capture_output=True
    )
    assert samples.stdout.splitlines() == [sample]
    assert Path(merged + ".tbi").exists()


def test_unknown_type_is_a_usage_error():
    rc, _stdout, stderr = run_cli(
        ["call", "all", "--input", "x.bam", "--types", "snp,snv"]
    )
    assert rc == 2
    assert "not snv" in stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Delly is refused on Windows")
def test_windows_refuses_sv_as_a_usage_error():
    rc, _stdout, stderr = run_cli(
        ["call", "all", "--input", "x.bam", "--types", "snp,sv"]
    )
    assert rc == 2
    assert "delly is not supported on Windows" in stderr


@pytest.fixture(scope="module")
def small_sample(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    work = tmp_path_factory.mktemp("vcf-call")
    rng = random.Random(7)
    refs = {chrom: "".join(rng.choices("ACGT", k=500)) for chrom in ("chr1", "chr2")}
    fasta = write_fasta(work / "ref.fa", refs)
    reads = [*(f"@SQ\tSN:{chrom}\tLN:500" for chrom in refs), "@RG\tID:s\tSM:sample"]
    for chrom, ref in refs.items():
        alt = ref[100].translate(str.maketrans("ACGT", "CGTA"))
        for i, start in enumerate(range(50, 90)):
            left = 150 - start
            seq = list(ref[start : start + 140])
            seq[100 - start] = alt
            seq[left:left] = "GTA"
            reads.append(
                f"{chrom}_{i}\t{16 if i % 2 else 0}\t{chrom}\t{start + 1}\t60\t"
                f"{left}M3I{140 - left}M\t*\t0\t0\t{''.join(seq)}\t"
                f"{'I' * len(seq)}\tRG:Z:s"
            )
    return sam_to_bam(reads, work / "sample.bam"), fasta


def _call(
    tmp_path: Path, sample: tuple[str, str | Path], *extra: str
) -> tuple[list[str], dict[str, Any]]:
    bam, fasta = sample
    rc, stdout, stderr = run_cli(
        [
            "call", "all",
            "--input", bam,
            "--ref", str(fasta),
            "--outdir", str(tmp_path),
            "--types", "snp,indel",
            "--ploidy", "2",
            "--threads", "2",
            "--json",
            *extra,
        ]
    )  # fmt: skip
    assert rc == 0, stderr
    document = json.loads(stdout)
    return [o["role"] for o in document["outputs"]], document


def _vcfs(folder):
    return sorted(p.name for p in folder.glob("*.vcf.gz"))


class _SharedPlainRecordsCache:
    """Share immutable plain-reference VCF records across tests and xdist workers."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._memory: dict[tuple[str, ...], list[list[str]]] = {}

    def _paths(self, key: tuple[str, ...]) -> tuple[Path, Path]:
        slug = "_".join(part.lstrip("-").replace("-", "_") for part in key)
        return self._root / f"{slug}.json", self._root / f"{slug}.lock"

    def get(self, key: tuple[str, ...]) -> list[list[str]] | None:
        if key in self._memory:
            return self._memory[key]
        target, _ = self._paths(key)
        if not target.is_file():
            return None
        try:
            rows: list[list[str]] = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        self._memory[key] = rows
        return rows

    def put(self, key: tuple[str, ...], rows: list[list[str]]) -> None:
        self._memory[key] = rows
        self._root.mkdir(parents=True, exist_ok=True)
        target, lock = self._paths(key)
        with build_lock(str(lock)):
            if target.is_file():
                return
            staged = target.with_suffix(f".{os.getpid()}.tmp")
            staged.write_text(json.dumps(rows), encoding="utf-8")
            staged.replace(target)


@pytest.fixture(scope="module")
def _plain_records_cache(
    tmp_path_factory: pytest.TempPathFactory,
) -> _SharedPlainRecordsCache:
    base = tmp_path_factory.getbasetemp()
    shared = (
        base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    ) / "vcf-call-plain-records"
    return _SharedPlainRecordsCache(shared)


def _read_vcf_records(path: Path) -> list[list[str]]:
    with gzip.open(path, "rt", encoding="utf-8") as vcf:
        return [line.split("\t") for line in vcf if not line.startswith("#")]


@needs_htslib
def test_merge_leaves_only_the_merged_vcf(tmp_path, small_sample, _plain_records_cache):
    roles, document = _call(tmp_path, small_sample, "--merge")
    assert roles == ["merged_variants"]
    assert _vcfs(tmp_path) == ["sample_snp.indel.vcf.gz"]
    assert (tmp_path / "sample_snp.indel.vcf.gz.tbi").exists()
    assert document["outputs"][0]["metrics"]["variants"] > 0
    assert set(_query(str(tmp_path / "sample_snp.indel.vcf.gz"), "%CHROM\n")) == {
        "chr1",
        "chr2",
    }
    _plain_records_cache.put(
        ("--merge",),
        _read_vcf_records(tmp_path / "sample_snp.indel.vcf.gz"),
    )


@needs_htslib
def test_gvcf_replaces_the_snp_and_indel_vcfs(
    tmp_path, small_sample, _plain_records_cache
):
    roles, _document = _call(tmp_path, small_sample, "--reference-evidence", "gvcf")
    assert roles == ["reference_evidence", "reference_evidence_index"]
    assert _vcfs(tmp_path) == ["sample_snp.indel.g.vcf.gz"]
    assert set(_query(str(tmp_path / "sample_snp.indel.g.vcf.gz"), "%CHROM\n")) == {
        "chr1",
        "chr2",
    }
    _plain_records_cache.put(
        ("--reference-evidence", "gvcf"),
        _read_vcf_records(tmp_path / "sample_snp.indel.g.vcf.gz"),
    )


@pytest.fixture(scope="module")
def _male_crams(tmp_path_factory: pytest.TempPathFactory):
    """Build each read-only chrX CRAM + reference once per module."""
    root = tmp_path_factory.mktemp("vcf-call-male-crams")
    cache: dict[str | None, Namespace] = {}

    def get(name: str | None) -> Namespace:
        if name not in cache:
            slot = root / ("unnamed" if name is None else "named")
            read_group = "@RG\tID:rg" if name is None else f"@RG\tID:rg\tSM:{name}"
            cache[name] = snp_sample(slot / "sample folder", read_group, contig="chrX")
        return cache[name]

    return get


def _male_cram(tmp_path: Path, _male_crams, name: str | None) -> Namespace:
    """Give each test its own writable sample workspace for ``sample set``."""
    base = _male_crams(name)
    workspace = tmp_path / "sample folder"
    workspace.mkdir(parents=True, exist_ok=True)
    src_cram = Path(base.cram)
    dst_cram = workspace / src_cram.name
    shutil.copyfile(src_cram, dst_cram)
    shutil.copyfile(f"{src_cram}.crai", f"{dst_cram}.crai")
    run_wgsextract(
        "sample", "set", "--input", str(dst_cram), "--sex", "Male",
        "--platform", "illumina",
    )  # fmt: skip
    return Namespace(cram=str(dst_cram), ref=base.ref, calls=base.calls)


@needs_htslib
@pytest.mark.parametrize("name", [None, "Sample name"])
def test_1865_gvcf_preserves_spaced_cram_sample_and_male_ploidy(
    tmp_path: Path, _male_crams, name: str | None
) -> None:
    sample = _male_cram(tmp_path, _male_crams, name)
    out = tmp_path / "gvcf output"

    roles, document = _call(
        out, (sample.cram, sample.ref),
        "--ploidy", "GRCh38", "--merge",
        "--reference-evidence=none", "--reference-evidence=gvcf",
    )  # fmt: skip

    assert roles == ["merged_variants"]
    vcf = Path(document["outputs"][0]["path"])
    assert vcf.with_suffix(".gz.tbi").is_file()
    assert document["metrics"]["effective_sex"] == "Male"
    assert set(_query(str(vcf), "[%SAMPLE]\n")) == {name or sample.cram}
    calls = _query(str(vcf), "%POS\t%ALT[\t%GT]\n")
    assert f"1000\t{sample.calls[0][3]}\t1" in calls


@needs_htslib
def test_1865_gvcf_keeps_custom_ploidy_intervals_for_spaced_sample(
    tmp_path: Path, _male_crams
) -> None:
    sample = _male_cram(tmp_path, _male_crams, "Sample name")
    table = tmp_path / "custom ploidy.txt"
    table.write_text("chrX 1 1300 M 1\nchrX 1 3000 F 1\n* * * * 2\n", encoding="utf-8")
    out = tmp_path / "gvcf output"

    run_wgsextract(
        "call", "small", "--input", sample.cram, "--ref", sample.ref, "--outdir", str(out),
        "--ploidy-file", str(table), "--reference-evidence=gvcf", "--threads", "1",
    )  # fmt: skip

    calls = _query(str(out / "s_snp.indel.g.vcf.gz"), "%POS\t%ALT[\t%GT]\n")
    assert f"1000\t{sample.calls[0][3]}\t1" in calls
    assert f"1550\t{sample.calls[1][3]}\t1/1" in calls


@pytest.fixture(scope="module")
def _masked_fasta(
    tmp_path_factory: pytest.TempPathFactory, small_sample: tuple[str, Path]
) -> Path:
    _, fasta = small_sample
    sequences = {
        name: seq[:90] + seq[90:170].lower() + seq[170:]
        for entry in fasta.read_text(encoding="utf-8").split(">")[1:]
        for name, seq in [entry.splitlines()]
    }
    return write_fasta(
        tmp_path_factory.mktemp("vcf-call-masked") / "masked.fa", sequences
    )


@needs_htslib
@pytest.mark.parametrize(
    ("flags", "filename"),
    [
        (["--merge"], "sample_snp.indel.vcf.gz"),
        (["--reference-evidence", "gvcf"], "sample_snp.indel.g.vcf.gz"),
    ],
)
def test_1630_and_1654_soft_masked_calls_keep_the_same_records(
    tmp_path, small_sample, _masked_fasta, _plain_records_cache, flags, filename
):
    bam, _ = small_sample

    key = tuple(flags)
    original = _plain_records_cache.get(key)
    if original is None:
        _call(tmp_path / "plain", small_sample, *flags)
        original = _read_vcf_records(tmp_path / "plain" / filename)
        _plain_records_cache.put(key, original)
    _call(tmp_path / "masked", (bam, _masked_fasta), *flags)

    assert any(
        len(alt) == len(fields[3]) + 3 and not alt.startswith("<")
        for fields in original
        for alt in fields[4].split(",")
    )
    assert _read_vcf_records(tmp_path / "masked" / filename) == original


@needs_htslib
def test_the_run_counts_every_type_it_called(tmp_path, small_sample):
    # PR 1060 review: each step overwrote the run's count with its own.
    _roles, document = _call(tmp_path, small_sample)
    per_type = {o["role"]: o["metrics"]["variants"] for o in document["outputs"]}
    assert per_type["snps"] > 0 and per_type["indels"] > 0
    assert document["metrics"]["variants"] == per_type["snps"] + per_type["indels"]


@needs_htslib
def test_merge_with_one_type_still_writes_the_merged_vcf(tmp_path, small_sample):
    # PR 1060 review: one part used to skip --merge silently.
    roles, _document = _call(tmp_path, small_sample, "--merge", "--types", "snp")
    assert roles == ["merged_variants"]
    assert _vcfs(tmp_path) == ["sample_snp.vcf.gz"]


_SV_INFO = (
    '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="SV type">\n'
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
)


def _two_callers(folder: Path) -> tuple[str, str]:
    """A caller's SNPs and another's SV call for one sample, which the SV
    caller (like Sniffles) names after its file."""
    snps = _vcf(
        folder / "snps.vcf",
        "HG002",
        ["chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
         "chr1\t500\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"],
    )  # fmt: skip
    sv = _vcf(
        folder / "sv.vcf",
        "sv",
        ["chr1\t300\t.\tN\t<DEL>\t40\tPASS\tSVTYPE=DEL;END=400\tGT\t0/1\n"],
        info=_SV_INFO,
    )
    return snps, sv


@pytest.fixture(scope="module")
def _two_callers_inputs(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    return _two_callers(tmp_path_factory.mktemp("vcf-call-two-callers"))


def _copy_vcf(source: str, dest_dir: Path) -> str:
    src = Path(source)
    dst = dest_dir / src.name
    shutil.copyfile(src, dst)
    shutil.copyfile(f"{src}.tbi", f"{dst}.tbi")
    return str(dst)


@needs_htslib
def test_vcf_merge_joins_callers_vcfs_under_the_first_sample(
    tmp_path, _two_callers_inputs
):
    snps = _copy_vcf(_two_callers_inputs[0], tmp_path)
    sv = _copy_vcf(_two_callers_inputs[1], tmp_path)
    rc, stdout, stderr = run_cli(
        ["vcf", "merge", "--vcf-input", snps, "--extra-vcf", sv, "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    output = next(o for o in document["outputs"] if o["role"] == "merged_variants")
    assert Path(output["path"]).name == "snps_merged.vcf.gz"
    assert _query(output["path"], "%POS\t%ALT[\t%GT]\n") == [
        "100\tG\t0/1",
        "300\t<DEL>\t0/1",
        "500\tT\t1/1",
    ]
    assert output["metrics"]["records"] == 3
    assert [w["code"] for w in document["warnings"]] == ["merge_sample_renamed"]
    # The inputs are left as they were.
    assert _query(sv, "[%SAMPLE]\n") == ["sv"]


@needs_htslib
@pytest.mark.parametrize(
    ("contig", "length", "message"),
    [
        ("chr1", 2000, "different reference builds"),
        # PR 1868 review: a build that spells chr1 as 1 is still compared.
        ("1", 2000, "different reference builds"),
        ("1", 1000, "reference's contig names"),
    ],
)
def test_vcf_merge_refuses_vcfs_called_on_different_builds(
    tmp_path, _two_callers_inputs, contig, length, message
):
    snps = _copy_vcf(_two_callers_inputs[0], tmp_path)
    other = fast_bgzip_index_text(
        tmp_path / "other.vcf.gz",
        _HEADER.replace("chr1,length=1000", f"{contig},length={length}").format(
            sample="HG002", info=""
        )
        + f"{contig}\t700\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\n",
    )
    rc, _, stderr = run_cli(["vcf", "merge", "--vcf-input", snps, "--extra-vcf", other])
    assert rc == 2
    assert message in stderr
    assert not list(tmp_path.rglob("*_merged.vcf.gz"))


@needs_htslib
def test_vcf_merge_refuses_an_output_that_is_an_extra_input(
    tmp_path, _two_callers_inputs
):
    # PR 1868 review: a hard link names the extra VCF another way.
    snps = _copy_vcf(_two_callers_inputs[0], tmp_path)
    sv = _copy_vcf(_two_callers_inputs[1], tmp_path)
    alias = tmp_path / "alias.vcf.gz"
    alias.hardlink_to(sv)
    before = Path(sv).read_bytes()
    rc, _, stderr = run_cli(
        ["vcf", "merge", "--vcf-input", snps, "--extra-vcf", sv]
        + ["--output", str(alias)]
    )
    assert rc != 0
    assert "would overwrite an input" in stderr
    assert Path(sv).read_bytes() == before


def test_vcf_call_names_an_sv_only_merge_after_its_caller():
    # PR 1868 review: each caller's merge in one folder keeps its own file.
    from wgsextract_cli.commands.call.all import _merged_name

    assert (
        _merged_name("sample.bam", ["snp", "indel"], False, ["delly"])
        == "sample_snp.indel.vcf.gz"
    )
    assert (
        _merged_name("sample.bam", ["snp", "indel", "cnv"], True, ["delly"])
        == "sample_snp.indel.cnv.g.vcf.gz"
    )
    assert _merged_name("sample.bam", ["sv"], False, ["delly"]) == "sample_sv.vcf.gz"
    assert (
        _merged_name("sample.bam", ["sv"], False, ["sniffles"])
        == "sample_sv.sniffles.vcf.gz"
    )


def test_vcf_merge_needs_a_second_vcf(tmp_path):
    lone = tmp_path / "lone.vcf.gz"
    lone.write_bytes(b"")
    rc, _, stderr = run_cli(["vcf", "merge", "--vcf-input", str(lone)])
    assert rc == 2
    assert "at least two VCFs" in stderr
