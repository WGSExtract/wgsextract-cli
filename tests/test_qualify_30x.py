"""Desktop qualification planning and durable evidence without genome downloads."""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.native_launcher_session import HOST_IS_WINDOWS_ARM64
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.runtime_discovery import runtime_on_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "qualify_30x.ps1"
HELPERS = ROOT / "scripts" / "qualify_30x_helpers.ps1"
PS_RUNNER = ROOT / "tests" / "powershell" / "qualify_30x.ps1"
PWSH = runtime_on_path("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 required")

_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _publish_ready(entry: Path) -> None:
    ready = entry / ".ready"
    tmp_ready = entry / f".ready.{os.getpid()}.tmp"
    tmp_ready.write_bytes(b"ok\n")
    tmp_ready.replace(ready)


def _qualify_sources_digest() -> str:
    hasher = hashlib.sha256()
    for path in (Path(__file__), SCRIPT, HELPERS, PS_RUNNER):
        hasher.update(path.name.encode("utf-8"))
        hasher.update(path.read_bytes())
    return hasher.hexdigest()[:16]


def _cached_job_dir(
    tmp_path_factory: pytest.TempPathFactory,
    job_name: str,
    build: Callable[[Path], None],
) -> Path:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "qualify-30x-jobs")
    entry = cache_root / f"{job_name}-{_qualify_sources_digest()}"
    ready = entry / ".ready"
    if ready.is_file():
        return entry
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if ready.is_file():
            return entry
        if entry.exists():
            shutil.rmtree(entry)
        entry.mkdir(parents=True)
        try:
            build(entry)
            _publish_ready(entry)
        except BaseException:
            shutil.rmtree(entry, ignore_errors=True)
            raise
    return entry


@pytest.fixture(scope="module")
def _pwsh_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache = shared_basetemp_cache(tmp_path_factory, "qualify-30x-pwsh-xdg")
    cache.mkdir(parents=True, exist_ok=True)
    return {**os.environ, "XDG_CACHE_HOME": str(cache)}


def _job_pwsh_env(entry: Path, base_env: dict[str, str]) -> dict[str, str]:
    xdg = entry / ".pwsh_xdg"
    xdg.mkdir(parents=True, exist_ok=True)
    return {**base_env, "XDG_CACHE_HOME": str(xdg)}


def _build_dry_run_and_relative(entry: Path, pwsh_env: dict[str, str]) -> None:
    rel_target = entry / "relative" / "space & apostrophe's"
    rel_target.mkdir(parents=True)
    driver = entry / "driver.ps1"
    driver.write_bytes(
        b"param([string]$Script, [string]$OutRoot, [string]$RelTarget)\n"
        b"$ErrorActionPreference = 'Stop'\n"
        b"foreach ($Phase in @('all', 'prepare', 'slice', 'full')) {\n"
        b"    $PhaseRoot = Join-Path $OutRoot $Phase\n"
        b"    New-Item -ItemType Directory -Force $PhaseRoot | Out-Null\n"
        b'    $Workspace = Join-Path $PhaseRoot "space & apostrophe\'s"\n'
        b"    $Lines = & $Script -Root $Workspace -Phase $Phase -Threads 2 -DryRun *>&1 | Out-String\n"
        b'    [IO.File]::WriteAllText((Join-Path $OutRoot "$Phase.out"), $Lines)\n'
        b"}\n"
        b"Push-Location\n"
        b"try {\n"
        b"    Set-Location -LiteralPath $RelTarget\n"
        b"    & $Script -Root './run' -InstallDir './install' -DryRun\n"
        b"} finally {\n"
        b"    Pop-Location\n"
        b"}\n"
    )
    proc = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(driver),
            str(SCRIPT),
            str(entry),
            str(rel_target),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        cwd=ROOT,
        env=_job_pwsh_env(entry, pwsh_env),
    )
    (entry / "relative.out").write_bytes(proc.stdout.encode("utf-8"))


def _build_evidence_job(entry: Path, pwsh_env: dict[str, str]) -> None:
    case_root = entry / "case"
    case_root.mkdir(parents=True)
    result = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(PS_RUNNER),
            "-Helpers",
            str(HELPERS),
            "-Root",
            str(case_root),
            "-ChildPython",
            sys.executable,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=_job_pwsh_env(entry, pwsh_env),
    )
    (entry / "result.json").write_bytes(
        json.dumps(
            {
                "returncode": result.returncode,
                "output": result.stdout + result.stderr,
            }
        ).encode("utf-8")
    )


