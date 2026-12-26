"""Focused regressions for vcf/, VEP and analyze command helpers."""

import argparse
import csv
import gzip
import json
import os
import random
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.htslib_helpers import needs_tools, write_fasta
from tests.http_server import serving
from tests.reference_fixture_helpers import reference_for_vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index as bgzip_index,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
    fast_tabix_tsv,
    query_vcf_colon_format,
    run_cli_in_process,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import UsageError, WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
needs_bcftools = needs_tools("bcftools", "bgzip", "tabix")


@pytest.fixture(scope="module")
def _commands_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("vcf-commands-xdg-cache")


@pytest.fixture(autouse=True)
def _share_commands_xdg_cache(
    monkeypatch: pytest.MonkeyPatch, _commands_xdg_cache: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_commands_xdg_cache))


def _write_vcf(
    path: Path, body: str, contig: str = "chr1", sample: str = "", header: str = ""
) -> str:
    """Write and index a tiny bgzipped VCF; body lines use '{c}' for the contig."""
    fmt = "\tFORMAT\t" + sample if sample else ""
    text = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID={contig},length=1000>\n"
        '##INFO=<ID=SpliceAI,Number=.,Type=String,Description="s">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        + header
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO{fmt}\n"
        + body.format(c=contig)
    )
    return fast_bgzip_index_text(path, text)


def _query(vcf: str, fmt: str = "%ID\n") -> list[str]:
    return query_vcf_colon_format(vcf, fmt)


# --- BSD sum (VEP cache checksums) ---------------------------------------------


