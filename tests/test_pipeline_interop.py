"""Round trip from professional pipelines (#354): nf-core/sarek's joint-called
multi-sample VCF and DeepVariant gVCF become microarray kits, and the results
reach MultiQC as custom content."""

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib
from tests.microarray_helpers import install_all_sites, kit_text, microarray_params
from tests.test_microarray_library import _library
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    cached_lazy_parser,
    fast_bgzip_index_text,
    run_cli_in_process,
)
from wgsextract_cli.cli import parser as cli_parser

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PARSING_CACHE = threading.local()


@pytest.fixture(autouse=True)
def _fast_interop_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)
    real_build = cli_parser.build_parser

    def _build_parser(*, lazy: bool = False):
        if lazy and not getattr(_PARSING_CACHE, "active", False):
            _PARSING_CACHE.active = True
            try:
                return cached_lazy_parser()
            finally:
                _PARSING_CACHE.active = False
        return real_build(lazy=lazy)

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)


HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID={contig},length=5000>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
    '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
    '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum block depth">\n'
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End of the block">\n'
    "##source=nf-core/sarek\n"
)


def _vcf(
    path: Path,
    samples: list[str],
    records: list[str],
    contig: str = "chr1",
    out: Path | None = None,
) -> str:
    columns = "\t".join(["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER"])
    prepared = []
    for record in records:
        parts = record.split("\t")
        if len(parts) != 9 + len(samples):
            raise ValueError("VCF fixture record does not match sample columns")
        parts[8] += ":DP"
        parts[9:] = [sample + ":30" for sample in parts[9:]]
        prepared.append("\t".join(parts) + "\n")
    text = (
        HEADER.format(contig=contig)
        + f"{columns}\tINFO\tFORMAT\t"
        + "\t".join(samples)
        + "\n"
        + "".join(prepared)
    )
    return fast_bgzip_index_text(out or Path(f"{path}.gz"), text)


def _run_main(*argv: str) -> subprocess.CompletedProcess[str]:
    code, stdout, stderr = run_cli_in_process(argv)
    return subprocess.CompletedProcess(["wgsextract", *argv], code, stdout, stderr)