def _build_metadata_modes(
    entry: Path, pwsh_env: dict[str, str], modes: tuple[str, ...]
) -> None:
    driver = entry / "driver.ps1"
    driver.write_bytes(
        b"param([string]$Runner, [string]$Helpers, [string]$OutRoot, [string]$ChildPython, [string]$ModesCsv)\n"
        b"$ErrorActionPreference = 'Stop'\n"
        b"foreach ($Mode in ($ModesCsv -split ',')) {\n"
        b"    if (-not $Mode) { continue }\n"
        b"    $CaseRoot = Join-Path $OutRoot $Mode\n"
        b"    New-Item -ItemType Directory -Force $CaseRoot | Out-Null\n"
        b"    $Code = 0\n"
        b"    $Out = ''\n"
        b"    try {\n"
        b"        $Out = & $Runner -Helpers $Helpers -Root $CaseRoot -UnavailableStartTime $Mode -ChildPython $ChildPython *>&1 | Out-String\n"
        b"    } catch {\n"
        b"        $Code = 1\n"
        b"        $Out = ($_ | Out-String)\n"
        b"    }\n"
        b'    [IO.File]::WriteAllText((Join-Path $OutRoot "$Mode.code"), [string]$Code)\n'
        b'    [IO.File]::WriteAllText((Join-Path $OutRoot "$Mode.log"), $Out)\n'
        b"}\n"
    )
    proc = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(driver),
            str(PS_RUNNER),
            str(HELPERS),
            str(entry),
            sys.executable,
            ",".join(modes),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
        env=_job_pwsh_env(entry, pwsh_env),
    )
    for mode in modes:
        code_file = entry / f"{mode}.code"
        log_file = entry / f"{mode}.log"
        if not code_file.is_file():
            code_file.write_bytes(f"{proc.returncode or 1}\n".encode())
            log_file.write_bytes((proc.stdout + proc.stderr).encode("utf-8"))


def _ensure_job(
    tmp_path_factory: pytest.TempPathFactory,
    pwsh_env: dict[str, str],
    job: str,
) -> Path:
    if job == "dry-run-and-relative":
        return _cached_job_dir(
            tmp_path_factory,
            job,
            lambda entry: _build_dry_run_and_relative(entry, pwsh_env),
        )
    if job == "evidence":
        return _cached_job_dir(
            tmp_path_factory,
            job,
            lambda entry: _build_evidence_job(entry, pwsh_env),
        )
    if job == "meta-exited":
        return _cached_job_dir(
            tmp_path_factory,
            job,
            lambda entry: _build_metadata_modes(
                entry, pwsh_env, ("throw-exited", "null-exited")
            ),
        )
    if job == "meta-throw-live":
        return _cached_job_dir(
            tmp_path_factory,
            job,
            lambda entry: _build_metadata_modes(entry, pwsh_env, ("throw-live",)),
        )
    if job == "meta-null-live":
        return _cached_job_dir(
            tmp_path_factory,
            job,
            lambda entry: _build_metadata_modes(entry, pwsh_env, ("null-live",)),
        )
    raise ValueError(f"Unknown qualify_30x job: {job}")


