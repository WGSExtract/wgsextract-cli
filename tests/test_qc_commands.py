"""`qc fastp`, `qc fastqc` and `qc vcf` run their tools on tiny inputs."""

import contextlib
import gzip
import io
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.cli_helpers import run_cli, run_wgsextract
from tests.htslib_helpers import needs_tools
from tests.tool_version_cache import (
    reuse_tool_versions as reuse_tool_versions,
)
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from wgsextract_cli.commands.qc import commands
from wgsextract_cli.core import dependency_checks, windows_arm64
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _fastq(path: Path, names: list[str], seed: int) -> str:
    rng = random.Random(seed)
    path.write_text(
        "".join(
            f"@{name}\n{''.join(rng.choice('ACGT') for _ in range(100))}\n+\n{'I' * 100}\n"
            for name in names
        ),
        encoding="utf-8",
    )
    return str(path)


NAMES = [f"read{i}" for i in range(10)]


def _names(fastq_gz: Path) -> list[str]:
    with gzip.open(fastq_gz, "rt", encoding="utf-8") as f:
        return [line[1:].split()[0] for i, line in enumerate(f) if i % 4 == 0]


@needs_tools("fastp")
def test_fastp_filters_a_pair_and_reports(tmp_path):
    r1 = _fastq(tmp_path / "sample_R1.fastq", NAMES, 1)
    r2 = _fastq(tmp_path / "sample_R2.fastq", NAMES, 2)
    outdir = tmp_path / "out"
    run_wgsextract(
        "qc", "fastp", "--r1", r1, "--r2", r2, "--threads", "1", "--outdir", str(outdir)
    )

    # Clean, adapter-free reads all pass, in order.
    assert _names(outdir / "sample_fp_1.fastq.gz") == NAMES
    assert _names(outdir / "sample_fp_2.fastq.gz") == NAMES
    report = json.loads((outdir / "sample_fastp.json").read_text(encoding="utf-8"))
    assert report["summary"]["before_filtering"]["total_reads"] == 20
    assert report["filtering_result"]["passed_filter_reads"] == 20
    assert (outdir / "sample_fastp.html").stat().st_size > 0


@pytest.mark.parametrize(
    ("paired", "missing"),
    [
        (False, "reads"),
        (True, "reads"),
        (False, "html"),
        (False, "json"),
        (False, "count"),
        (False, "truncated"),
    ],
)
def test_fastp_requires_fresh_outputs(tmp_path, monkeypatch, missing, paired):
    r1 = _fastq(tmp_path / "sample_R1.fq", NAMES, 1)
    r2 = _fastq(tmp_path / "sample_R2.fq", NAMES, 2) if paired else None
    stem = commands.fastp_stem(r1, r2)
    stale = tmp_path / f"{stem}_fp_{2 if paired else 1}.fastq.gz"
    stale.write_bytes(b"prior run")

    def incomplete(cmd):
        absent = {"reads": "-O" if paired else "-o", "html": "-h"}.get(missing)
        for flag in ("-o", "-O", "-h"):
            if flag in cmd and flag != absent:
                Path(cmd[cmd.index(flag) + 1]).write_bytes(b"output")
        summary = {
            "before_filtering": {} if missing == "count" else {"total_reads": 20},
            "after_filtering": {"total_reads": 20, "q30_rate": 1},
        }
        if missing != "json":
            Path(cmd[cmd.index("-j") + 1]).write_text(
                '{"summary":'
                if missing == "truncated"
                else json.dumps({"summary": summary}),
                encoding="utf-8",
            )

    monkeypatch.setattr(commands, "verify_dependencies", lambda tools: None)
    monkeypatch.setattr(commands, "log_dependency_info", lambda tools: None)
    monkeypatch.setattr(commands, "run_command", incomplete)
    args = ["qc", "fastp", "--r1", r1, "--outdir", str(tmp_path)]
    if r2:
        args.extend(["--r2", r2])
    with pytest.raises(WGSExtractError, match="fastp"):
        run_wgsextract(*args)
    assert stale.read_bytes() == b"prior run"
    if paired:
        assert not (tmp_path / f"{stem}_fp_1.fastq.gz").exists()
    assert not (tmp_path / f"{stem}_fastp.json").exists()