def _run_subprocess(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "wgsextract_cli.main", *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _microarray_args(
    config: Path, vcf: str, fasta: Path, target: str, outdir: Path, *extra: str
) -> tuple[str, ...]:
    return (
        "--config",
        str(config),
        "microarray",
        "--formats",
        "23andme_v3",
        "--input",
        vcf,
        "--ref",
        str(fasta),
        "--ref-vcf-tab",
        target,
        "--outdir",
        str(outdir),
        *extra,
    )


def _microarray(
    config: Path, vcf: str, fasta: Path, target: str, outdir: Path, *extra: str
):
    return _run_main(*_microarray_args(config, vcf, fasta, target, outdir, *extra))


def _kit(path: Path) -> dict[str, str]:
    return {
        line.split("\t")[0]: line.split("\t")[3].strip()
        for line in kit_text(path).splitlines()
        if not line.startswith("#")
    }


@pytest.fixture(scope="module")
def _interop_library(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str]:
    root = tmp_path_factory.mktemp("interop-target")
    _, seq = _library(root)
    target = install_all_sites(str(root), "hg19", [str(root)])
    return root, seq, target


@pytest.fixture(scope="module")
def marker_target(_interop_library: tuple[Path, str, str]) -> str:
    return _interop_library[2]


@pytest.fixture
def library(
    tmp_path: Path,
    _interop_library: tuple[Path, str, str],
    marker_target: str,
) -> tuple[Path, Path, str, str]:
    template_root, seq, _ = _interop_library
    root = tmp_path / "reference"
    shutil.copytree(template_root, root)
    fasta = root / "genomes" / "hg19.fa"
    config = tmp_path / "config.toml"
    config.write_text(
        f'reference_library = "{root.as_posix()}"\n'
        + state_directory_setting(tmp_path),
        encoding="utf-8",
    )
    return config, fasta, seq, marker_target


def test_joint_vcf_needs_a_sample_and_exports_only_that_sample(tmp_path, library):
    config, fasta, _seq, target = library
    # Markers rs101/rs102/rs103 sit at chr1:1000/2000/3000 on reference A.
    joint = _vcf(
        tmp_path / "joint_germline.vcf",
        ["P1_N", "P2_N"],
        [
            "chr1\t1000\t.\tA\tC\t50\tPASS\t.\tGT:GQ\t1/1:40\t0/1:40",
            "chr1\t2000\t.\tA\tC,G\t50\tPASS\t.\tGT:GQ\t0/2:40\t1/1:40",
            "chr1\t3000\t.\tA\tT\t50\tPASS\t.\tGT:GQ\t0/1:40\t0/0:40",
        ],
    )
    outdir = tmp_path / "out"

    refused = _microarray(config, joint, fasta, target, outdir)
    assert refused.returncode != 0
    assert "choose one with --sample (P1_N, P2_N)" in refused.stderr
    missing = _microarray(config, joint, fasta, target, outdir, "--sample", "P3_N")
    assert missing.returncode != 0 and "P3_N" in missing.stderr

    # Real subprocess producer/consumer contract: fresh CLI interpreters export
    # the kit + manifest and feed it into MultiQC.
    done = _run_subprocess(
        *_microarray_args(config, joint, fasta, target, outdir, "--sample", "P2_N")
    )
    assert done.returncode == 0, done.stderr
    assert _kit(outdir / "joint_germline_P2_N_23andMe_V3.zip") == {
        "rs101": "AC",
        "rs102": "CC",
        "rs103": "AA",
    }
    assert not list(outdir.glob("Sample_*"))
    manifest = json.loads(
        (
            outdir / "manifests" / "joint_germline_P2_N_microarray.manifest.json"
        ).read_text(encoding="utf-8")
    )
    assert manifest["metrics"]["sample"] == "P2_N"

    # ... and the kit's summary reaches MultiQC under the sample's name.
    mqc = _run_subprocess(
        "--config",
        str(config),
        "qc",
        "multiqc-metrics",
        "--input",
        str(outdir),
    )
    assert mqc.returncode == 0, mqc.stderr
    rows = json.loads(
        (outdir / "wgsextract_microarray_mqc.json").read_text(encoding="utf-8")
    )
    assert rows["data"]["P2_N"]["autosomal_called"] > 0


@pytest.mark.parametrize("name", ["kit.vcf.bgz", "KIT.VCF.GZ"])
def test_issue_1243_bgz_and_upper_case_vcf_inputs_are_vcfs(tmp_path, library, name):
    # gnomAD-style .vcf.bgz and upper-case names were taken for alignments.
    config, fasta, _seq, target = library
    stem = name.split(".")[0]
    vcf = _vcf(
        tmp_path / f"{stem}.vcf",
        ["S"],
        [
            "chr1\t1000\t.\tA\tC\t50\tPASS\t.\tGT:GQ\t1/1:40",
            "chr1\t2000\t.\tA\tG\t50\tPASS\t.\tGT:GQ\t0/1:40",
            "chr1\t3000\t.\tA\tT\t50\tPASS\t.\tGT:GQ\t0/0:40",
        ],
        out=tmp_path / name,
    )
    outdir = tmp_path / "out"
    done = _microarray(config, vcf, fasta, target, outdir)
    assert done.returncode == 0, done.stderr
    assert _kit(outdir / f"{stem}_23andMe_V3.zip") == {
        "rs101": "CC",
        "rs102": "AG",
        "rs103": "AA",
    }


@pytest.mark.parametrize(
    ("contig", "block", "end"),
    [("chr1", "<*>", 1999), ("1", ".", 2000)],
    ids=["deepvariant", "dragen-no-chr"],
)
@pytest.mark.parametrize("with_minimum", [False, True])
def test_issue_1044_reference_blocks_need_minimum_and_gaps_are_no_calls(
    tmp_path, library, contig, block, end, with_minimum
):
    config, fasta, seq, target = library
    # rs101 in a 0/0 block, rs102 a variant, rs103 in a ./. block (no
    # coverage). DRAGEN genome VCFs write blocks with ALT "." and, like
    # GRCh37 pipelines, may name contigs without "chr" unlike the FASTA. Its
    # blocks can also overlap the next record, which then outranks the block.
    fields = "GT:GQ:MIN_DP" if with_minimum else "GT:GQ"
    reference = "0/0:50:30" if with_minimum else "0/0:50"
    gvcf = _vcf(
        tmp_path / "P1_N.deepvariant.g.vcf",
        ["P1_N"],
        [
            f"{contig}\t1\t.\t{seq[0]}\t{block}\t0\t.\tEND={end}\t{fields}\t{reference}",
            f"{contig}\t2000\t.\tA\tC,<*>\t40\tPASS\t.\tGT:GQ\t1/1:40",
            f"{contig}\t2001\t.\t{seq[2000]}\t{block}\t0\t.\tEND=2500\t{fields}\t{reference}",
            f"{contig}\t2501\t.\t{seq[2500]}\t{block}\t0\t.\tEND=3500\tGT:GQ\t./.:0",
        ],
        contig=contig,
    )
    outdir = tmp_path / "out"
    done = _microarray(config, gvcf, fasta, target, outdir)
    assert done.returncode == 0, done.stderr
    # Named like the input, so the gVCF's kit can't replace its VCF's.
    assert _kit(outdir / "P1_N.deepvariant.g_23andMe_V3.zip") == {
        "rs101": "AA" if with_minimum else "--",
        "rs102": "CC",
        "rs103": "--",
    }


@pytest.mark.parametrize(
    ("cli", "configured", "expected"),
    [
        (None, {}, False),
        (None, {"microarray_assume_hom_ref": True}, None),
        (True, {}, True),
    ],
    ids=["gvcf-default", "config-kept", "cli-kept"],
)
def test_gvcf_no_call_default_yields_to_cli_and_config(
    tmp_path, monkeypatch, cli, configured, expected
):

    from wgsextract_cli.commands import microarray
    from wgsextract_cli.core.config import settings

    gvcf = _vcf(
        tmp_path / "S.g.vcf",
        ["S"],
        ["chr1\t1\t.\tA\t<*>\t0\t.\tEND=10\tGT:GQ\t0/0:50"],
    )
    monkeypatch.setattr(microarray, "settings", {**settings, **configured})
    args = microarray_params(input=gvcf, sample=None, assume_hom_ref=cli)
    sample, gvcf_input, params = microarray._vcf_input_layout(args)
    assert (sample, gvcf_input) == (None, True)
    # None leaves quality_policy to read the configured value.
    assert params.assume_hom_ref is expected