@pytest.fixture(scope="module")
def _pwsh_batch(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
) -> dict[str, Path]:
    this_file = Path(__file__).resolve()
    needed_order: list[str] = []

    def _add(job: str) -> None:
        if job not in needed_order:
            needed_order.append(job)

    for item in request.session.items:
        if Path(item.path).resolve() != this_file:
            continue
        name = item.name
        if name.startswith("test_798_missing_process_metadata"):
            if "throw-live" in name:
                _add("meta-throw-live")
            elif "null-live" in name:
                _add("meta-null-live")
            else:
                _add("meta-exited")
        elif name.startswith("test_1024_desktop_evidence_survives"):
            _add("evidence")
        elif name.startswith(
            (
                "test_1024_desktop_dry_run_never_creates_workspace",
                "test_1114_relative_roots_follow_powershell_location",
            )
        ):
            _add("dry-run-and-relative")

    # Schedule slowest jobs first so bounded worker pools minimize tail latency.
    priority = {
        "meta-throw-live": 0,
        "meta-null-live": 1,
        "meta-exited": 2,
        "evidence": 3,
        "dry-run-and-relative": 4,
    }
    ordered = sorted(needed_order, key=lambda job: priority.get(job, 99))
    if not ordered:
        return {}
    if len(ordered) == 1:
        job = ordered[0]
        return {job: _ensure_job(tmp_path_factory, _pwsh_env, job)}
    workers = min(len(ordered), max(2, min(5, os.cpu_count() or 2)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        paths = list(
            pool.map(
                lambda job: _ensure_job(tmp_path_factory, _pwsh_env, job),
                ordered,
            )
        )
    return dict(zip(ordered, paths, strict=True))


@pytest.fixture(scope="module")
def _dry_run_results(
    _pwsh_batch: dict[str, Path],
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
) -> dict[str, tuple[Path, str]]:
    root = _pwsh_batch.get("dry-run-and-relative") or _ensure_job(
        tmp_path_factory, _pwsh_env, "dry-run-and-relative"
    )
    phases = ("all", "prepare", "slice", "full")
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
    tmp_path: Path,
    _pwsh_batch: dict[str, Path],
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
) -> None:
    entry = _pwsh_batch.get("evidence") or _ensure_job(
        tmp_path_factory, _pwsh_env, "evidence"
    )
    meta = json.loads((entry / "result.json").read_text(encoding="utf-8"))
    assert meta["returncode"] == 0, meta["output"]
    src_case = entry / "case"
    shutil.copytree(src_case / "evidence", tmp_path / "evidence")
    shutil.copy2(src_case / "evidence.zip", tmp_path / "evidence.zip")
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
    assert [attempt["peak_tree_ws_gib"] for attempt in retry["attempts"]] == [3, 1]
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
    _pwsh_batch: dict[str, Path],
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
) -> None:
    entry = _pwsh_batch.get("dry-run-and-relative") or _ensure_job(
        tmp_path_factory, _pwsh_env, "dry-run-and-relative"
    )
    target = entry / "relative" / "space & apostrophe's"
    stdout = (entry / "relative.out").read_text(encoding="utf-8")
    assert str(target / "run") in stdout
    assert str(target / "install") in stdout
    assert not (target / "run").exists()


@pytest.fixture(scope="module")
def _missing_metadata_runs(
    _pwsh_batch: dict[str, Path],
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
) -> dict[str, tuple[Path, int, str]]:
    mode_to_job = {
        "throw-exited": "meta-exited",
        "null-exited": "meta-exited",
        "throw-live": "meta-throw-live",
        "null-live": "meta-null-live",
    }
    results: dict[str, tuple[Path, int, str]] = {}
    for mode, job in mode_to_job.items():
        if job not in _pwsh_batch:
            continue
        root = _pwsh_batch[job]
        code = int((root / f"{mode}.code").read_text(encoding="utf-8").strip())
        log = (root / f"{mode}.log").read_text(encoding="utf-8")
        results[mode] = (root / mode, code, log)
    return results


@pytest.mark.parametrize(
    "unavailable_start_time", ["throw-exited", "null-exited", "throw-live", "null-live"]
)
def test_798_missing_process_metadata_keeps_logs_exit_status_and_evidence(
    tmp_path: Path,
    _missing_metadata_runs: dict[str, tuple[Path, int, str]],
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
    unavailable_start_time: str,
) -> None:
    if unavailable_start_time in _missing_metadata_runs:
        case_root, returncode, output = _missing_metadata_runs[unavailable_start_time]
    else:
        job = (
            f"meta-{unavailable_start_time}"
            if unavailable_start_time.endswith("live")
            else "meta-exited"
        )
        root = _ensure_job(tmp_path_factory, _pwsh_env, job)
        case_root = root / unavailable_start_time
        returncode = int(
            (root / f"{unavailable_start_time}.code")
            .read_text(encoding="utf-8")
            .strip()
        )
        output = (root / f"{unavailable_start_time}.log").read_text(encoding="utf-8")
    assert returncode == 0, output
    evidence = tmp_path / "evidence"
    shutil.copytree(case_root / "evidence", evidence)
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