@needs_tools("fastp")
def test_fastp_rejects_a_file_with_no_reads(tmp_path):
    """fastp itself exits 0 on input that isn't FASTQ, reporting no reads."""
    r1 = tmp_path / "notes.fastq"
    r1.write_text("this is not a FASTQ file\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="no reads in .*notes.fastq"):
        run_wgsextract("qc", "fastp", "--r1", str(r1), "--threads", "1")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.fastq"]


@needs_tools("fastp")
def test_fastp_single_end_writes_to_wgse_beside_its_input(tmp_path):
    r1 = _fastq(tmp_path / "sample.fq", NAMES, 1)
    run_wgsextract("qc", "fastp", "--r1", r1, "--threads", "1")
    out = tmp_path / "WGSEv6"
    assert _names(out / "sample_fp_1.fastq.gz") == NAMES
    assert not (out / "sample_fp_2.fastq.gz").exists()
    assert (out / "reports" / "sample_fastp.json").is_file()


@needs_tools("fastp")
def test_1087_cli_fastp_ignores_an_unread_global_input_when_placing_outputs(
    tmp_path, capsys
):
    prior = tmp_path / "prior-kit"
    prior.mkdir()
    unused = prior / "sample.bam"
    unused.write_bytes(b"not read by fastp")
    current = tmp_path / "new-run"
    current.mkdir()
    r1 = _fastq(current / "sample.fq", NAMES, 1)
    config = tmp_path / "config.toml"
    config.write_text(
        f"input_path = {json.dumps(str(unused))}\ncpu_threads = 1\n", encoding="utf-8"
    )

    main(["--config", str(config), "--json", "qc", "fastp", "--r1", r1])

    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert _names(current / "WGSEv6" / "sample_fp_1.fastq.gz") == NAMES
    assert not (prior / "WGSEv6").exists()


def test_fastp_requires_r1():
    with pytest.raises(WGSExtractError, match="--r1 is required"):
        run_wgsextract("qc", "fastp")


def test_fastp_reports_a_missing_r2(tmp_path):
    r1 = _fastq(tmp_path / "s_1.fq", NAMES, 1)
    with pytest.raises(WGSExtractError, match="--r2"):
        run_wgsextract("qc", "fastp", "--r1", r1, "--r2", str(tmp_path / "s_2.fq"))


@needs_tools("fastp")
def test_fastp_failure_is_reported(tmp_path):
    r1 = _fastq(tmp_path / "sample.fq", NAMES, 1)
    (tmp_path / "WGSEv6" / "sample_fp_1.fastq.gz").mkdir(
        parents=True
    )  # fastp can't open its output
    with pytest.raises(WGSExtractError, match="fastp failed"):
        run_wgsextract("qc", "fastp", "--r1", r1, "--threads", "1")


@pytest.mark.parametrize(
    ("argv", "tool"),
    [
        (["fastp", "--r1"], "fastp"),
        (["fastqc", "--input"], "fastqc"),
        (["multiqc", "--input"], "multiqc"),
        (["vcf", "--input"], "bcftools"),
    ],
)
def test_qc_checks_its_tool_before_running(tmp_path, monkeypatch, argv, tool):
    monkeypatch.setattr(
        dependency_checks,
        "check_dependencies",
        lambda tools, *_a: [t for t in tools if t == tool],
    )
    monkeypatch.setattr(
        dependency_checks,
        "pixi_install_command",
        lambda _tool: "pixi install --locked -e default",
    )
    reads = _fastq(tmp_path / "s.fq", NAMES, 1)
    with pytest.raises(WGSExtractError, match=f"Missing required .*{tool}"):
        run_wgsextract("qc", *argv, reads, "--outdir", str(tmp_path / "out"))
    assert not (tmp_path / "out").exists()


@needs_tools("fastqc")
def test_fastqc_writes_its_report(tmp_path):
    reads = _fastq(tmp_path / "sample.fastq", NAMES, 1)
    outdir = tmp_path / "out"
    run_wgsextract(
        "qc", "fastqc", "--input", reads, "--threads", "1", "--outdir", str(outdir)
    )
    assert sorted(p.name for p in outdir.iterdir()) == [
        "sample_fastqc.html",
        "sample_fastqc.zip",
    ]


@needs_tools("fastqc")
def test_fastqc_failure_is_reported(tmp_path):
    bad = tmp_path / "bad.fastq"
    bad.write_text("this is not a FASTQ\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="FastQC failed"):
        run_wgsextract("qc", "fastqc", "--input", str(bad), "--threads", "1")


@pytest.mark.parametrize("command", ["fastqc", "vcf"])
def test_qc_requires_input(command):
    with pytest.raises(WGSExtractError, match="--input is required"):
        run_wgsextract("qc", command)


def _visible(folder: Path) -> list[str]:
    # Publication locks stay in the output folder, hidden.
    return sorted(
        p.name for p in folder.iterdir() if not p.name.startswith(".wgse_publish-")
    )


@pytest.fixture(scope="module")
def _paired_fastqc_cache() -> dict[str, tuple[list[str], Path, dict[str, object]]]:
    return {}


@pytest.fixture
def paired_fastqc(
    tmp_path_factory: pytest.TempPathFactory,
    _paired_fastqc_cache: dict[str, tuple[list[str], Path, dict[str, object]]],
) -> tuple[list[str], Path, dict[str, object]]:
    cached = _paired_fastqc_cache.get("run")
    if cached is None:
        root = tmp_path_factory.mktemp("paired-fastqc")
        r1 = _fastq(root / "sample_R1.fastq", NAMES, 1)
        r2 = _fastq(root / "sample_R2.fastq", NAMES, 2)
        reports = root / "reports"
        args = ["--input", r1, "--r2", r2, "--threads", "2"]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            main(["--json", "qc", "fastqc", *args, "--outdir", str(reports)])
        metrics: dict[str, object] = json.loads(stdout.getvalue())["metrics"]
        cached = (args, reports, metrics)
        _paired_fastqc_cache["run"] = cached
    return cached


@needs_tools("fastqc", "multiqc")
def test_multiqc_combines_mates_without_changing_fastqc_reports(
    tmp_path, monkeypatch, paired_fastqc
):
    from hashlib import sha256

    _, prepared, _ = paired_fastqc
    reports = tmp_path / "fastqc reports"
    reports.mkdir()
    for report in prepared.glob("*_fastqc.*"):
        shutil.copyfile(report, reports / report.name)
    before = {p.name: sha256(p.read_bytes()).hexdigest() for p in reports.iterdir()}
    home = tmp_path / "multiqc-home"
    home.mkdir()
    unexpected = tmp_path / "must-not-be-written.html"
    (home / ".multiqc_config.yaml").write_text(
        json.dumps(
            {
                "title": "Inherited QC project",
                "output_fn_name": str(unexpected),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    output = tmp_path / "combined"
    run_wgsextract("qc", "multiqc", "--input", str(reports), "--outdir", str(output))
    html = (output / "multiqc_report.html").read_text(encoding="utf-8")
    assert "sample_R1" in html and "sample_R2" in html
    assert "Inherited QC project" in html
    assert not unexpected.exists()
    assert _visible(output) == ["multiqc_report.html"]
    assert before == {
        p.name: sha256(p.read_bytes()).hexdigest() for p in reports.iterdir()
    }
    run_wgsextract("qc", "multiqc", "--input", str(reports / "sample_R1_fastqc.zip"))
    single = (reports / "multiqc_report.html").read_text(encoding="utf-8")
    assert "sample_R1" in single and "sample_R2" not in single


@needs_tools("fastqc", "multiqc")
def test_fastqc_reports_both_mates_and_merges_them_when_asked(
    tmp_path, capsys, monkeypatch, paired_fastqc
):
    """#825: the app's FastQC button ran a wrapper for R2 and MultiQC."""
    from wgsextract_cli.commands.qc import commands

    argv, reports, metrics = paired_fastqc
    assert metrics["total_sequences"] == 10
    assert metrics["r2_total_sequences"] == 10
    assert not (reports / "multiqc_report.html").exists()  # only when asked

    outdir = tmp_path / "out"
    outdir.mkdir()
    (outdir / "multiqc_report.html").write_text("an earlier report", encoding="utf-8")
    run_command = commands.run_command

    def replay_fastqc(cmd, *args, **kwargs):
        if cmd[0] != "fastqc":
            return run_command(cmd, *args, **kwargs)
        stage_at = cmd.index("--outdir") + 1
        stage = Path(cmd[stage_at])
        # Reuse the real FastQC reports generated above, but only for the reads
        # the CLI passes to the tool on this run.
        for read in cmd[stage_at + 1 :]:
            stem = f"{Path(read).stem}_fastqc"
            for extension in (".html", ".zip"):
                name = stem + extension
                shutil.copyfile(reports / name, stage / name)
        return None

    monkeypatch.setattr(commands, "run_command", replay_fastqc)
    main(["--json", "qc", "fastqc", *argv, "--outdir", str(outdir), "--multiqc"])
    result = json.loads(capsys.readouterr().out)
    assert sorted(o["role"] for o in result["outputs"]).count("fastqc_report_zip") == 2
    html = (outdir / "multiqc_report.html").read_text(encoding="utf-8")
    assert "sample_R1" in html and "sample_R2" in html


@needs_tools("multiqc")
def test_multiqc_rejects_missing_fastqc_reports_and_cleans_staging(tmp_path):
    source = tmp_path / "empty"
    source.mkdir()
    output = tmp_path / "combined"
    with pytest.raises(WGSExtractError, match="MultiQC failed"):
        run_wgsextract("qc", "multiqc", "--input", str(source), "--outdir", str(output))
    assert list(output.iterdir()) == []


def test_multiqc_requires_existing_input(tmp_path):
    with pytest.raises(WGSExtractError, match="--input is required"):
        run_wgsextract("qc", "multiqc")
    with pytest.raises(WGSExtractError, match="--input must be an existing"):
        run_wgsextract("qc", "multiqc", "--input", str(tmp_path / "missing"))


@pytest.fixture
def multiqc_stub(monkeypatch):
    from wgsextract_cli.commands.qc import commands

    monkeypatch.setattr(commands, "verify_dependencies", lambda _tools: None)
    monkeypatch.setattr(commands, "log_dependency_info", lambda _tools: None)
    monkeypatch.setattr(commands, "get_tool_path", lambda _tool: None)
    return lambda command: monkeypatch.setattr(commands, "run_command", command)


def test_multiqc_force_replaces_only_its_report_and_stays_offline(
    tmp_path, multiqc_stub
):
    report = tmp_path / "multiqc_report.html"
    report.write_text("previous", encoding="utf-8")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="already exists"):
        run_wgsextract("qc", "multiqc", "--input", str(tmp_path))

    def generate(cmd, **kwargs):
        assert {"--no-megaqc-upload", "--no-version-check", "--no-ai"} <= set(cmd)
        assert json.loads(cmd[cmd.index("--cl-config") + 1]) == {
            "ai_summary": False,
            "ai_summary_full": False,
            "no_version_check": True,
            "output_fn_name": report.name,
        }
        stage = Path(cmd[cmd.index("--outdir") + 1])
        assert kwargs["cwd"] == str(stage)
        assert kwargs["env"]["TMPDIR"] == str(stage)
        (stage / report.name).write_text("new", encoding="utf-8")

    multiqc_stub(generate)
    run_wgsextract("qc", "multiqc", "--input", str(tmp_path), "--force")
    assert report.read_text(encoding="utf-8") == "new"
    assert unrelated.read_text(encoding="utf-8") == "keep"
    assert _visible(tmp_path) == ["keep.txt", report.name]


def test_multiqc_legacy_v1_15_omits_unsupported_flags_and_disables_version_check(
    tmp_path, monkeypatch
):
    """Older system MultiQC (v1.15) lacks --no-version-check and --no-ai;
    omit unsupported flags and still disable version checks via --cl-config."""
    import sys

    from wgsextract_cli.commands.qc import commands
    from wgsextract_cli.core.pixi_tools import _join_command

    legacy_multiqc = tmp_path / "legacy_multiqc.py"
    legacy_multiqc.write_text(
        "import pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Usage: multiqc [OPTIONS]\\n--no-megaqc-upload\\n--cl-config')\n"
        "    raise SystemExit(0)\n"
        "for bad in ('--no-version-check', '--no-ai'):\n"
        "    if bad in sys.argv:\n"
        "        print(f'No such option {bad}', file=sys.stderr)\n"
        "        raise SystemExit(2)\n"
        "outdir = pathlib.Path(sys.argv[sys.argv.index('--outdir') + 1])\n"
        "name = sys.argv[sys.argv.index('--filename') + 1]\n"
        "(outdir / name).write_text('legacy-report', encoding='utf-8')\n",
        encoding="utf-8",
    )
    launcher = _join_command([sys.executable, str(legacy_multiqc)])
    monkeypatch.setattr(commands, "verify_dependencies", lambda _tools: None)
    monkeypatch.setattr(commands, "log_dependency_info", lambda _tools: None)
    monkeypatch.setattr(commands, "get_tool_path", lambda _tool: launcher)
    seen: list[list[str]] = []
    real_run = commands.run_command

    def intercept(cmd, **kwargs):
        seen.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(commands, "run_command", intercept)
    out = tmp_path / "out"
    run_wgsextract("qc", "multiqc", "--input", str(tmp_path), "--outdir", str(out))
    assert (out / "multiqc_report.html").read_text(encoding="utf-8") == "legacy-report"
    assert seen
    assert "--no-version-check" not in seen[0]
    assert "--no-ai" not in seen[0]
    assert "--no-megaqc-upload" in seen[0]
    cfg = json.loads(seen[0][seen[0].index("--cl-config") + 1])
    assert cfg["no_version_check"] is True
    assert cfg["ai_summary"] is False


def test_multiqc_flags_reprobe_when_binary_at_same_path_changes(tmp_path, monkeypatch):
    """Replacing a MultiQC launcher at the same path must invalidate the cached
    ``--help`` capability probe instead of reusing stale flags."""
    import sys

    from wgsextract_cli.commands.qc import commands
    from wgsextract_cli.core.pixi_tools import _join_command

    script = tmp_path / "fake_multiqc.py"
    modern_body = (
        "import pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Usage: multiqc\\n--no-megaqc-upload\\n--no-version-check\\n--no-ai\\n--cl-config')\n"
        "    raise SystemExit(0)\n"
        "outdir = pathlib.Path(sys.argv[sys.argv.index('--outdir') + 1])\n"
        "name = sys.argv[sys.argv.index('--filename') + 1]\n"
        "(outdir / name).write_text('modern-report', encoding='utf-8')\n"
    )
    legacy_body = (
        "import pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Usage: multiqc\\n--no-megaqc-upload\\n--cl-config')\n"
        "    raise SystemExit(0)\n"
        "for bad in ('--no-version-check', '--no-ai'):\n"
        "    if bad in sys.argv:\n"
        "        raise SystemExit(2)\n"
        "outdir = pathlib.Path(sys.argv[sys.argv.index('--outdir') + 1])\n"
        "name = sys.argv[sys.argv.index('--filename') + 1]\n"
        "(outdir / name).write_text('legacy-report', encoding='utf-8')\n"
    )
    script.write_text(modern_body, encoding="utf-8")
    launcher = _join_command([sys.executable, str(script)])
    monkeypatch.setattr(commands, "verify_dependencies", lambda _tools: None)
    monkeypatch.setattr(commands, "log_dependency_info", lambda _tools: None)
    monkeypatch.setattr(commands, "get_tool_path", lambda _tool: launcher)
    seen: list[list[str]] = []
    real_run = commands.run_command

    def intercept(cmd, **kwargs):
        seen.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(commands, "run_command", intercept)
    out1 = tmp_path / "out1"
    run_wgsextract("qc", "multiqc", "--input", str(tmp_path), "--outdir", str(out1))
    assert (out1 / "multiqc_report.html").read_text(encoding="utf-8") == "modern-report"
    assert {"--no-version-check", "--no-ai"} <= set(seen[0])

    # Replace the binary at the exact same path with a legacy v1.15-like script.
    script.write_text(legacy_body, encoding="utf-8")
    out2 = tmp_path / "out2"
    run_wgsextract("qc", "multiqc", "--input", str(tmp_path), "--outdir", str(out2))
    assert (out2 / "multiqc_report.html").read_text(encoding="utf-8") == "legacy-report"
    assert "--no-version-check" not in seen[1]
    assert "--no-ai" not in seen[1]


def test_multiqc_flags_bypass_cache_when_pixi_install_stamp_is_missing(
    tmp_path, monkeypatch
):
    """When a Pixi optional-env run command has no install stamp, capability
    probes must neither read from nor write to the cache."""
    from wgsextract_cli.commands.qc import commands
    from wgsextract_cli.core.pixi_tools import _join_command

    # Windows ARM64 refuses Pixi wrappers.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    fake_pixi = tmp_path / "pixi"
    fake_pixi.write_text("#!/bin/sh\n", encoding="utf-8")
    tool_cmd = _join_command(
        [str(fake_pixi), "run", "--no-install", "-e", "missing-env", "multiqc"]
    )
    responses = iter(
        [
            "--no-megaqc-upload\n--no-version-check\n--no-ai\n",
            "--no-megaqc-upload\n",
        ]
    )
    probes: list[list[str]] = []

    def fake_probe(cmd, **_kwargs):
        probes.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=next(responses), stderr="")

    monkeypatch.setattr(commands.subprocess, "run", fake_probe)
    assert commands._supported_multiqc_flags(tool_cmd) == (
        "--no-version-check",
        "--no-ai",
    )
    assert commands._supported_multiqc_flags(tool_cmd) == ()
    assert len(probes) == 2
    assert (
        tuple(commands._tool_command_parts(tool_cmd))
        not in commands._MULTIQC_FLAGS_CACHE
    )


def test_multiqc_failed_force_preserves_previous_report(tmp_path, multiqc_stub):
    report = tmp_path / "multiqc_report.html"
    report.write_text("previous", encoding="utf-8")

    def fail(cmd, **_kwargs):
        stage = Path(cmd[cmd.index("--outdir") + 1])
        (stage / report.name).write_text("partial", encoding="utf-8")
        raise subprocess.CalledProcessError(1, cmd)

    multiqc_stub(fail)
    with pytest.raises(WGSExtractError, match="MultiQC failed"):
        run_wgsextract("qc", "multiqc", "--input", str(tmp_path), "--force")
    assert report.read_text(encoding="utf-8") == "previous"
    assert sorted(p.name for p in tmp_path.iterdir()) == [report.name]


def test_multiqc_non_force_preserves_a_concurrently_created_report(
    tmp_path, multiqc_stub
):
    report = tmp_path / "multiqc_report.html"

    def concurrent(cmd, **_kwargs):
        report.write_text("another invocation", encoding="utf-8")
        stage = Path(cmd[cmd.index("--outdir") + 1])
        (stage / report.name).write_text("our report", encoding="utf-8")

    multiqc_stub(concurrent)
    with pytest.raises(WGSExtractError, match="already exists"):
        run_wgsextract("qc", "multiqc", "--input", str(tmp_path))
    assert report.read_text(encoding="utf-8") == "another invocation"
    assert _visible(tmp_path) == [report.name]


def test_multiqc_zero_exit_without_report_is_not_success(tmp_path, multiqc_stub):
    multiqc_stub(lambda *_args, **_kwargs: None)
    with pytest.raises(WGSExtractError, match="produced no report"):
        run_wgsextract("qc", "multiqc", "--input", str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_fastqc_zero_exit_without_report_does_not_reuse_old_reports(
    tmp_path, multiqc_stub
):
    # PR #506 review: a rerun that writes nothing must not pass on the
    # previous run's reports.
    reads = _fastq(tmp_path / "sample.fastq", NAMES, 1)
    old = [tmp_path / "sample_fastqc.html", tmp_path / "sample_fastqc.zip"]
    for path in old:
        path.write_text("previous", encoding="utf-8")
    multiqc_stub(lambda *_args, **_kwargs: None)
    with pytest.raises(WGSExtractError, match="FastQC wrote no report"):
        run_wgsextract("qc", "fastqc", "--input", reads)
    assert [path.read_text(encoding="utf-8") for path in old] == [
        "previous",
        "previous",
    ]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "sample.fastq",
        *(p.name for p in old),
    ]


@pytest.mark.parametrize(
    ("first_rel", "second_rel"),
    [
        ("lane1/sample.fastq", "lane2/sample.fastq"),
        ("lane1/Sample.fastq", "lane2/sample.fastq"),
    ],
)
def test_fastqc_rejects_colliding_paired_report_names_without_touching_existing_report(
    tmp_path, monkeypatch, first_rel, second_rel
):
    from wgsextract_cli.commands.qc import commands

    first = tmp_path / first_rel
    second = tmp_path / second_rel
    first.parent.mkdir(parents=True, exist_ok=True)
    second.parent.mkdir(parents=True, exist_ok=True)
    r1 = _fastq(first, NAMES, 1)
    r2 = _fastq(second, NAMES, 2)
    outdir = tmp_path / "out"
    outdir.mkdir()
    existing = outdir / "sample_fastqc.html"
    existing.write_text("existing-report", encoding="utf-8")
    dep_calls: list[list[str]] = []
    invoked: list[list[str]] = []
    monkeypatch.setattr(
        commands, "log_dependency_info", lambda tools: dep_calls.append(list(tools))
    )
    monkeypatch.setattr(
        commands, "run_command", lambda cmd, **_kwargs: invoked.append(list(cmd))
    )

    with pytest.raises(WGSExtractError, match="would both write"):
        run_wgsextract(
            "qc",
            "fastqc",
            "--input",
            r1,
            "--r2",
            r2,
            "--threads",
            "1",
            "--outdir",
            str(outdir),
        )

    assert dep_calls == []
    assert invoked == []
    assert existing.read_text(encoding="utf-8") == "existing-report"


def _vcf(path: Path) -> str:
    text = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t50\tPASS\t.\n"
        "chr1\t200\t.\tC\tT\t50\tPASS\t.\n"
        "chr1\t300\t.\tGTT\tG\t50\tPASS\t.\n"
    )
    return fast_bgzip_index_text(path.with_suffix(".vcf.gz"), text)


@needs_tools("bcftools", "bgzip", "tabix")
def test_vcf_qc_writes_bcftools_stats(tmp_path):
    vcf = _vcf(tmp_path / "sample.vcf")
    outdir = tmp_path / "out"
    run_wgsextract("qc", "vcf", "--input", vcf, "--outdir", str(outdir))
    stats = (outdir / "sample.vcf.gz.vcfstats.txt").read_text(encoding="utf-8")
    assert "number of SNPs:\t2" in stats
    assert "number of indels:\t1" in stats


@needs_tools("bcftools")
def test_vcf_qc_failure_is_reported(tmp_path):
    bad = tmp_path / "bad.vcf"
    bad.write_text("not a vcf\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="VCF stats failed"):
        run_wgsextract("qc", "vcf", "--input", str(bad))


@needs_tools("bcftools")
def test_vcf_qc_failure_leaves_no_partial_report(tmp_path):
    bad = tmp_path / "bad.vcf"
    bad.write_text("not a vcf\n", encoding="utf-8")
    with pytest.raises(WGSExtractError):
        run_wgsextract("qc", "vcf", "--input", str(bad))
    assert not (tmp_path / "bad.vcf.vcfstats.txt").exists()
    assert not (tmp_path / "WGSEv6" / "bad.vcf.vcfstats.txt").exists()


@needs_tools("fastqc")
def test_fastqc_warns_when_the_input_has_no_reads(tmp_path, capsys):
    # #352: FastQC exits 0 on an empty FASTQ, which looked like a good report.
    empty = tmp_path / "empty.fastq"
    empty.write_text("", encoding="utf-8")
    main(
        [
            "--json",
            "qc",
            "fastqc",
            "--input",
            str(empty),
            "--threads",
            "1",
            "--outdir",
            str(tmp_path),
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert [w["code"] for w in result["warnings"]] == ["no_reads"]


def test_vcf_qc_rejects_an_option_for_a_different_engine(tmp_path):
    from wgsextract_cli.api import QcVcfParams
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="--extra-vcf requires --engine variantqc"):
        QcVcfParams(input=tmp_path / "sample.vcf", extra_vcf=(tmp_path / "other.vcf",))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"bins": True},
        {"with_bins": True},
        {"wes": True},
        {"status": True},
        {"by": "panel.bed"},
    ],
)
def test_qc_coverage_quick_rejects_incompatible_flags(tmp_path, kwargs):
    from wgsextract_cli.api import QcCoverageParams
    from wgsextract_cli.core.utils import UsageError

    if "by" in kwargs:
        kwargs = {"by": tmp_path / "panel.bed"}
    with pytest.raises(UsageError, match="--quick can't be combined"):
        QcCoverageParams(input=tmp_path / "sample.bam", quick=True, **kwargs)


def test_vcf_convert_params_defaults_and_rejects_unknown_format(tmp_path):
    from wgsextract_cli.api import VcfConvertParams
    from wgsextract_cli.core.utils import UsageError

    params = VcfConvertParams(vcf_input=tmp_path / "sample.g.vcf.gz")
    assert params.to == "vcf"
    with pytest.raises(UsageError, match="to"):
        VcfConvertParams(vcf_input=tmp_path / "sample.g.vcf.gz", to="bcf")  # type: ignore[arg-type]


@needs_tools("fastp")
@pytest.mark.parametrize(
    ("paired", "contents"),
    [
        (False, "passing"),
        (False, "filtered"),
        (False, "empty"),
        (True, "filtered"),
        (True, "empty"),
    ],
)
def test_fastp_read_count_edges(tmp_path, paired, contents):
    paths = [tmp_path / "sample_R1.fq"]
    if paired:
        paths.append(tmp_path / "sample_R2.fq")
    for number, path in enumerate(paths):
        if contents == "passing":
            _fastq(path, NAMES, number)
        elif contents == "filtered":
            path.write_text("@short\nACGT\n+\nIIII\n", encoding="utf-8")
        else:
            path.touch()
    outdir = tmp_path / "out"
    args = [
        "qc",
        "fastp",
        "--r1",
        str(paths[0]),
        "--threads",
        "1",
        "--outdir",
        str(outdir),
    ]
    if paired:
        args.extend(["--r2", str(paths[1])])
    if contents == "empty":
        with pytest.raises(WGSExtractError, match="no reads in"):
            run_wgsextract(*args)
        assert not list(outdir.glob("*"))
        return
    run_wgsextract(*args)
    stem = "sample" if paired else "sample_R1"
    report = json.loads((outdir / f"{stem}_fastp.json").read_text())
    expected = len(NAMES) * len(paths) if contents == "passing" else 0
    assert report["summary"]["after_filtering"]["total_reads"] == expected
    for mate in range(1, len(paths) + 1):
        output = outdir / f"{stem}_fp_{mate}.fastq.gz"
        assert output.is_file()
        assert _names(output) == (NAMES if contents == "passing" else [])
    assert (outdir / f"{stem}_fastp.html").stat().st_size > 0


@needs_tools("fastp")
@pytest.mark.parametrize(
    ("paired", "character"),
    [
        pytest.param(False, '"', id="quote-single"),
        pytest.param(True, '"', id="quote-paired"),
        pytest.param(False, "\\", id="backslash"),
        pytest.param(False, "\n", id="newline"),
        pytest.param(
            False,
            b"\xff",
            id="non-utf8",
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="Linux byte filename"
            ),
        ),
    ],
)
def test_fastp_paths_with_json_metacharacters(tmp_path, paired, character):
    if os.name == "nt":
        pytest.skip("quotes and backslashes are not Windows filename characters")
    if isinstance(character, bytes):
        character = os.fsdecode(character)
    r1 = _fastq(tmp_path / f"sample{character}_R1.fq", NAMES, 1)
    outdir = tmp_path / "out"
    args = ["qc", "fastp", "--r1", r1, "--threads", "1", "--outdir", str(outdir)]
    r2 = None
    if paired:
        r2 = _fastq(tmp_path / f"sample{character}_R2.fq", NAMES, 2)
        args.extend(["--r2", r2])
    # A byte filename must cross the real CLI's encoding boundary, not leak raw
    # surrogates from in-process log records into xdist's UTF-8 report transport.
    code, stdout, stderr = run_cli(["--debug", *args])
    assert code == 0, repr((stdout, stderr))
    stem = commands.fastp_stem(r1, r2)
    report = json.loads((outdir / f"{stem}_fastp.json").read_text())
    assert report["summary"]["after_filtering"]["total_reads"] == len(NAMES) * (
        2 if paired else 1
    )
    assert r1 in report["command"]
    assert _names(outdir / f"{stem}_fp_1.fastq.gz") == NAMES
    if paired:
        assert _names(outdir / f"{stem}_fp_2.fastq.gz") == NAMES


