"""Optional installed-package integration: only the MPS boundary is redirected."""

import gzip
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import python_tool
from tests.htslib_helpers import vcf_calls
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import clear_tool_caches

ROOT = Path(__file__).resolve().parents[1]
PREFIX = ROOT / ".pixi/envs/clair3-mps"
LAUNCHER = PREFIX / "bin/wgse-clair3"


def test_streaming_prepare_preserves_existing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = ROOT / "packaging/wgse-clair3/test_streaming.py"
    work = tmp_path / "synthetic"
    work.mkdir()
    sentinel = work / "original.txt"
    sentinel.write_bytes(b"keep")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    for name in (
        "torch",
        "clair3.model",
        "clair3.task.gt21",
        "shared.param_f",
        "shared.param_p",
    ):
        monkeypatch.setitem(sys.modules, name, Mock())
    prepare = runpy.run_path(str(script))["prepare"]
    with pytest.raises(FileExistsError):
        prepare(work, LAUNCHER)
    assert sentinel.read_bytes() == b"keep"


@pytest.mark.skipif(
    sys.platform != "darwin" or not LAUNCHER.is_file(),
    reason="requires the optional osx-arm64 clair3-mps Pixi environment",
)
@pytest.mark.parametrize("sex", ["Male", "Female"])
@pytest.mark.parametrize("evidence", ["none", "gvcf"])
def test_1106_packaged_mps_handles_haploid_and_excluded_sex_chromosomes(
    tmp_path, monkeypatch, sex, evidence
):
    work = tmp_path / "synthetic"
    subprocess.run(
        [
            str(PREFIX / "bin/python"),
            str(ROOT / "packaging/wgse-clair3/test_streaming.py"),
            "--prepare-only",
            str(work),
        ],
        env={**os.environ, "PATH": f"{PREFIX / 'bin'}{os.pathsep}{os.environ['PATH']}"},
        check=True,
    )
    # Ploidy needs a declared build; contig names alone are not enough.
    reference = work / "hg38.fa"
    subprocess.run(
        [
            "samtools",
            "dict",
            "-a",
            "GRCh38",
            "-o",
            str(reference.with_suffix(".dict")),
            str(reference),
        ],
        check=True,
    )
    tools = tmp_path / "gpu-boundary"
    python_tool(
        tools,
        "wgse-clair3",
        f"""
import os, sys
os.execve({str(LAUNCHER)!r}, [{str(LAUNCHER)!r}, *sys.argv[1:]],
          {{**os.environ, "PYTHONPATH": {str(work / "gpu-boundary")!r}}})
""",
    )
    monkeypatch.setenv(
        "PATH", f"{tools}{os.pathsep}{PREFIX / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )
    clear_tool_caches()
    reads = work / "reads.bam"
    run_wgsextract("library", "facts", "set", "--input", str(reads), "--sex", sex)
    output = tmp_path / "calls"
    result = api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=reads,
            ref=reference,
            model=str(work / "model"),
            gpu=True,
            threads=1,
            outdir=output,
            reference_evidence=evidence,
        )
    )
    assert result.status == "ok", result.error
    expected = (
        {"chr20": "1/1", "chrX": "1", "chrY": "1"}
        if sex == "Male"
        else {"chr20": "1/1", "chrX": "1/1"}
    )
    assert {
        row[0]: row[-1] for row in vcf_calls(output / "reads_snp.indel.clair3.vcf.gz")
    } == expected
    if evidence == "gvcf":
        with gzip.open(
            output / "reads_snp.indel.clair3.g.vcf.gz", "rt", encoding="utf-8"
        ) as source:
            records = [line.split("\t") for line in source if not line.startswith("#")]
        assert {row[0] for row in records} == set(expected)
        assert any(row[4] == "<NON_REF>" for row in records)
        for row in records:
            genotype = row[9].split(":")[0]
            assert ("/" in genotype) == (expected[row[0]] == "1/1")