def _cached_smoke_fixture(
    tmp_path_factory: pytest.TempPathFactory, dest_fixture: Path
) -> tuple[Path, Path, Path]:
    from tests.htslib_helpers import sam_to_bam, write_fasta
    from tests.vep_pgs_helpers import shared_basetemp_cache
    from wgsextract_cli.core.reference_processing import install_ploidy_files

    cache_root = shared_basetemp_cache(tmp_path_factory, "qualify-30x-smoke-fixture")
    entry = cache_root / "hg002-tiny-v1"
    ready = entry / ".ready"
    if not ready.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not ready.is_file():
                staging = cache_root / f".smoke-fixture.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    rng = random.Random(1114)
                    seqs = {
                        name: "".join(rng.choices("ACGT", k=5000))
                        for name in ("chr1", "chr22", "chrX", "chrY")
                    }
                    write_fasta(staging / "ref.fa", seqs)
                    bam_dest = staging / "HG002.bam"
                    pysam = _get_pysam()
                    if pysam is not None:
                        header = {
                            "HD": {"VN": "1.6", "SO": "coordinate"},
                            "RG": [{"ID": "r", "SM": "HG002", "PL": "ILLUMINA"}],
                            "SQ": [{"SN": name, "LN": 5000} for name in seqs],
                        }
                        tid_map = {name: i for i, name in enumerate(seqs)}
                        unsorted = staging / "HG002.unsorted.bam"
                        qual = pysam.qualitystring_to_array("I" * 150)
                        with pysam.AlignmentFile(
                            str(unsorted), "wb", header=header
                        ) as af:
                            for chrom in ("chr1", "chr22"):
                                bases = list(seqs[chrom])
                                bases[999] = "C" if bases[999] != "C" else "A"
                                tid = tid_map[chrom]
                                for start in range(500, 4000, 10):
                                    for flag, pos, mate, size in (
                                        (99, start, start + 250, 400),
                                        (147, start + 250, start, -400),
                                    ):
                                        seg = pysam.AlignedSegment(af.header)
                                        seg.query_name = f"{chrom}_{start}"
                                        seg.flag = flag
                                        seg.reference_id = tid
                                        seg.reference_start = pos - 1
                                        seg.mapping_quality = 60
                                        seg.next_reference_id = tid
                                        seg.next_reference_start = mate - 1
                                        seg.template_length = size
                                        if pos <= 1999 < pos + 150:
                                            before = 1999 - pos
                                            read = "".join(
                                                bases[pos - 1 : 1998]
                                                + bases[2003 : pos + 154]
                                            )
                                            seg.cigar = (
                                                (0, before),
                                                (2, 5),
                                                (0, 150 - before),
                                            )
                                        else:
                                            read = "".join(bases[pos - 1 : pos + 149])
                                            seg.cigar = ((0, 150),)
                                        seg.query_sequence = read
                                        seg.query_qualities = qual
                                        seg.set_tag("RG", "r")
                                        af.write(seg)
                        pysam.sort("-o", str(bam_dest), str(unsorted))
                        unsorted.unlink(missing_ok=True)
                        pysam.index(str(bam_dest))
                    else:
                        rows = [
                            "@HD\tVN:1.6\tSO:unsorted",
                            "@RG\tID:r\tSM:HG002\tPL:ILLUMINA",
                        ]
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
                                        read = "".join(
                                            bases[pos - 1 : 1998]
                                            + bases[2003 : pos + 154]
                                        )
                                        cigar = f"{before}M5D{150 - before}M"
                                    else:
                                        read = "".join(bases[pos - 1 : pos + 149])
                                        cigar = "150M"
                                    rows.append(
                                        f"{chrom}_{start}\t{flag}\t{chrom}\t{pos}\t60\t{cigar}\t=\t{mate}\t{size}"
                                        f"\t{read}\t{'I' * len(read)}\tRG:Z:r"
                                    )
                        sam_to_bam(rows, bam_dest)
                    library = staging / "reflib"
                    library.mkdir()
                    assert install_ploidy_files(str(library))
                    if entry.exists():
                        shutil.rmtree(entry)
                    entry.mkdir(parents=True)
                    for item in staging.iterdir():
                        dest_item = entry / item.name
                        if item.is_dir():
                            shutil.copytree(item, dest_item)
                        else:
                            shutil.copy2(item, dest_item)
                    _publish_ready(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)

    dest_fixture.mkdir(parents=True, exist_ok=True)
    for item in entry.iterdir():
        if item.name.startswith(".ready"):
            continue
        dest_item = dest_fixture / item.name
        if item.is_dir():
            shutil.copytree(item, dest_item)
        else:
            shutil.copy2(item, dest_item)
    return (
        dest_fixture / "ref.fa",
        dest_fixture / "HG002.bam",
        dest_fixture / "reflib",
    )