def test_fastp_command_repair_writes_lf_json(tmp_path):
    path = tmp_path / "fastp.json"
    path.write_bytes(
        b'{\r\n\t"summary": {"before_filtering": {"total_reads": 1}, '
        b'"after_filtering": {"total_reads": 1, "q30_rate": 0.9}},\r\n'
        b'\t"command": "fastp -i sample"quote.fq"\r\n}\r\n'
    )

    assert commands._fastp_summary(str(path)) == {
        "reads_before_filtering": 1,
        "reads_after_filtering": 1,
        "q30_rate_after_filtering": 0.9,
    }
    repaired = path.read_bytes()
    assert b"\r" not in repaired
    assert repaired.endswith(b"\n")
    assert json.loads(repaired)["command"] == 'fastp -i sample"quote.fq'


@pytest.mark.parametrize(
    "report",
    [
        '{"summary":',
        '{"summary": {},\n\t"command": "unterminated',
        '{"summary": broken,\n\t"command": "bad"quote"\n}',
        '{"summary": broken,\n\t"command": "line\nbreak"\n}',
        '{"summary": {},\n\t"command": "line\nbreak',
    ],
)
def test_fastp_command_repair_does_not_accept_truncated_reports(tmp_path, report):
    path = tmp_path / "fastp.json"
    path.write_text(report)
    assert commands._fastp_summary(str(path)) == {}