def _slow_bsd_sum(data: bytes) -> tuple[int, int]:
    checksum = 0
    for byte in data:
        checksum = (checksum >> 1) + ((checksum & 1) << 15)
        checksum = (checksum + byte) & 0xFFFF
    return checksum, -(-len(data) // 1024)


@pytest.mark.parametrize("size", [0, 1, 1023, 1024, 1025, 70_001])
def test_bsd_sum_matches_reference(tmp_path, size):
    from wgsextract_cli.commands.data_resources import vep as vr

    data = random.Random(size).randbytes(size)
    path = tmp_path / "blob"
    path.write_bytes(data)
    expected = _slow_bsd_sum(data)

    with patch.object(vr, "_native_bsd_sum", return_value=None):
        assert vr.calculate_bsd_sum(str(path)) == expected
    native = vr._native_bsd_sum(str(path))
    if native is not None:
        assert native == expected
    if os.path.exists("/usr/bin/sum") and os.uname().sysname == "Darwin":
        out = subprocess.run(
            ["/usr/bin/sum", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.split()
        assert (int(out[0]), int(out[1])) == expected


def test_2952_bsd_sum_works_when_windows_arm64_refuses_the_system_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.data_resources import vep as vr
    from wgsextract_cli.core import windows_arm64

    for name in ("cksum", "sum"):
        for suffix in ("", ".exe"):
            tool = tmp_path / f"{name}{suffix}"
            tool.write_bytes(b"MZ not an ARM64 program")
            tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    data = random.Random(2952).randbytes(3000)
    path = tmp_path / "blob"
    path.write_bytes(data)
    assert vr.calculate_bsd_sum(str(path)) == _slow_bsd_sum(data)


def test_vep_checksums_parse_three_field_lines():
    from wgsextract_cli.commands.data_resources.vep import _expected_bsd_sum

    checksums = (
        "44494 27192563 homo_sapiens_merged_vep_115_GRCh38.tar.gz\n"
        "01402 24680623 homo_sapiens_vep_115_GRCh38.tar.gz\n"
    )
    assert _expected_bsd_sum(checksums, "homo_sapiens_vep_115_GRCh38.tar.gz") == (
        1402,
        24680623,
    )
    assert _expected_bsd_sum(checksums, "missing.tar.gz") is None


# --- VEP run / analyze ----------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/Users/sven/sample.vcf.gz", "snp-indel"),
        ("/data/svs/snps.vcf.gz", "snp-indel"),
        ("out/sv.vcf.gz", "sv"),
        ("out/sample_SVs.vcf", "sv"),
        ("out/pbsv.vcf.gz", "sv"),
        ("out/cnv.vcf.gz", "cnv"),
    ],
)
def test_vcf_type_detection_uses_basename_tokens(path, expected):
    from wgsextract_cli.core.vcf_input import detect_vcf_type

    assert detect_vcf_type(path) == expected


def test_vep_output_paths():
    from wgsextract_cli.commands.annotate.vep import vep_output_paths

    assert vep_output_paths("/x/clinvar_annotated.vcf.gz", "/o", "vcf") == (
        str(Path("/o", "clinvar_annotated_vep.vcf")),
        str(Path("/o", "clinvar_annotated_vep.vcf.gz")),
    )
    assert (
        vep_output_paths("/x/s.vcf", "/o", "tab") == (str(Path("/o", "s_vep.txt")),) * 2
    )


def test_vep_requires_input():
    with pytest.raises(UsageError, match="--input is required"):
        run_wgsextract("annotate", "vep")


@needs_bcftools
def test_discovery_spliceai_expression_matches_high_scores(tmp_path):
    from wgsextract_cli.commands.workflow._results import SPLICEAI_HIGH_EXPR

    vcf = _write_vcf(
        tmp_path / "s.vcf.gz",
        "{c}\t10\tlow\tA\tG\t.\tPASS\tSpliceAI=G|GENE|0.01|0.00|0.02|0.10|-3|5|0|12\n"
        "{c}\t20\thigh\tA\tG\t.\tPASS\tSpliceAI=G|GENE|0.00|0.85|0.00|0.00|-3|5|0|12\n"
        "{c}\t30\tone\tA\tG\t.\tPASS\tSpliceAI=G|GENE|0.00|0.00|1.00|0.00|-3|5|0|8\n"
        "{c}\t40\tnone\tA\tG\t.\tPASS\t.\n"
        "{c}\t50\tmulti\tA\tG,T\t.\tPASS\t"
        "SpliceAI=G|GENE|0.01|0.0|0.0|0.1|-3|5|0|1,T|GENE|0.90|0.0|0.0|0.1|-3|5|0|1\n",
    )
    out = tmp_path / "f.vcf.gz"
    subprocess.run(
        [get_tool_path("bcftools"), "filter", "-i", SPLICEAI_HIGH_EXPR, "-Oz"]
        + ["-o", str(out), vcf],
        check=True,
    )
    assert _query(str(out)) == ["high", "one", "multi"]


# --- annotate chain ---------------------------------------------------------


@pytest.mark.parametrize("keep_awake", [None, True, False])
def test_chain_uses_each_steps_known_output(tmp_path, monkeypatch, keep_awake):
    from wgsextract_cli.commands.annotate import chain
    from wgsextract_cli.core import config

    monkeypatch.setitem(config.settings, "keep_awake", True)

    input_vcf = tmp_path / "in.vcf.gz"
    input_vcf.write_bytes(b"")
    step_inputs = []

    def fake_run_command(cmd, **_kwargs):
        if keep_awake is not None:
            assert ("--keep-awake" if keep_awake else "--no-keep-awake") in cmd
        step_inputs.append(cmd[cmd.index("--input") + 1])
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        # clinvar writes the full annotation, then the (newer) pathogenic subset.
        (outdir / "clinvar_annotated.vcf.gz").write_text("annotated", encoding="utf-8")
        (outdir / "clinvar_pathogenic.vcf.gz").write_text("subset", encoding="utf-8")
        (outdir / "revel_annotated.vcf.gz").write_text("revel", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    class Lib:
        clinvar_vcf = revel_file = "present"
        fasta = "present"

        def __init__(self, *_a, **_k):
            pass

    args = argparse.Namespace(
        input=str(input_vcf),
        vcf_input=None,
        outdir=str(tmp_path / "out"),
        ref=None,
        annotations="clinvar,revel",
        keep_intermediates=False,
        keep_awake=keep_awake,
    )
    with (
        patch.object(chain, "verify_dependencies"),
        patch.object(chain, "get_tool_path", return_value="bcftools"),
        patch.object(chain, "ReferenceLibrary", Lib),
        patch("wgsextract_cli.core.child_command.run_command", fake_run_command),
    ):
        chain.cmd_chain_annotate(args)

    assert Path(step_inputs[1]).parts[-2:] == (
        "chain_step_1_clinvar",
        "clinvar_annotated.vcf.gz",
    )
    assert (tmp_path / "out" / "chain_annotated.vcf.gz").read_text(
        encoding="utf-8"
    ) == "revel"
    assert sorted(
        p.name for p in (tmp_path / "out").iterdir() if not p.name.startswith(".")
    ) == [
        "chain_annotate.steps.json",
        "chain_annotated.vcf.gz",
    ]


def test_chain_rejects_unknown_or_empty_annotations(tmp_path):
    from wgsextract_cli.commands.annotate import chain

    for annotations in (" , ", "clinvar,clinvr"):
        args = argparse.Namespace(
            input=str(tmp_path / "in.vcf.gz"),
            vcf_input=None,
            outdir=str(tmp_path),
            ref=None,
            annotations=annotations,
        )
        with (
            patch.object(chain, "verify_dependencies"),
            pytest.raises(WGSExtractError),
        ):
            chain.cmd_chain_annotate(args)


@pytest.mark.parametrize("scenario", ["all_skipped", "step_fails"])
def test_chain_fails_instead_of_copying_unannotated_input(tmp_path, scenario):
    from wgsextract_cli.commands.annotate import chain

    input_vcf = tmp_path / "in.vcf.gz"
    input_vcf.write_bytes(b"")

    class Lib:
        clinvar_vcf = None if scenario == "all_skipped" else "present"
        fasta = None

        def __init__(self, *_a, **_k):
            pass

    def failing_step(cmd, **_kwargs):
        raise subprocess.CalledProcessError(1, cmd, "", "boom")

    args = argparse.Namespace(
        input=str(input_vcf),
        vcf_input=None,
        outdir=str(tmp_path / "out"),
        ref=None,
        annotations="clinvar",
        keep_intermediates=False,
    )
    with (
        patch.object(chain, "verify_dependencies"),
        patch.object(chain, "get_tool_path", return_value="bcftools"),
        patch.object(chain, "ReferenceLibrary", Lib),
        patch("wgsextract_cli.core.child_command.run_command", failing_step),
        pytest.raises(WGSExtractError),
    ):
        chain.cmd_chain_annotate(args)

    assert not (tmp_path / "out" / "chain_annotated.vcf.gz").exists()


# --- vcf trio / filter ----------------------------------------------------------


@needs_bcftools
def test_trio_with_same_sample_name_and_mixed_contig_names(tmp_path):
    from wgsextract_cli.commands.vcf import filter_trio

    def trio_vcf(name: str, contig: str, gts: tuple[str, str, str]) -> str:
        body = "".join(
            f"{{c}}\t{pos}\ts{i}\tA\tG\t50\tPASS\t.\tGT:GQ\t{gt}:99\n"
            for i, (pos, gt) in enumerate(zip((10, 20, 30), gts, strict=True), 1)
        )
        return _write_vcf(
            tmp_path / name,
            body,
            contig,
            sample="S",
            header='##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n',
        )

    child = trio_vcf("child.vcf.gz", "chr1", ("0/1", "0/1", "1/1"))
    mom = trio_vcf("mom.vcf.gz", "1", ("0/0", "0/1", "0/1"))
    dad = trio_vcf("dad.vcf.gz", "chr1", ("0/0", "0/0", "0/1"))
    before = sorted(os.listdir(tmp_path))
    outdir = tmp_path / "out"
    args = argparse.Namespace(
        proband=child,
        vcf_input=None,
        mother=mom,
        father=dad,
        outdir=str(outdir),
        region=None,
        mode="all",
    )
    with patch.object(filter_trio, "verify_dependencies"):
        filter_trio.cmd_trio(args)

    assert _query(str(outdir / "trio_denovo.vcf.gz")) == ["s1"]
    assert _query(str(outdir / "trio_comphet.vcf.gz")) == ["s2"]
    assert _query(str(outdir / "trio_recessive.vcf.gz")) == ["s3"]
    assert sorted(os.listdir(tmp_path)) == before + ["out"]
    assert not [f for f in os.listdir(outdir) if f.startswith(".")]


def test_gaps_bed_parses_real_nbin_format(tmp_path):
    from wgsextract_cli.commands.vcf.filter_trio import write_gaps_bed

    ref = tmp_path / "hs38.fa.gz"
    (tmp_path / "hs38_nbin.csv").write_text(
        "#Processing Ref Model: hs38.fa.gz with >300bp of N runs\n"
        "#SN\tBinID\tStart\tSize\n"
        "chr1\t1\t0\t10,000\n"
        "chr1\t5\t2,702,781\t43,509\n",
        encoding="utf-8",
    )
    bed = tmp_path / "gaps.bed"
    assert write_gaps_bed(str(ref), str(bed))
    assert bed.read_text(encoding="utf-8").splitlines() == [
        "chr1\t0\t10000",
        "chr1\t2702781\t2746290",
    ]
    assert not write_gaps_bed(str(tmp_path / "other.fa"), str(bed))


@needs_bcftools
def test_filter_reads_the_vcf_input_not_the_alignment(tmp_path):
    body = "chrM\t10\tm\tA\tG\t50\tPASS\t.\nchr1\t10\tc\tA\tG\t50\tPASS\t.\n"
    vcf = _write_vcf(
        tmp_path / "s.vcf.gz", body, header="##contig=<ID=chrM,length=1000>\n"
    )
    out = tmp_path / "out"
    run_wgsextract("vcf", "filter", "--vcf-input", vcf,
                   "--input", str(tmp_path / "missing.cram"),
                   "--region", "chrM", "--outdir", str(out))  # fmt: skip
    assert _query(str(out / "filtered.vcf.gz")) == ["m"]


def _cli_json(capsys: pytest.CaptureFixture[str], *argv: str) -> dict:
    """The --json result of a full CLI run (dispatch included)."""
    del capsys
    _code, stdout, _stderr = run_cli_in_process([*argv, "--json"])
    return json.loads(stdout)


def _inputs(result: dict) -> list[tuple[str, str]]:
    return [(r["role"], Path(r["path"]).name) for r in result["inputs"]]


CLINVAR_HEADER = (
    '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="s">\n'
    '##INFO=<ID=CLNDN,Number=.,Type=String,Description="d">\n'
)


def _sample_and_other(tmp_path: Path) -> tuple[str, str]:
    """A sample's VCF and an unrelated one, each in its own folder."""
    (tmp_path / "sample").mkdir()
    (tmp_path / "other").mkdir()
    body = "{c}\t10\tv\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
    return (
        _write_vcf(tmp_path / "sample" / "sample.vcf.gz", body, sample="S"),
        _write_vcf(tmp_path / "other" / "other.vcf.gz", body, sample="O"),
    )


def _clinvar(tmp_path: Path, sample: str) -> tuple[str, ...]:
    """`annotate clinvar` options for a one-entry ClinVar file and the sample's
    reference (ClinVar matching needs --ref)."""
    clinvar = _write_vcf(
        tmp_path / "clinvar.vcf.gz",
        "{c}\t10\tc\tA\tG\t.\t.\tCLNSIG=Pathogenic;CLNDN=D\n",
        header=CLINVAR_HEADER,
    )
    ref = reference_for_vcf(tmp_path / "ref" / "ref.fa.gz", sample)
    return ("--clinvar-file", clinvar, "--ref", str(ref))


@needs_bcftools
@pytest.mark.parametrize(
    ("command", "status"),
    [
        (("annotate", "clinvar"), "ok"),
        (("vcf", "export"), "ok"),
        (("qc", "vcf"), "ok"),
        (("vcf", "filter", "--expr", "NOPE>1"), "failed"),
    ],
)
def test_manifest_lists_only_the_vcf_input_read(tmp_path, capsys, command, status):
    """Issue #900: given --input and --vcf-input, a vcf command reads only
    --vcf-input, but its manifest listed both, for failed runs too."""
    sample, other = _sample_and_other(tmp_path)
    out = tmp_path / "out"
    extra = _clinvar(tmp_path, sample) if command[1] == "clinvar" else ()
    result = _cli_json(capsys, *command, "--input", other, "--vcf-input", sample,
                       *extra, "--outdir", str(out))  # fmt: skip
    assert result["status"] == status
    assert _inputs(result) == [("vcf_input", "sample.vcf.gz")]
    if command[1] == "clinvar":
        saved = json.loads(
            (out / "manifests" / "clinvar_pathogenic.vcf.manifest.json").read_text(
                encoding="utf-8"
            )
        )
        assert _inputs(saved) == [("vcf_input", "sample.vcf.gz")]


@needs_bcftools
def test_report_of_another_sample_leaves_out_a_run_on_vcf_input(tmp_path, capsys):
    """Issue #900: the --input recorded beside --vcf-input pulled a run on one
    sample's VCF into another sample's report."""
    sample, other = _sample_and_other(tmp_path)
    results = tmp_path / "results"
    _cli_json(capsys, "annotate", "clinvar", "--input", other, "--vcf-input", sample,
              *_clinvar(tmp_path, sample), "--outdir", str(results))  # fmt: skip
    genes = tmp_path / "genes.tsv"
    genes.write_text("gene\nBRCA1\n", encoding="utf-8")

    def sources(vcf: str) -> list[str]:
        report = _cli_json(
            capsys,
            "report",
            "make",
            "--input",
            vcf,
            "--results",
            str(results),
            "--gene-list",
            str(genes),
        )
        return [name for role, name in _inputs(report) if role == "manifest"]

    assert sources(other) == []
    assert sources(sample) == ["clinvar_pathogenic.vcf.manifest.json"]


@needs_bcftools
def test_trio_proband_overrides_input_in_the_manifest(tmp_path, capsys):
    """Issue #900: --proband is the child's VCF read, not --input, also when
    the run fails before reading it."""
    body = "{c}\t10\tv\tA\tG\t50\tPASS\t.\tGT:GQ\t0/1:99\n"
    gq = '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="q">\n'
    child, mom, dad, other = (
        _write_vcf(tmp_path / f"{name}.vcf.gz", body, sample="S", header=gq)
        for name in ("child", "mom", "dad", "other")
    )
    result = _cli_json(capsys, "vcf", "trio", "--proband", child, "--mother", mom,
                       "--father", dad, "--input", other, "--mode", "denovo",
                       "--outdir", str(tmp_path / "out"))  # fmt: skip
    assert result["status"] == "ok", result["error"]
    assert _inputs(result) == [
        ("proband", "child.vcf.gz"), ("mother", "mom.vcf.gz"), ("father", "dad.vcf.gz")
    ]  # fmt: skip
    # A run that fails before reading the parents still names the child.
    failed = _cli_json(capsys, "vcf", "trio", "--proband", child, "--mother", mom,
                       "--input", other, "--outdir", str(tmp_path / "out"))  # fmt: skip
    assert failed["status"] == "failed"
    assert _inputs(failed) == [("proband", "child.vcf.gz")]


@needs_bcftools
def test_trio_on_a_vcf_only_genome_is_the_genomes_report_vcf(tmp_path, capsys):
    """Issue #900 review: a --genome trio records the child as its proband, and
    the genome's report still names that VCF as the sample's."""
    body = "{c}\t10\tv\tA\tG\t50\tPASS\t.\tGT:GQ\t0/1:99\n"
    gq = '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="q">\n'
    genome = tmp_path / "genomes" / "child"
    genome.mkdir(parents=True)
    config = tmp_path / "config.toml"
    config.write_text(
        f"mygenomes_library = {json.dumps(str(genome.parent))}\n", encoding="utf-8"
    )
    _write_vcf(genome / "child.vcf.gz", body, sample="S", header=gq)
    mom, dad = (
        _write_vcf(tmp_path / f"{name}.vcf.gz", body, sample="S", header=gq)
        for name in ("mom", "dad")
    )
    trio = _cli_json(capsys, "--config", str(config), "vcf", "trio", "--genome",
                     "child", "--mother", mom,
                     "--father", dad, "--mode", "denovo")  # fmt: skip
    assert trio["status"] == "ok", trio["error"]
    assert _inputs(trio)[0] == ("proband", "child.vcf.gz")

    report = _cli_json(
        capsys, "--config", str(config), "report", "make", "--genome", "child"
    )
    assert report["status"] == "ok", report["error"]
    document = next(o["path"] for o in report["outputs"] if o["path"].endswith(".json"))
    assert (
        json.loads(Path(document).read_text(encoding="utf-8"))["sample"]["vcf"]
        == "child.vcf.gz"
    )


@needs_bcftools
def test_filter_with_an_invalid_expression_leaves_no_partial_vcf(tmp_path):
    vcf = _write_vcf(tmp_path / "s.vcf.gz", "chr1\t10\tc\tA\tG\t50\tPASS\t.\n")
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="VCF filtering failed"):
        run_wgsextract("vcf", "filter", "--vcf-input", vcf, "--expr", "NOPE>1",
                       "--outdir", str(out))  # fmt: skip
    # Issue #373: bcftools had already created filtered.vcf.gz, left as a result.
    assert list(out.iterdir()) == []


@needs_bcftools
def test_failed_atomic_filter_keeps_the_previous_result(tmp_path):
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    vcf = _write_vcf(tmp_path / "s.vcf.gz", "chr1\t10\tc\tA\tG\t50\tPASS\t.\n")
    out = tmp_path / "out"
    run_wgsextract("vcf", "filter", "--vcf-input", vcf, "--outdir", str(out))
    before = sorted(p.name for p in out.iterdir())
    with atomic_output_mode(True), pytest.raises(WGSExtractError):
        run_wgsextract("vcf", "filter", "--vcf-input", vcf, "--expr", "NOPE>1",
                       "--outdir", str(out))  # fmt: skip
    assert sorted(p.name for p in out.iterdir()) == before
    assert _query(str(out / "filtered.vcf.gz")) == ["c"]


@needs_bcftools
@pytest.mark.parametrize("alias", ["same", "hard link"])
def test_filter_refuses_to_overwrite_its_input(tmp_path, alias):
    vcf = _write_vcf(tmp_path / "in.vcf.gz", "chr1\t10\tc\tA\tG\t50\tPASS\t.\n")
    outdir = tmp_path / "out"
    outdir.mkdir()
    if alias == "same":
        vcf = str(Path(vcf).rename(outdir / "filtered.vcf.gz"))
    else:
        # PR #453 review: a hard link (or another case on case-insensitive
        # APFS) names the input by a path that doesn't resolve to it.
        os.link(vcf, outdir / "filtered.vcf.gz")
    with pytest.raises(UsageError, match="overwrite its input"):
        run_wgsextract("vcf", "filter", "--vcf-input", vcf, "--expr", "NOPE>1",
                       "--outdir", str(outdir))  # fmt: skip
    assert _query(vcf) == ["c"]


# --- annotations ----------------------------------------------------------------


@needs_bcftools
def test_clinvar_normalizes_contigs_and_leaves_no_temporaries(tmp_path):
    from wgsextract_cli.commands.annotate import clinvar_revel

    inputs = tmp_path / "in"
    inputs.mkdir()
    sample = _write_vcf(
        inputs / "sample.vcf.gz",
        "{c}\t10\tv1\tA\tG\t.\tPASS\t.\n{c}\t20\tv2\tA\tG\t.\tPASS\t.\n",
    )
    clinvar = tmp_path / "clinvar.vcf"
    clinvar.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="s">\n'
        '##INFO=<ID=CLNDN,Number=.,Type=String,Description="d">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t10\tc1\tA\tG\t.\t.\tCLNSIG=Pathogenic;CLNDN=X\n"
        "1\t20\tc2\tA\tG\t.\t.\tCLNSIG=Benign;CLNDN=Y\n",
        encoding="utf-8",
    )

    outdir = tmp_path / "out"
    reference = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 1000})
    args = argparse.Namespace(
        input=sample, vcf_input=None, outdir=str(outdir), ref=str(reference),
        clinvar_file=bgzip_index(clinvar),
    )  # fmt: skip
    with (
        patch.object(clinvar_revel, "verify_dependencies"),
        patch.object(clinvar_revel, "log_dependency_info"),
    ):
        clinvar_revel.cmd_clinvar(args)

    annotated = str(outdir / "clinvar_annotated.vcf.gz")
    # Matched against ClinVar's "1", written back with the sample's "chr1".
    assert _query(annotated, "%CHROM:%POS:%CLNSIG\n") == [
        "chr1:10:Pathogenic",
        "chr1:20:Benign",
    ]
    assert _query(str(outdir / "clinvar_pathogenic.vcf.gz"), "%POS\n") == ["10"]
    assert sorted(os.listdir(inputs)) == ["sample.vcf.gz", "sample.vcf.gz.tbi"]
    assert sorted(os.listdir(outdir)) == [
        "clinvar_annotated.vcf.gz",
        "clinvar_annotated.vcf.gz.tbi",
        "clinvar_conflicts.confidence.tsv",
        "clinvar_conflicts.vcf.gz",
        "clinvar_conflicts.vcf.gz.tbi",
        "clinvar_pathogenic.confidence.tsv",
        "clinvar_pathogenic.vcf.gz",
        "clinvar_pathogenic.vcf.gz.tbi",
    ]


