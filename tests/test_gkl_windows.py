"""Native kernel gate; unlike optional tool tests, never skip missing GKL."""

from __future__ import annotations

import csv
import re
import runpy
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core.windows_arm64 import unsupported_windows_arm64_tool

_GATK_UNSUPPORTED = unsupported_windows_arm64_tool("gatk")

_GKL_TESTS_DIR = (
    Path(__file__).resolve().parents[1] / "packaging/windows/recipes/gkl/tests"
)
_GKL_BASELINE = _GKL_TESTS_DIR / "linux-avx2-golden.tsv"


@pytest.mark.skipif(sys.platform == "win32", reason="Uses POSIX Bash stubs")
@pytest.mark.parametrize("failure_point", ["probe", "link"])
def test_gkl_recipe_reports_failure_after_fp_message(tmp_path, failure_point):
    recipe = tmp_path / "gkl"
    recipe.mkdir()
    shutil.copyfile(_GKL_TESTS_DIR.parent / "build.sh", recipe / "build.sh")
    (tmp_path / "jni.h").touch()
    (tmp_path / "jar.exe").touch()
    (tmp_path / "env.sh").write_text(
        """\
set -euo pipefail
BIN=$BUILD_PREFIX
export PATH="$BUILD_PREFIX:$PATH"
""",
        encoding="utf-8",
    )
    compiler = tmp_path / "g++"
    compiler.write_text(
        """\
#!/bin/bash
case " $* " in
    *'/.wgse-fp-test.exe '*)
        printf '#!/bin/bash\\necho "FTZ/DAZ passed"\\nexit %s\\n' \
            "$PROBE_STATUS" > "$SRC_DIR/.wgse-fp-test.exe"
        chmod +x "$SRC_DIR/.wgse-fp-test.exe"
        ;;
    *'/gkl_pairhmm.dll '*) exit 127 ;;
esac
""",
        encoding="utf-8",
    )
    compiler.chmod(0o755)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'cygpath() { printf "%s\\n" "$2"; }; export -f cygpath; exec bash "$1"',
            "gkl-test",
            str(recipe / "build.sh"),
        ],
        env={
            "RECIPE_DIR": str(recipe),
            "BUILD_PREFIX": str(tmp_path),
            "SRC_DIR": str(tmp_path),
            "PROBE_STATUS": "127" if failure_point == "probe" else "0",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 127
    assert result.stdout == "FTZ/DAZ passed\n"
    command = ".wgse-fp-test.exe" if failure_point == "probe" else "gkl_pairhmm.dll"
    assert any("127" in line and command in line for line in result.stderr.splitlines())
    assert f"command -v g++: {compiler}\n" in result.stderr
    assert f"PATH={tmp_path}:" in result.stderr


def test_omp_fp_state_joins_workers_after_last_parallel_region():
    source = (_GKL_TESTS_DIR / "omp_fp_state.cc").read_text(encoding="utf-8")
    source = re.sub(r"//[^\n]*|/\*.*?\*/", "", source, flags=re.DOTALL)
    pause = re.search(
        r"if\s*\(\s*omp_pause_resource_all\(\s*omp_pause_hard\s*\)\s*!=\s*0\s*\)"
        r"\s*\{(?P<failure>[^{}]*)\}",
        source,
    )
    assert pause is not None, "FP probe must check hard OpenMP worker shutdown"
    assert re.search(r"\breturn\s+[1-9][0-9]*\s*;", pause["failure"]), (
        "Failed worker shutdown must fail the probe"
    )
    assert 0 <= source.rfind("#pragma omp parallel") < pause.start(), (
        "Hard shutdown must follow the last parallel region"
    )
    # This probe has one main function: only its outer brace may remain open.
    before_pause = source[: pause.start()]
    assert before_pause.count("{") - before_pause.count("}") == 1, (
        "Hard shutdown must be outside all parallel regions and their loops"
    )
    success = source.find('std::puts("FTZ/DAZ worker state/restoration passed:')
    assert pause.end() < success, "Worker shutdown must finish before reporting success"


@cache
def _baseline_rows() -> tuple[tuple[tuple[str, str], ...], ...]:
    probe = runpy.run_path(str(_GKL_TESTS_DIR / "compare_jni.py"))
    return tuple(tuple(row.items()) for row in probe["rows"](_GKL_BASELINE))


@pytest.fixture(scope="module")
def genome(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Deferred fixture wrapper avoiding collection-time ``test_vcf_callers`` import."""
    from tests import test_vcf_callers

    return test_vcf_callers.genome.__wrapped__(tmp_path_factory)


@pytest.mark.skipif(
    bool(_GATK_UNSUPPORTED), reason=_GATK_UNSUPPORTED or "GATK platform support"
)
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


@pytest.mark.skipif(
    bool(_GATK_UNSUPPORTED), reason=_GATK_UNSUPPORTED or "GATK platform support"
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
    probe = runpy.run_path(str(_GKL_TESTS_DIR / "compare_jni.py"))
    records = [dict(row) for row in _baseline_rows()]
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
    assert not probe["compare"](candidate, _GKL_BASELINE)["pass"]


@pytest.mark.parametrize("kind", ["pairhmm", "smithwaterman"])
def test_vector_comparison_rejects_empty_cases(kind):
    module = runpy.run_path(
        str(
            Path(__file__).resolve().parents[1]
            / "packaging/arm64/gkl/tests/compare_vectors.py"
        )
    )
    with pytest.raises(ValueError, match="case|pair|empty"):
        module[kind]([], [])


@pytest.mark.parametrize("indices", [["0", "0"], ["0", "2"]])
def test_vector_comparison_rejects_wrong_case_identities(indices):
    module = runpy.run_path(
        str(
            Path(__file__).resolve().parents[1]
            / "packaging/arm64/gkl/tests/compare_vectors.py"
        )
    )
    row = {
        "strategy": "INDEL",
        "native_cigar": "1M",
        "native_offset": "0",
        "java_cigar": "1M",
        "java_offset": "0",
    }
    candidate = [dict(row, index=i) for i in indices]
    reference = [dict(row, index=i) for i in ["0", "1"]]
    with pytest.raises(ValueError, match="identit"):
        module["smithwaterman"](candidate, reference)