@needs_tools("fastp")
@pytest.mark.parametrize(
    ("extension", "tail"),
    [(".fastq", ""), (".fastq.bgz", ".fastq"), (".fq.bgzf", ".fq")],
)
def test_fastp_run_local_pairs_publish_distinct_outputs(tmp_path, extension, tail):
    outdir = tmp_path / "out"
    for run in ("R1", "R2"):
        r1 = _fastq(tmp_path / f"run.{run}.sample_1{extension}", NAMES, 1)
        r2 = _fastq(tmp_path / f"run.{run}.sample_2{extension}", NAMES, 2)
        run_wgsextract(
            "qc",
            "fastp",
            "--r1",
            r1,
            "--r2",
            r2,
            "--threads",
            "1",
            "--outdir",
            str(outdir),
        )
    for run in ("R1", "R2"):
        stem = f"run.{run}.sample{tail}"
        assert _names(outdir / f"{stem}_fp_1.fastq.gz") == NAMES
        assert _names(outdir / f"{stem}_fp_2.fastq.gz") == NAMES
        report = json.loads((outdir / f"{stem}_fastp.json").read_text())
        assert report["filtering_result"]["passed_filter_reads"] == 20
        assert (outdir / f"{stem}_fastp.html").stat().st_size > 0


@needs_tools("fastp")
@pytest.mark.parametrize("extension", [".fastq", ".fa", ".txt"])
def test_fastp_keeps_explicit_replicate_and_pretrimmed_names(tmp_path, extension):
    outdir = tmp_path / "out"
    for r1_name, r2_name in [
        ("s_R1_rep_1", "s_R2_rep_1"),
        ("s_R1_rep_2", "s_R2_rep_2"),
        ("s_R1.trimmed_val_1", "s_R2.trimmed_val_2"),
    ]:
        if extension != ".fastq" and not r1_name.endswith("trimmed_val_1"):
            continue
        r1 = _fastq(tmp_path / f"{r1_name}{extension}", NAMES, 1)
        r2 = _fastq(tmp_path / f"{r2_name}{extension}", NAMES, 2)
        run_wgsextract(
            "qc",
            "fastp",
            "--r1",
            r1,
            "--r2",
            r2,
            "--threads",
            "1",
            "--outdir",
            str(outdir),
        )
    expected_stems = (
        ("s_rep_1", "s_rep_2", "s.trimmed_val_1")
        if extension == ".fastq"
        else ("s.trimmed_val_1",)
    )
    for expected in expected_stems:
        assert _names(outdir / f"{expected}_fp_1.fastq.gz") == NAMES
        assert _names(outdir / f"{expected}_fp_2.fastq.gz") == NAMES
        report = json.loads((outdir / f"{expected}_fastp.json").read_text())
        assert report["filtering_result"]["passed_filter_reads"] == 20
        assert (outdir / f"{expected}_fastp.html").stat().st_size > 0