@needs_bcftools
def test_cadd_scores_snvs_and_indels_per_allele(tmp_path):
    from wgsextract_cli.commands.annotate import deleteriousness

    sample = _write_vcf(
        tmp_path / "sample.vcf.gz",
        "{c}\t100\tm\tC\tT,CA\t.\tPASS\t.\n"
        "{c}\t150\tblock\tG\t<NON_REF>\t.\tPASS\t.\n"
        "{c}\t200\ts\tG\tA\t.\tPASS\t.\n"
        "{c}\t300\ti\tTA\tT\t.\tPASS\t.\n"
        "{c}\t400\tn\tG\tC\t.\tPASS\t.\n",
    )

    def cadd_tsv(name: str, rows: str) -> str:
        path = tmp_path / name
        text = "## CADD GRCh38-v1.7\n#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED\n" + rows
        with open(path, "wb") as out:
            subprocess.run(
                [get_tool_path("bgzip"), "-c"],
                input=text.encode(),
                stdout=out,
                check=True,
            )
        return str(path)

    snvs = cadd_tsv("cadd_hg38.tsv.gz", "1\t100\tC\tT\t1.5\t21\n1\t200\tG\tA\t0.5\t5\n")
    indels = cadd_tsv(
        "cadd_indel_hg38.tsv.gz", "1\t100\tC\tCA\t0.9\t9\n1\t300\tTA\tT\t2.5\t25\n"
    )
    outdir = tmp_path / "out"
    ref = reference_for_vcf(tmp_path / "ref.fa.gz", sample)
    args = argparse.Namespace(
        input=sample, vcf_input=None, outdir=str(outdir), ref=str(ref),
        cadd_file=snvs, cadd_indel_file=indels, min_score=20.0,
    )  # fmt: skip
    with (
        patch.object(deleteriousness, "verify_dependencies"),
        patch.object(deleteriousness, "log_dependency_info"),
    ):
        deleteriousness.cmd_cadd(args)

    # Matched against CADD's "1", split per ALT, back on the sample's "chr1".
    assert sorted(
        _query(str(outdir / "cadd_annotated.vcf.gz"), "%CHROM:%ID:%ALT:%CADD_PHRED\n")
    ) == sorted(
        [
            "chr1:m:T:21",
            "chr1:m:CA:9",
            "chr1:block:<NON_REF>:.",
            "chr1:s:A:5",
            "chr1:i:T:25",
            "chr1:n:C:.",
        ]
    )
    assert _query(str(outdir / "cadd_gt_20.0.vcf.gz")) == ["m", "i"]
    assert not [n for n in os.listdir(outdir) if n.startswith(".wgse")]


