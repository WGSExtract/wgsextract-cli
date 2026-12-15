"""Native kernel gate; unlike optional tool tests, never skip missing GKL."""

from __future__ import annotations

import csv
import runpy
import sys
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

_GKL_TESTS_DIR = (
    Path(__file__).resolve().parents[1] / "packaging/windows/recipes/gkl/tests"
)


@cache
def _compare_jni_probe() -> tuple[
    Callable[[Path, Path], dict[str, object]],
    Path,
    tuple[tuple[tuple[str, str], ...], ...],
]:
    probe = runpy.run_path(str(_GKL_TESTS_DIR / "compare_jni.py"))
    baseline = _GKL_TESTS_DIR / "linux-avx2-golden.tsv"
    frozen_rows = tuple(tuple(row.items()) for row in probe["rows"](baseline))
    return probe["compare"], baseline, frozen_rows


@pytest.fixture(scope="module")
def genome(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Lazily build the shared caller fixture so non-Windows runs skip test_vcf_callers import."""
    from tests.htslib_helpers import require_runnable, snp_sample
    from tests.test_vcf_callers import SNP, SNP2

    require_runnable("samtools")
    sample = snp_sample(tmp_path_factory.mktemp("callers"), snps=(SNP, SNP2))
    sample.call = sample.calls[0]
    return sample


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows kernel gate")
def test_windows_gatk_loads_native_utils_omp_pairhmm_and_smithwaterman(
    genome, tmp_path, capfd
):
    from tests.cli_helpers import run_wgsextract
    from tests.htslib_helpers import vcf_calls
    from wgsextract_cli.core.utils import run_command

    output = tmp_path / "out"
    run_wgsextract(
        "call", "small", "--caller", "gatk", "--input", genome.bam, "--ref", genome.ref,
        "--outdir", str(output), "-r", "chr1:900-1100",
    )  # fmt: skip
    captured = capfd.readouterr()
    log = captured.out + captured.err
    (tmp_path / "gatk-native.log").write_text(log, encoding="utf-8")
    assert "Intel GKL Utils loaded" in log
    assert (
        "Using the OpenMP multi-threaded AVX-accelerated native PairHMM implementation"
        in log
    )
    assert "Using AVX accelerated SmithWaterman implementation" in log
    assert "Ignoring request for" not in log
    assert "Falling back to the MUCH slower LOGLESS_CACHING" not in log
    assert "Intel GKL Utils not loaded" not in log
    assert [call[:5] for call in vcf_calls(output / "s_snp.indel.gatk.vcf.gz")] == [
        genome.call
    ]
    assert Path(str(output / "s_snp.indel.gatk.vcf.gz") + ".tbi").is_file()
    body = run_command(
        ["bcftools", "view", "-H", str(output / "s_snp.indel.gatk.vcf.gz")],
        capture_output=True,
    ).stdout
    (tmp_path / "decoded-body.vcf").write_bytes(body.encode("utf-8"))
    golden = Path(__file__).parent / "fixtures/gatk-linux-avx2/body.tsv"
    assert body == golden.read_text(encoding="utf-8"), (
        "Native GATK VCF fields differ from Linux AVX2"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows launcher")
def test_windows_gatk_accepts_launcher_java_options():
    from wgsextract_cli.core.utils import run_command

    result = run_command(
        ["gatk", "--java-options", "-Xmx512m -XX:ActiveProcessorCount=1", "--version"],
        capture_output=True,
    )
    assert "v4.6.2.0" in result.stdout + result.stderr


@pytest.mark.parametrize("regression", ["likelihood", "sw", "missing"])
def test_native_probe_comparison_rejects_regressions(tmp_path, regression):
    compare_fn, baseline, frozen_rows = _compare_jni_probe()
    records = [dict(row) for row in frozen_rows]
    if regression == "missing":
        records.pop()
    elif regression == "sw":
        next(row for row in records if row["kind"] == "sw")["value"] = "1X"
    else:
        row = next(row for row in records if row["kind"] == "pair")
        row["value"] = (float.fromhex(row["value"]) + 0.01).hex()
    candidate = tmp_path / "candidate.tsv"
    with candidate.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(records[0]), delimiter="\t")
        writer.writeheader()
        writer.writerows(records)
    assert not compare_fn(candidate, baseline)["pass"]