def test_1114_slice_and_full_execute_real_realign_snp_indel(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    _pwsh_env: dict[str, str],
) -> None:
    # PowerShell starts the real CLI; expose its genome/library dependency to
    # the Python selector, which does not follow the PowerShell command chain.
    import wgsextract_cli.core.genome_library  # noqa: F401
    from tests.htslib_helpers import vcf_calls
    from wgsextract_cli.core.dependencies import get_tool_path

    if not all(get_tool_path(name) for name in ("bwa", "samtools", "bcftools")):
        pytest.skip("BWA and htslib tools required")
    if not shutil.which("pixi") or not (ROOT / ".pixi/envs/default").is_dir():
        pytest.skip("Installed default Pixi environment required")
    ref, bam, library = _cached_smoke_fixture(tmp_path_factory, tmp_path / "fixture")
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
            str(bam),
            "-ReferenceLibrary",
            str(library),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=240,
        env=_pwsh_env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((run / "evidence/summary.json").read_text(encoding="utf-8"))
    steps = {step["step"]: step for step in summary["steps"]}
    snp_calls = {}
    for part in ("slice", "full"):
        assert steps[f"{part}_realign"]["status"] == "complete"
        for kind in ("snp", "indel"):
            assert steps[f"{part}_{kind}"]["status"] == "complete"
            vcf = next((run / part / kind).glob("*.vcf.gz"))
            calls = vcf_calls(vcf)
            assert calls
            if kind == "snp":
                snp_calls[part] = calls
    assert {row[0] for row in snp_calls["slice"]} == {"chr22"}
    assert {row[0] for row in snp_calls["full"]} == {
        "chr1",
        "chr22",
    }


@pytest.mark.parametrize("failure", ["initial-write", "copy"])
def test_3155_qualification_io_failures_release_handles(tmp_path, failure):
    result = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(ROOT / "tests/powershell/qualify_30x_cleanup.ps1"),
            "-Helpers",
            str(HELPERS),
            "-Root",
            str(tmp_path),
            "-Failure",
            failure,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Expected IO failure" not in (tmp_path / "caught.txt").read_text()


@pytest.mark.skipif(
    os.name != "nt" or HOST_IS_WINDOWS_ARM64,
    reason="Qualification entry point requires native Windows x64",
)
def test_3155_summary_failure_is_reported_before_success(tmp_path):
    root = tmp_path / "run"
    result = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(ROOT / "tests/powershell/qualify_30x_summary_failure.ps1"),
            "-Script",
            str(SCRIPT),
            "-Root",
            str(root),
            "-InstallDir",
            str(tmp_path / "install"),
            "-ChildPython",
            sys.executable,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert (root / "evidence/failure.txt").is_file(), result.stdout + result.stderr
    assert (root / "evidence/summary.md").is_file(), result.stdout + result.stderr
    assert "Qualification phase complete" not in result.stdout


@pytest.mark.skipif(
    os.name != "nt" or HOST_IS_WINDOWS_ARM64,
    reason="Qualification entry point requires native Windows x64",
)
def test_3155_successful_resume_archive_excludes_stale_failure(tmp_path):
    root = tmp_path / "run"
    result = subprocess.run(
        [
            str(PWSH),
            "-NoProfile",
            "-File",
            str(ROOT / "tests/powershell/qualify_30x_summary_failure.ps1"),
            "-Script",
            str(SCRIPT),
            "-Root",
            str(root),
            "-InstallDir",
            str(tmp_path / "install"),
            "-ChildPython",
            sys.executable,
            "-ResumeSuccess",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Qualification phase complete" in result.stdout
    assert not (root / "evidence/failure.txt").exists()
    with zipfile.ZipFile(root / "evidence.zip") as archive:
        assert not any(name.endswith("failure.txt") for name in archive.namelist())