@needs_bcftools
def test_gerp_scores_variants_by_max_over_ref_span(tmp_path):
    pyBigWig = pytest.importorskip("pyBigWig")
    from wgsextract_cli.commands.annotate import deleteriousness

    bigwig = str(tmp_path / "gerp_hg38.bw")
    bw = pyBigWig.open(bigwig, "w")
    bw.addHeader([("1", 1000)])
    bw.addEntries("1", 99, values=[1.5, 4.25, -2.0, 0.5], span=1, step=1)
    bw.close()
    sample = _write_vcf(
        tmp_path / "sample.vcf.gz",
        "{c}\t100\tsnv\tC\tT\t.\tPASS\t.\n"
        "{c}\t100\tdel\tCAT\tC\t.\tPASS\t.\n"
        "{c}\t102\tblock\tT\t<NON_REF>\t.\tPASS\t.\n"
        "{c}\t500\tnodata\tG\tA\t.\tPASS\t.\n",
    )
    outdir = tmp_path / "out"
    args = argparse.Namespace(
        input=sample, vcf_input=None, outdir=str(outdir), ref=None,
        gerp_file=bigwig, min_score=2.0,
    )  # fmt: skip
    with (
        patch.object(deleteriousness, "verify_dependencies"),
        patch.object(deleteriousness, "log_dependency_info"),
    ):
        deleteriousness.cmd_gerp(args)

    assert _query(str(outdir / "gerp_annotated.vcf.gz"), "%CHROM:%ID:%GERP\n") == [
        "chr1:snv:1.5",
        "chr1:del:4.25",
        "chr1:block:.",
        "chr1:nodata:.",
    ]
    assert _query(str(outdir / "gerp_gt_2.0.vcf.gz")) == ["del"]
    assert not [n for n in os.listdir(outdir) if n.startswith(".wgse")]

    # chr1 is 1,000 bp in the VCF but 2,000 bp in these scores: another build.
    bw = pyBigWig.open(bigwig, "w")
    bw.addHeader([("1", 2000)])
    bw.addEntries("1", 99, values=[1.0], span=1, step=1)
    bw.close()
    with (
        patch.object(deleteriousness, "verify_dependencies"),
        patch.object(deleteriousness, "log_dependency_info"),
        pytest.raises(WGSExtractError, match="different reference"),
    ):
        deleteriousness.cmd_gerp(args)


