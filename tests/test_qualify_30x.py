"""Desktop qualification planning and durable evidence without genome downloads."""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "qualify_30x.ps1"
HELPERS = ROOT / "scripts" / "qualify_30x_helpers.ps1"
PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 required")


@pytest.fixture(scope="module")
def _pwsh_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    cache = tmp_path_factory.mktemp("pwsh_xdg_cache")
    return {**os.environ, "XDG_CACHE_HOME": str(cache)}


@pytest.fixture(scope="module")
def _dry_run_results(
    tmp_path_factory: pytest.TempPathFactory, _pwsh_env: dict[str, str]
) -> dict[str, tuple[Path, str]]:
    root = tmp_path_factory.mktemp("dry_run_batch")
    phases = ("all", "prepare", "slice", "full")
    driver = root / "driver.ps1"
    driver.write_text(
        "param([string]$Script, [string]$OutRoot)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "foreach ($Phase in @('all', 'prepare', 'slice', 'full')) {\n"
        "    $PhaseRoot = Join-Path $OutRoot $Phase\n"
        "    New-Item -ItemType Directory -Force $PhaseRoot | Out-Null\n"
        '    $Workspace = Join-Path $PhaseRoot "space & apostrophe\'s"\n'
        "    $Lines = & $Script -Root $Workspace -Phase $Phase -Threads 2 -DryRun *>&1 | Out-String\n"
        '    [IO.File]::WriteAllText((Join-Path $OutRoot "$Phase.out"), $Lines)\n'
        "}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [str(PWSH), "-NoProfile", "-File", str(driver), str(SCRIPT), str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_pwsh_env,
    )
    return {
        phase: (
            root / phase / "space & apostrophe's",
            (root / f"{phase}.out").read_text(encoding="utf-8"),
        )
        for phase in phases
    }


@pytest.mark.parametrize("phase", ["all", "prepare", "slice", "full"])
def test_1024_desktop_dry_run_never_creates_workspace(
    _dry_run_results: dict[str, tuple[Path, str]], phase: str
) -> None:
    workspace, stdout = _dry_run_results[phase]
    assert not workspace.exists()
    assert "No sample data is uploaded" in stdout
    expected = {
        "prepare": "download_bam",
        "slice": "forced_missing_input",
        "full": "full_realign",
    }
    for selected, step in expected.items():
        assert (step in stdout) == (phase in ("all", selected))


def test_1024_desktop_evidence_survives_failure_and_resumes(
    tmp_path: Path, _pwsh_env: dict[str, str]
) -> None:
    runner = ROOT / "tests" / "powershell" / "qualify_30x.ps1"
    result = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(runner),
            "-Helpers",
            str(HELPERS),
            "-Root",
            str(tmp_path),
            "-ChildPython",
            sys.executable,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=_pwsh_env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(
        (tmp_path / "evidence" / "summary.json").read_text(encoding="utf-8")
    )
    steps = {step["step"]: step for step in summary["steps"]}
    assert steps["success"]["status"] == "complete"
    assert steps["failure"]["status"] == "failed"
    assert steps["failure"]["exit_code"] == 7
    assert steps["forced_missing_input"]["status"] == "complete"
    assert steps["forced_missing_input"]["exit_code"] == 3
    assert steps["vcf_stats"]["output_records"] == 42
    assert steps["bam_records"]["output_records"] == 21
    retry = steps["retry"]
    assert retry["status"] == "complete"
    assert retry["attempt_count"] == 2
    assert [attempt["exit_code"] for attempt in retry["attempts"]] == [8, 0]
    assert retry["seconds"] == pytest.approx(
        sum(attempt["seconds"] for attempt in retry["attempts"]), abs=0.001
    )
    assert retry["peak_tree_ws_gib"] == max(
        attempt["peak_tree_ws_gib"] for attempt in retry["attempts"]
    )
    assert retry["peak_tree_ws_gib"] == 3
    assert summary["machine"]["cpu"] == "OS boundary fixture"
    assert (tmp_path / "evidence.zip").is_file()
    with zipfile.ZipFile(tmp_path / "evidence.zip") as archive:
        assert any(name.endswith("summary.md") for name in archive.namelist())
        assert not any(name.endswith(".bam") for name in archive.namelist())
        failure_log = next(
            name
            for name in archive.namelist()
            if name.endswith("attempts/retry/0001/stdout.log")
        )
        assert b"first failure" in archive.read(failure_log)


def test_1114_relative_roots_follow_powershell_location(
    tmp_path: Path, _pwsh_env: dict[str, str]
) -> None:
    target = tmp_path / "space & apostrophe's"
    target.mkdir()
    runner = tmp_path / "paths.ps1"
    runner.write_text(
        "param($Script, $Target)\n"
        "Set-Location -LiteralPath $Target\n"
        "& $Script -Root './run' -InstallDir './install' -DryRun\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(PWSH), "-NoProfile", "-File", str(runner), str(SCRIPT), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        cwd=ROOT,
        env=_pwsh_env,
    )
    assert str(target / "run") in result.stdout
    assert str(target / "install") in result.stdout
    assert not (target / "run").exists()


@pytest.fixture(scope="module")
def _missing_metadata_runs(
    tmp_path_factory: pytest.TempPathFactory, _pwsh_env: dict[str, str]
) -> dict[str, tuple[Path, int, str]]:
    root = tmp_path_factory.mktemp("missing_metadata_batch")
    runner = ROOT / "tests/powershell/qualify_30x.ps1"
    driver = root / "driver.ps1"
    driver.write_text(
        "param([string]$Runner, [string]$Helpers, [string]$OutRoot, [string]$ChildPython, [string]$ModeA, [string]$ModeB)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "foreach ($Mode in @($ModeA, $ModeB)) {\n"
        "    $CaseRoot = Join-Path $OutRoot $Mode\n"
        "    New-Item -ItemType Directory -Force $CaseRoot | Out-Null\n"
        "    $Code = 0\n"
        "    $Out = ''\n"
        "    try {\n"
        "        $Out = & $Runner -Helpers $Helpers -Root $CaseRoot -UnavailableStartTime $Mode -ChildPython $ChildPython *>&1 | Out-String\n"
        "    } catch {\n"
        "        $Code = 1\n"
        "        $Out = ($_ | Out-String)\n"
        "    }\n"
        '    [IO.File]::WriteAllText((Join-Path $OutRoot "$Mode.code"), [string]$Code)\n'
        '    [IO.File]::WriteAllText((Join-Path $OutRoot "$Mode.log"), $Out)\n'
        "}\n",
        encoding="utf-8",
    )

    def _run_pair(modes: tuple[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                str(PWSH),
                "-NoProfile",
                "-File",
                str(driver),
                str(runner),
                str(HELPERS),
                str(root),
                sys.executable,
                *modes,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
            env=_pwsh_env,
        )

    pairs = (("throw-exited", "throw-live"), ("null-exited", "null-live"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        procs = list(pool.map(_run_pair, pairs))
    results: dict[str, tuple[Path, int, str]] = {}
    for pair, proc in zip(pairs, procs, strict=True):
        for mode in pair:
            code_file = root / f"{mode}.code"
            log_file = root / f"{mode}.log"
            if code_file.is_file():
                code = int(code_file.read_text(encoding="utf-8").strip())
                log = log_file.read_text(encoding="utf-8")
            else:
                code = proc.returncode or 1
                log = proc.stdout + proc.stderr
            results[mode] = (root / mode, code, log)
    return results


@pytest.mark.parametrize(
    "unavailable_start_time", ["throw-exited", "null-exited", "throw-live", "null-live"]
)
def test_798_missing_process_metadata_keeps_logs_exit_status_and_evidence(
    _missing_metadata_runs: dict[str, tuple[Path, int, str]],
    unavailable_start_time: str,
) -> None:
    case_root, returncode, output = _missing_metadata_runs[unavailable_start_time]
    assert returncode == 0, output
    evidence = case_root / "evidence"
    summary = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
    steps = {step["step"]: step for step in summary["steps"]}
    assert steps["fast_stdout"]["status"] == "complete"
    assert steps["fast_stdout"]["exit_code"] == 0
    assert steps["fast_empty"]["status"] == "complete"
    assert steps["fast_failure"]["status"] == "failed"
    assert steps["fast_failure"]["exit_code"] == 7
    if unavailable_start_time.endswith("live"):
        assert steps["live_metadata_failure"]["status"] == "failed"
        assert steps["live_metadata_failure"]["exit_code"] is None
        assert (evidence / "attempts/live_metadata_failure/0001/stderr.log").read_text(
            encoding="utf-8"
        ).strip() == "still running"
    for step, stream, expected in (
        ("fast_stdout", "stdout", "captured stdout"),
        ("fast_stdout", "stderr", "captured stderr"),
        ("fast_empty", "stdout", ""),
        ("fast_empty", "stderr", ""),
        ("fast_failure", "stderr", "fast failure"),
    ):
        assert (evidence / f"attempts/{step}/0001/{stream}.log").read_text(
            encoding="utf-8"
        ).strip() == expected


def test_1114_slice_and_full_execute_real_realign_snp_indel(tmp_path: Path) -> None:
    from tests.htslib_helpers import sam_to_bam, vcf_calls, write_fasta
    from wgsextract_cli.core.dependencies import get_tool_path

    if not all(get_tool_path(name) for name in ("bwa", "samtools", "bcftools")):
        pytest.skip("BWA and htslib tools required")
    if not shutil.which("pixi") or not (ROOT / ".pixi/envs/default").is_dir():
        pytest.skip("Installed default Pixi environment required")
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    rng = random.Random(1114)
    seqs = {
        name: "".join(rng.choices("ACGT", k=5000))
        for name in ("chr1", "chr22", "chrX", "chrY")
    }
    ref = write_fasta(fixture / "ref.fa", seqs)
    rows = ["@HD\tVN:1.6\tSO:unsorted", "@RG\tID:r\tSM:HG002\tPL:ILLUMINA"]
    rows += [f"@SQ\tSN:{name}\tLN:5000" for name in seqs]
    for chrom in ("chr1", "chr22"):
        bases = list(seqs[chrom])
        bases[999] = "C" if bases[999] != "C" else "A"
        for start in range(500, 4000, 10):
            for flag, pos, mate, size in (
                (99, start, start + 250, 400),
                (147, start + 250, start, -400),
            ):
                if pos <= 1999 < pos + 150:
                    before = 1999 - pos
                    read = "".join(bases[pos - 1 : 1998] + bases[2003 : pos + 154])
                    cigar = f"{before}M5D{150 - before}M"
                else:
                    read = "".join(bases[pos - 1 : pos + 149])
                    cigar = "150M"
                rows.append(
                    f"{chrom}_{start}\t{flag}\t{chrom}\t{pos}\t60\t{cigar}\t=\t{mate}\t{size}"
                    f"\t{read}\t{'I' * len(read)}\tRG:Z:r"
                )
    bam = sam_to_bam(rows, fixture / "HG002.bam")
    from wgsextract_cli.core.reference_processing import install_ploidy_files

    library = fixture / "reflib"
    library.mkdir()
    assert install_ploidy_files(str(library))
    run = tmp_path / "run"
    result = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(ROOT / "tests/powershell/qualify_30x_smoke.ps1"),
            "-Helpers",
            str(HELPERS),
            "-Root",
            str(run),
            "-InstallDir",
            str(ROOT),
            "-Reference",
            str(ref),
            "-Bam",
            bam,
            "-ReferenceLibrary",
            str(library),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((run / "evidence/summary.json").read_text(encoding="utf-8"))
    steps = {step["step"]: step for step in summary["steps"]}
    for part in ("slice", "full"):
        assert steps[f"{part}_realign"]["status"] == "complete"
        for kind in ("snp", "indel"):
            assert steps[f"{part}_{kind}"]["status"] == "complete"
            vcf = next((run / part / kind).glob("*.vcf.gz"))
            assert vcf_calls(vcf)
    assert {
        row[0] for row in vcf_calls(next((run / "slice/snp").glob("*.vcf.gz")))
    } == {"chr22"}
    assert {row[0] for row in vcf_calls(next((run / "full/snp").glob("*.vcf.gz")))} == {
        "chr1",
        "chr22",
    }