@needs_bcftools
def test_phylop_scores_variants_from_ucscs_bigwig(tmp_path):
    pyBigWig = pytest.importorskip("pyBigWig")
    from wgsextract_cli.commands.annotate import population

    # UCSC's PhyloP bigWigs name contigs chr1, ...; this sample uses 1, ...
    bigwig = str(tmp_path / "phylop_hg38.bw")
    bw = pyBigWig.open(bigwig, "w")
    bw.addHeader([("chr1", 1000)])
    bw.addEntries("chr1", 99, values=[2.5, -1.25, 7.0], span=1, step=1)
    bw.close()
    sample = _write_vcf(
        tmp_path / "sample.vcf.gz",
        "{c}\t100\tsnv\tC\tT\t.\tPASS\t.\n"
        "{c}\t101\tdel\tAT\tA\t.\tPASS\t.\n"
        "{c}\t500\tnodata\tG\tA\t.\tPASS\t.\n",
        contig="1",
    )
    outdir = tmp_path / "out"
    args = argparse.Namespace(
        input=sample, vcf_input=None, outdir=str(outdir), ref=None,
        phylop_file=bigwig, min_score=2.0,
    )  # fmt: skip
    with (
        patch.object(population, "verify_dependencies"),
        patch.object(population, "log_dependency_info"),
    ):
        population.cmd_phylop(args)

    assert _query(str(outdir / "phylop_annotated.vcf.gz"), "%CHROM:%ID:%PHYLOP\n") == [
        "1:snv:2.5",
        "1:del:7",
        "1:nodata:.",
    ]
    assert _query(str(outdir / "phylop_gt_2.0.vcf.gz")) == ["snv", "del"]
    assert not [n for n in os.listdir(outdir) if n.startswith(".wgse")]


def test_phylop_download_keeps_a_bigwig_and_removes_anything_else(tmp_path):
    pyBigWig = pytest.importorskip("pyBigWig")
    from wgsextract_cli.core import bigwig_resources

    def real_bigwig(url, dest, *_args):
        assert url == bigwig_resources.PHYLOP_URLS["hg19"]
        bw = pyBigWig.open(dest, "w")
        bw.addHeader([("chr1", 100)])
        bw.addEntries("chr1", 0, values=[1.0], span=1, step=1)
        bw.close()
        return True

    with patch.object(bigwig_resources, "download_file", side_effect=real_bigwig):
        assert bigwig_resources.download_phylop(str(tmp_path), "hg19")
    assert (tmp_path / "downloads" / "phylop_hg19.bw").is_file()

    def error_page(url, dest, *_args):
        Path(dest).write_text("<html>404 Not Found</html>", encoding="utf-8")
        return True

    with patch.object(bigwig_resources, "download_file", side_effect=error_page):
        assert not bigwig_resources.download_phylop(str(tmp_path), "hg38")
    assert not (tmp_path / "downloads" / "phylop_hg38.bw").exists()


def test_phylop_download_without_pybigwig_downloads_nothing(tmp_path):
    import sys

    from wgsextract_cli.core import bigwig_resources

    with (
        patch.dict(sys.modules, {"pyBigWig": None}),
        patch.object(bigwig_resources, "download_file") as download,
        pytest.raises(WGSExtractError, match="pyBigWig"),
    ):
        bigwig_resources.download_phylop(str(tmp_path), "hg38")
    download.assert_not_called()


@needs_bcftools
def test_1289_gnomad_v4_build_and_annotation_keep_group_max_and_homozygotes(tmp_path):
    from tests.http_server import serving
    from wgsextract_cli.core import gnomad_af

    info = (
        '##FILTER=<ID=AC0,Description="a">\n'
        '##INFO=<ID=AF_joint,Number=A,Type=Float,Description="f">\n'
        '##INFO=<ID=AF_grpmax_joint,Number=A,Type=Float,Description="popmax">\n'
        '##INFO=<ID=nhomalt_joint,Number=A,Type=Integer,Description="homozygotes">\n'
    )
    _write_vcf(
        tmp_path / "chr1.vcf.bgz",
        "{c}\t100\t.\tC\tT\t.\tPASS\tAF_joint=0.125;AF_grpmax_joint=0.375;nhomalt_joint=0\n"
        "{c}\t100\t.\tC\tG\t.\tPASS\tAF_joint=0.5;AF_grpmax_joint=0.625;nhomalt_joint=3\n"
        "{c}\t200\t.\tG\tA\t.\tAC0\tAF_joint=0.1\n"  # filtered by gnomAD
        "{c}\t300\t.\tTA\tT\t.\tPASS\tAF_joint=0\n",  # never seen
        header=info,
    )
    _write_vcf(tmp_path / "chr2.vcf.bgz", "{c}\t50\t.\tA\tG\t.\tPASS\tAF_joint=0.01\n",
               contig="chr2", header=info)  # fmt: skip
    _write_vcf(tmp_path / "chr3.vcf.bgz", "", contig="chr3", header=info)
    reflib = tmp_path / "lib"
    files = {path.name: path.read_bytes() for path in tmp_path.glob("*.vcf.bgz")}
    with (
        serving(files=files) as server,
        patch.object(gnomad_af, "GNOMAD_V4_URL", server.url_for("{contig}.vcf.bgz")),
        patch.object(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1", "chr2", "chr3"]),
    ):
        # HEAD succeeds; the chr3 download fails after the other parts finish.
        server.drop_paths.add("chr3.vcf.bgz")
        assert not gnomad_af.build_gnomad_af(
            str(reflib), workers=2, attempts=1, download=True
        )
        server.get_paths.clear()
        assert gnomad_af.build_gnomad_af(str(reflib), workers=2, download=True)
        assert server.get_paths == ["chr3.vcf.bgz"]

    table = reflib / "downloads" / "gnomad_hg38.tsv.gz"
    with gzip.open(table, "rt", encoding="utf-8") as f:
        assert f.read().splitlines()[1:] == [
            "#CHROM\tPOS\tREF\tALT\tAF\tAF_grpmax_joint\tnhomalt_joint\tfafmax_faf95_max_joint",
            "chr1\t100\tC\tT\t0.125\t0.375\t0\t.",
            "chr1\t100\tC\tG\t0.5\t0.625\t3\t.",
            "chr2\t50\tA\tG\t0.01\t.\t.\t.",
        ]

    sample = _write_vcf(
        tmp_path / "sample.vcf.gz",
        "{c}\t100\tm\tC\tG,T\t.\tPASS\t.\tGT\t1|2\n"
        "{c}\t200\tf\tG\tA\t.\tPASS\t.\tGT\t0/1\n"
        "{c}\t300\tn\tTA\tT\t.\tPASS\t.\tGT\t0/1\n",
        contig="1",
        sample="S1",
    )
    outdir = tmp_path / "out"
    reference = reference_for_vcf(tmp_path / "ref.fa.gz", sample)
    run_wgsextract(
        "annotate", "gnomad", "--vcf-input", sample, "--outdir", str(outdir),
        "--gnomad-file", str(table), "--max-af", "0.2", "--ref", str(reference),
    )  # fmt: skip
    assert _query(
        str(outdir / "gnomad_annotated.vcf.gz"),
        "%CHROM:%ID:%GNOMAD_AF:%GNOMAD_POPMAX_AF:%GNOMAD_NHOMALT\n",
    ) == ["1:m:0.5:0.625:3", "1:m:0.125:0.375:0", "1:f:.:.:.", "1:n:.:.:."]
    assert _query(str(outdir / "gnomad_af_lt_0.2.vcf.gz")) == ["m", "f", "n"]
    with (outdir / "gnomad_af_lt_0.2.confidence.tsv").open(
        encoding="utf-8", newline=""
    ) as f:
        rare = next(
            row
            for row in csv.DictReader(
                (line for line in f if not line.startswith("#")), delimiter="\t"
            )
            if row["pos"] == "100"
        )
    assert (rare["alt"], rare["GNOMAD_POPMAX_AF"], rare["GNOMAD_NHOMALT"]) == (
        "T", "0.375", "0",
    )  # fmt: skip


@needs_bcftools
@pytest.mark.parametrize("resource_format", ["legacy_tsv", "gnomad_vcf"])
def test_1623_reannotation_replaces_stale_faf95_with_the_selected_callset(
    tmp_path, resource_format
):
    from wgsextract_cli import api

    if resource_format == "legacy_tsv":
        resource = tmp_path / "old.tsv"
        resource.write_bytes(b"#CHROM\tPOS\tREF\tALT\tAF\nchr1\t100\tC\tT\t0.25\n")
    else:
        resource = Path(
            _write_vcf(
                tmp_path / "gnomad.vcf.gz",
                "{c}\t100\t.\tC\tT\t.\tPASS\t"
                "AF=0.25;AF_grpmax=0.375;nhomalt=7;faf95=0.1;fafmax_faf95_max=0.125\n",
                header=(
                    "##reference=GRCh38\n"
                    '##INFO=<ID=AF,Number=A,Type=Float,Description="Frequency">\n'
                    '##INFO=<ID=AF_grpmax,Number=A,Type=Float,Description="Group maximum">\n'
                    '##INFO=<ID=nhomalt,Number=A,Type=Integer,Description="Homozygotes">\n'
                    '##INFO=<ID=faf95,Number=A,Type=Float,Description="Overall FAF95">\n'
                    '##INFO=<ID=fafmax_faf95_max,Number=A,Type=Float,Description="Group max FAF95">\n'
                ),
            )
        )
    sample = _write_vcf(
        tmp_path / "sample.vcf.gz",
        "{c}\t100\t.\tC\tT\t.\tPASS\t"
        "GNOMAD_POPMAX_AF=0.875;GNOMAD_NHOMALT=100;GNOMAD_FAF95=0.9;fafmax_faf95_max_joint=0.8\n",
        header=(
            '##INFO=<ID=GNOMAD_POPMAX_AF,Number=A,Type=Float,Description="Old AF">\n'
            '##INFO=<ID=GNOMAD_NHOMALT,Number=A,Type=Integer,Description="Old count">\n'
            '##INFO=<ID=GNOMAD_FAF95,Number=A,Type=Float,Description="Old FAF95">\n'
            '##INFO=<ID=fafmax_faf95_max_joint,Number=A,Type=Float,Description="Old native FAF95">\n'
        ),
    )
    outdir = tmp_path / "out"
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=Path(sample), gnomad_file=resource, outdir=outdir
        )
    )
    run_wgsextract(
        "vcf", "export", "--vcf-input", str(outdir / "gnomad_annotated.vcf.gz"),
        "--outdir", str(outdir),
    )  # fmt: skip
    with (outdir / "gnomad_annotated_variants.tsv").open(
        encoding="utf-8", newline=""
    ) as f:
        row = next(csv.DictReader(f, delimiter="\t"))
    assert row["gnomad_af"] == "0.25"
    expected = ("", "") if resource_format == "legacy_tsv" else ("0.375", "7")
    assert (row["gnomad_popmax_af"], row["gnomad_nhomalt"]) == expected
    assert row["gnomad_faf95"] == ("" if resource_format == "legacy_tsv" else "0.125")
    if resource_format == "gnomad_vcf":
        assert result.metrics["gnomad_faf95_source"] == "fafmax_faf95_max"
        assert result.resources[0].build == "hg38"
        assert result.resources[0].source_url is None


@needs_bcftools
def test_annotate_vcf_per_contig_threads_match_single_process(tmp_path):
    from wgsextract_cli.commands.annotate.annotation_helpers import annotate_vcf

    # hs38DH's HLA contig names contain ':', which `bcftools -r` can't parse.
    hla = "HLA-A*01:01:01:01"
    contigs = f"##contig=<ID=chr2,length=1000>\n##contig=<ID={hla},length=1000>\n"
    body = "".join(
        f"{c}\t{p}\t{c}_{p}\tA\tG\t.\tPASS\t.\n"
        for c in ("chr1", "chr2", hla)
        for p in (5, 9)
    )
    sample = _write_vcf(tmp_path / "s.vcf.gz", body, header=contigs)
    table = tmp_path / "t.tsv"
    fast_tabix_tsv(
        f"{table}.gz",
        "1\t5\tA\tG\t0.1\n1\t9\tA\tG\t0.2\n2\t9\tA\tG\t0.3\n",
    )
    results = []
    for threads in (1, 4):
        out = str(tmp_path / f"out{threads}.vcf.gz")
        annotate_vcf(
            sample, f"{table}.gz", "CHROM,POS,REF,ALT,INFO/X", out, str(tmp_path),
            "X", ['##INFO=<ID=X,Number=A,Type=Float,Description="x">'],
            threads=threads,
        )  # fmt: skip
        results.append(_query(out, "%ID:%X\n"))
    assert results[0] == results[1] == [
        "chr1_5:0.1", "chr1_9:0.2", "chr2_5:.", "chr2_9:0.3", f"{hla}_5:.", f"{hla}_9:."
    ]  # fmt: skip


def test_missing_annotation_resource_raises():
    from wgsextract_cli.commands.annotate.annotation_helpers import (
        require_annotation_file,
    )

    with pytest.raises(WGSExtractError, match="wgsextract data get revel"):
        require_annotation_file(None, "vcf_revel_missing", "revel")


def test_cmd_annotate_reads_vcf_header_columns(tmp_path):
    from wgsextract_cli.commands.annotate import custom

    def fake_run_command(cmd, **kwargs):
        assert kwargs.get("capture_output") is True
        return subprocess.CompletedProcess(cmd, 0, "##INFO=<ID=HG,Number=1>\n", "")

    with patch.object(custom, "run_command", side_effect=fake_run_command):
        assert custom._annotation_columns("ann.vcf.gz") == "ID,INFO/HG"


# --- callers --------------------------------------------------------------------


def test_plain_reference_decompresses_to_removed_temp_dir(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("work")
    from wgsextract_cli.commands.call.setup import plain_reference

    ref = tmp_path / "ref.fa.gz"
    with gzip.open(ref, "wt", encoding="utf-8") as f:
        f.write(">chr1\nACGT\n")
    with patch(
        "wgsextract_cli.commands.call.setup.run_command",
        side_effect=lambda cmd, **_k: Path(cmd[-1] + ".fai").write_text(
            "chr1\t4\n", encoding="utf-8"
        ),
    ):
        with plain_reference(str(ref), str(tmp_path)) as plain:
            assert Path(plain).read_text(encoding="utf-8") == ">chr1\nACGT\n"
            assert os.path.exists(plain + ".fai")
    assert sorted(os.listdir(tmp_path)) == ["ref.fa.gz"]


# --- annotation resources -------------------------------------------------------


def test_spliceai_without_tabix_downloads_nothing(tmp_path):
    from wgsextract_cli.core import annotation_resources as ar

    with (
        patch.object(ar, "get_tool_path", return_value=None),
        patch.object(ar, "download_file") as download,
    ):
        assert ar.download_spliceai(str(tmp_path)) is False
    download.assert_not_called()


@pytest.mark.skipif(
    not (shutil.which("bgzip") and shutil.which("tabix")), reason="htslib missing"
)
@pytest.mark.parametrize("valid_index", [True, False])
def test_spliceai_checks_downloaded_index_and_hg19_is_optional(
    tmp_path, monkeypatch, valid_index
):
    from wgsextract_cli.core import annotation_resources as ar

    vcf = tmp_path / "src.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1>\n##contig=<ID=Y>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t100\t.\tA\tG\t.\t.\tSpliceAI=G|X|0.1|0|0|0|1|2|3|4\n"
        "Y\t200\t.\tC\tT\t.\t.\tSpliceAI=T|Y|0.9|0|0|0|1|2|3|4\n",
        encoding="utf-8",
    )
    remote = bgzip_index(vcf)

    data = Path(remote).read_bytes()
    index = Path(f"{remote}.tbi").read_bytes() if valid_index else b"not an index"
    with serving(None, {"scores.vcf.gz": data, "scores.vcf.gz.tbi": index}) as server:
        monkeypatch.setitem(ar.SPLICEAI_URLS, "hg38", server.url_for("scores.vcf.gz"))
        assert ar.download_spliceai(str(tmp_path / "lib")) is valid_index
        assert server.get_paths == ["scores.vcf.gz", "scores.vcf.gz.tbi"]

    dest = tmp_path / "lib/downloads/spliceai_hg38.vcf.gz"
    if valid_index:
        query = subprocess.run(
            ["tabix", str(dest), "Y"],
            capture_output=True,
            check=True,
            text=True,
            encoding="utf-8",
        )
        assert query.stdout.startswith("Y\t200\t")
    else:
        assert not dest.exists()
        assert not Path(f"{dest}.tbi").exists()


@pytest.mark.skipif(
    not (shutil.which("bgzip") and shutil.which("tabix")), reason="htslib missing"
)
def test_spliceai_keeps_files_the_user_put_in_place(tmp_path):
    from wgsextract_cli.core import annotation_resources as ar

    ref = tmp_path / "downloads"
    ref.mkdir()
    # Illumina's file, saved by hand without an index: indexed, not replaced.
    plain = ref / "spliceai_hg38.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t100\t.\tA\tG\t.\t.\tSpliceAI=G|X|0.1|0|0|0|1|2|3|4\n",
        encoding="utf-8",
    )
    subprocess.run(["bgzip", "-f", str(plain)], check=True)
    manual = ref / "spliceai_hg38.vcf.gz"
    before = manual.read_bytes()
    with patch.object(ar, "download_file") as download:
        assert ar.download_spliceai(str(tmp_path)) is True
    download.assert_not_called()
    assert manual.read_bytes() == before
    assert (ref / "spliceai_hg38.vcf.gz.tbi").is_file()

    # A pair already in place that fails the check is reported, not removed.
    (ref / "spliceai_hg38.vcf.gz.tbi").write_bytes(b"not an index")
    with patch.object(ar, "download_file") as download:
        assert ar.download_spliceai(str(tmp_path)) is False
    download.assert_not_called()
    assert manual.read_bytes() == before


def test_a_resource_with_no_build_installed_fails(tmp_path):
    from wgsextract_cli.core import annotation_resources as ar

    with (
        patch.dict(ar.SPLICEAI_URLS, {"hg38": None, "hg19": None}),
        patch.object(ar, "download_file") as download,
    ):
        assert ar.download_spliceai(str(tmp_path)) is False
    download.assert_not_called()


def test_resource_download_rejects_html_payload(tmp_path):
    from wgsextract_cli.core import annotation_resources as ar

    def fake_download(_url, dest, *_args, **_kwargs):
        Path(dest).write_text("<html>login</html>", encoding="utf-8")
        return True

    with patch.object(ar, "download_file", side_effect=fake_download):
        assert ar.download_alphamissense(str(tmp_path)) is False
    assert not [p for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"]


@pytest.mark.skipif(not shutil.which("gzip"), reason="gzip missing")
def test_ensure_bgzf_raises_on_tool_failure(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("work")
    # Plain text named .gz is just compressed; a truncated gzip makes gzip fail.
    import gzip

    from wgsextract_cli.core.bgzf import ensure_bgzf

    bogus = tmp_path / "x.tsv.gz"
    bogus.write_bytes(gzip.compress(os.urandom(100_000))[:2000])
    with pytest.raises(WGSExtractError):
        ensure_bgzf(str(bogus))
    assert os.listdir(tmp_path) == ["x.tsv.gz"]


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        ("hg19", ["--ploidy", "GRCh37"]),
        ("hg38", ["--ploidy", "GRCh38"]),
    ],
)
def test_ploidy_falls_back_to_reference_build(build, expected):
    from wgsextract_cli.core.sample_ploidy import ploidy_args

    lib = argparse.Namespace(ploidy_file=None, build=build, confirmed_build=build)
    assert ploidy_args(None, None, lib) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("build", ["t2t", None])
def test_ploidy_requires_explicit_value_without_known_build(build):
    from wgsextract_cli.core.sample_ploidy import ploidy_args

    lib = argparse.Namespace(ploidy_file=None, build=build, confirmed_build=build)
    with pytest.raises(WGSExtractError, match="Ploidy"):
        ploidy_args(None, None, lib)  # type: ignore[arg-type]


# --- consensus apply ---------------------------------------------------------------

_CONSENSUS_HEADER = (
    '##FILTER=<ID=FAIL,Description="f">\n'
    '##INFO=<ID=END,Number=1,Type=Integer,Description="e">\n'
)


def _consensus(tmp_path: Path, vcf: str, **overrides) -> str:
    from wgsextract_cli.commands.consensus.apply import cmd_to_fasta

    ref = tmp_path / "ref.fa"
    if not ref.exists():
        ref.write_text(">chr1\n" + "ACGT" * 250 + "\n", encoding="utf-8")
    args = argparse.Namespace(
        vcf_input=vcf,
        input=None,
        outdir=str(tmp_path / "out"),
        ref=str(ref),
        threads="2",
        region=None,
        sample=None,
        haplotype="iupac",
        uncalled="auto",
        include_filtered=False,
        mask=None,
        chain=False,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    cmd_to_fasta(args)
    out = (
        tmp_path / "out" / (Path(vcf).name.removesuffix(".vcf.gz") + "_consensus.fa.gz")
    )
    with gzip.open(out, "rt", encoding="utf-8") as f:
        return "".join(line.strip() for line in f if not line.startswith(">"))


@needs_bcftools
def test_to_fasta_applies_passing_variants_with_iupac_hets(tmp_path):
    # Reference positions 10/20/30 are C/T/C.
    body = (
        "{c}\t10\t.\tC\tA\t50\tPASS\t.\tGT\t0/1\n"
        "{c}\t20\t.\tT\tG\t50\tPASS\t.\tGT\t1/1\n"
        "{c}\t30\t.\tC\tT\t50\tFAIL\t.\tGT\t1/1\n"
    )
    vcf = _write_vcf(tmp_path / "v.vcf.gz", body, "1", "S", _CONSENSUS_HEADER)
    seq = _consensus(tmp_path, vcf)
    assert len(seq) == 1000
    assert (seq[9], seq[19], seq[29]) == ("M", "G", "C")
    assert "N" not in seq  # variant-only VCF: unlisted sites are reference

    seq = _consensus(tmp_path, vcf, haplotype="alt", include_filtered=True)
    assert (seq[9], seq[19], seq[29]) == ("A", "G", "T")


@needs_bcftools
def test_to_fasta_failure_before_writing_keeps_earlier_output(tmp_path, monkeypatch):
    from wgsextract_cli.commands.consensus import apply as consensus

    body = "{c}\t10\t.\tC\tA\t50\tPASS\t.\tGT\t1/1\n"
    vcf = _write_vcf(tmp_path / "k.vcf.gz", body, "chr1", "S", _CONSENSUS_HEADER)
    assert _consensus(tmp_path, vcf)[9] == "A"

    def fail(*_args):
        raise WGSExtractError("boom")

    monkeypatch.setattr(consensus, "_prepare_vcf", fail)
    with pytest.raises(WGSExtractError, match="boom"):
        _consensus(tmp_path, vcf)
    out = tmp_path / "out" / "k_consensus.fa.gz"
    assert out.exists() and Path(f"{out}.fai").exists()


@needs_bcftools
def test_to_fasta_masks_sites_missing_from_gvcf(tmp_path):
    from wgsextract_cli.core.vcf_input import is_gvcf

    body = (
        "{c}\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=100\tGT\t0/0\n"
        "{c}\t102\t.\tC\tG\t50\tPASS\t.\tGT\t1/1\n"
    )
    vcf = _write_vcf(tmp_path / "g.vcf.gz", body, "chr1", "S", _CONSENSUS_HEADER)
    assert is_gvcf(vcf)
    seq = _consensus(tmp_path, vcf, region="1:1-110")
    assert seq == ("ACGT" * 25) + "N" + "G" + "N" * 8


@needs_bcftools
def test_to_fasta_needs_sample_for_multisample_vcf(tmp_path):
    body = "{c}\t10\t.\tC\tA\t50\tPASS\t.\tGT\t0/1\t1/1\n"
    vcf = _write_vcf(tmp_path / "m.vcf.gz", body, "chr1", "S1\tS2", _CONSENSUS_HEADER)
    with pytest.raises(WGSExtractError, match="--sample"):
        _consensus(tmp_path, vcf)
    assert _consensus(tmp_path, vcf, sample="S2")[9] == "A"


@needs_bcftools
def test_to_fasta_fixes_n_ref_at_reference_iupac_code(tmp_path):
    # Callers write REF N where the reference has an IUPAC code (hs38 chr7 R).
    (tmp_path / "ref.fa").write_text(
        ">chr1\n" + "ACGTACGT" + "R" + "CGT" + "ACGT" * 247 + "\n", encoding="utf-8"
    )
    body = (
        "{c}\t9\t.\tN\tNTT\t50\tPASS\t.\tGT\t0/1\n"
        "{c}\t13\t.\tA\tG\t50\tPASS\t.\tGT\t1/1\n"
        "chrUn\t5\t.\tA\tG\t50\tPASS\t.\tGT\t1/1\n"
    )
    header = _CONSENSUS_HEADER + "##contig=<ID=chrUn,length=50>\n"
    vcf = _write_vcf(tmp_path / "n.vcf.gz", body, "chr1", "S", header)
    seq = _consensus(tmp_path, vcf, haplotype="alt")
    assert seq.startswith("ACGTACGT" + "RTT" + "CGT" + "G" + "CGT")


@needs_bcftools
def test_to_fasta_rejects_vcf_from_another_build(tmp_path):
    (tmp_path / "ref.fa").write_text(">chr1\n" + "ACGT" * 200 + "\n", encoding="utf-8")
    body = "{c}\t10\t.\tC\tA\t50\tPASS\t.\tGT\t0/1\n"
    vcf = _write_vcf(tmp_path / "b.vcf.gz", body, "1", "S", _CONSENSUS_HEADER)
    with pytest.raises(WGSExtractError, match="different reference"):
        _consensus(tmp_path, vcf)


def test_2606_p7_chain_metadata_honors_chain_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from wgsextract_cli.commands.annotate import _chain_metadata, chain

    fake_lib = SimpleNamespace(
        root=Path("/tmp"),
        fasta="/tmp/ref.fa",
        clinvar_vcf="/tmp/clinvar.vcf.gz",
        vep_cache=None,
    )
    monkeypatch.setattr(chain, "get_tool_path", lambda _name: None)
    assert (
        _chain_metadata.skip_reason("clinvar", fake_lib)  # type: ignore[arg-type]
        == "bcftools is not installed."
    )
    assert (
        chain.skip_reason("clinvar", fake_lib)  # type: ignore[arg-type]
        == "bcftools is not installed."
    )

    monkeypatch.setattr(chain, "get_tool_path", lambda _name: "/usr/bin/bcftools")
    assert _chain_metadata.skip_reason("clinvar", fake_lib) is None  # type: ignore[arg-type]
