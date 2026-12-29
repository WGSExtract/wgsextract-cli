import argparse
import hashlib
import json
import os
import shlex
import shutil
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextvars import Context
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.fake_tool_launchers import (
    python_tool,
    require_bare_name_fakes,
)
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.in_process_cli import (
    _is_wgsextract_cli_command,
    run_cli_in_process,
    spawn_cli_in_process,
    spawn_hooks_context,
)
from tests.htslib_helpers import needs_tools
from tests.microarray_template_cache import (
    packaged_templates as packaged_templates,
)
from tests.tool_version_cache import cached_tool_version, install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api import CancelToken
from wgsextract_cli.api.dev import DevBenchmarkParams
from wgsextract_cli.api.dev import benchmark as run_benchmark
from wgsextract_cli.commands.dev import benchmark as _benchmark_entry
from wgsextract_cli.commands.dev.benchmark import core as _benchmark_core
from wgsextract_cli.commands.dev.benchmark import datasets as _benchmark_datasets
from wgsextract_cli.commands.dev.benchmark import environment as _benchmark_environment
from wgsextract_cli.commands.dev.benchmark import execution as _benchmark_execution
from wgsextract_cli.commands.dev.benchmark import fixtures as _benchmark_fixtures
from wgsextract_cli.commands.dev.benchmark import heavy as _benchmark_heavy
from wgsextract_cli.commands.dev.benchmark import machine as _benchmark_machine
from wgsextract_cli.commands.dev.benchmark import qc as _benchmark_qc
from wgsextract_cli.commands.dev.benchmark import reports as _benchmark_reports
from wgsextract_cli.commands.dev.benchmark import setup as _benchmark_setup
from wgsextract_cli.core import benchmark_models as _benchmark_models
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.runtime import default_thread_tuning_profile


class _ModuleGroup:
    def __init__(self, *modules):
        object.__setattr__(self, "_modules", modules)

    def __getattr__(self, name):
        for module in self._modules:
            if hasattr(module, name):
                return getattr(module, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        # pytest 9.2's monkeypatch can't undo a patch made through this
        # proxy, which leaked into later tests; patch the defining module.
        raise TypeError(f"patch {name!r} on the module that uses it")


benchmark = _ModuleGroup(
    _benchmark_entry,
    _benchmark_models,
    _benchmark_execution,
    _benchmark_qc,
    _benchmark_fixtures,
    _benchmark_heavy,
    _benchmark_datasets,
    _benchmark_environment,
    _benchmark_machine,
    _benchmark_reports,
    _benchmark_setup,
    _benchmark_core,
)


def test_benchmark_suite_defaults_to_heavy() -> None:
    from wgsextract_cli.cli.registration import dev as dev_registration

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    dev_registration.register(subparsers, argparse.ArgumentParser(add_help=False))

    args = parser.parse_args(["dev", "benchmark"])

    assert args.suite == "heavy"


def test_benchmark_accepts_build_aliases() -> None:
    from wgsextract_cli.cli.registration import dev as dev_registration

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    dev_registration.register(subparsers, argparse.ArgumentParser(add_help=False))

    assert (
        parser.parse_args(["dev", "benchmark", "--build", "GRCh37"]).build == "GRCh37"
    )
    assert (
        parser.parse_args(["dev", "benchmark", "--build", "hs38d1"]).build == "hs38d1"
    )


def test_benchmark_accepts_real_coverage_dataset_tags() -> None:
    from wgsextract_cli.cli.registration import dev as dev_registration

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    dev_registration.register(subparsers, argparse.ArgumentParser(add_help=False))

    assert (
        parser.parse_args(["dev", "benchmark", "--dataset", "real-1x"]).dataset
        == "real-1x"
    )
    assert (
        parser.parse_args(["dev", "benchmark", "--dataset", "real-30x"]).dataset
        == "real-30x"
    )


@pytest.mark.parametrize(
    ("build", "expected_ploidy"),
    [
        ("hg19", "GRCh37"),
        ("hg37", "GRCh37"),
        ("GRCh37", "GRCh37"),
        ("hs37d5", "GRCh37"),
        ("hg38", "GRCh38"),
        ("GRCh38", "GRCh38"),
        ("hs38DH", "GRCh38"),
        ("hs38d1", "GRCh38"),
        # #1334: T2T's PARs aren't GRCh38's, so it gets no preset.
        ("t2t", None),
    ],
)
def test_benchmark_ploidy_preset_aliases(
    build: str, expected_ploidy: str | None
) -> None:
    assert benchmark.ploidy_preset(build) == expected_ploidy


def test_benchmark_download_rejects_non_http_url(tmp_path: Path, monkeypatch) -> None:
    def fail_urlopen(*_args, **_kwargs):
        raise AssertionError("urlopen should not be called for non-HTTP URLs")

    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(downloads, "urlopen", fail_urlopen)

    with pytest.raises(ValueError, match="Unsupported benchmark dataset URL scheme"):
        benchmark._download_file("file:///tmp/dataset.zip", tmp_path / "dataset.zip")


def test_benchmark_download_error_redacts_url_query(
    tmp_path: Path, monkeypatch
) -> None:
    def fail_urlopen(*_args, **_kwargs):
        raise OSError("network unavailable")

    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(downloads, "urlopen", fail_urlopen)

    with pytest.raises(benchmark.WGSExtractError) as excinfo:
        benchmark._download_file(
            "https://example.test/dataset.zip?token=secret",
            tmp_path / "dataset.zip",
        )

    message = str(excinfo.value)
    assert "dataset.zip" in message
    assert "token=secret" not in message


def test_benchmark_result_names_include_cli_command_labels() -> None:
    assert (
        benchmark._name_with_command_label(
            "Reference N-base counting",
            ["ref", "check", "--count-ns", "--ref", "ref.fa"],
        )
        == "Reference N-base counting [ref check]"
    )
    assert (
        benchmark._name_with_command_label(
            "Microarray CombinedKit generation",
            ["microarray", "make", "--input", "sample.bam"],
        )
        == "Microarray CombinedKit generation [microarray make]"
    )
    assert (
        benchmark._name_with_command_label(
            "BAM metadata and sequencing metrics",
            ["inspect", "--detailed", "--input", "sample.bam"],
            "inspect --detailed",
        )
        == "BAM metadata and sequencing metrics [inspect --detailed]"
    )


def test_cpu_frequency_handles_psutil_exception(monkeypatch) -> None:
    def raise_cpu_freq_error():
        raise RuntimeError("cpu frequency unavailable")

    monkeypatch.setattr(
        benchmark.psutil, "cpu_freq", raise_cpu_freq_error, raising=False
    )

    assert benchmark._cpu_frequency() is None


pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

needs_benchmark_tools = needs_tools("samtools", "bcftools", "bgzip", "tabix", "bwa")


@pytest.fixture(autouse=True)
def _cache_benchmark_env_tool_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    # environment.py imports get_tool_version by value; patch that binding too
    # so repeated external-tool summaries reuse fingerprinted probes.
    monkeypatch.setattr(_benchmark_environment, "get_tool_version", cached_tool_version)


_SLEEP_BIN = shutil.which("sleep")
_MV_BIN = shutil.which("mv")


@needs_benchmark_tools
def test_cancelling_a_running_step_stops_its_child_and_removes_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#478, #1834: a cancel mid-step kills the CLI child and deletes the run."""
    marker = tmp_path / "child.pid"
    pending_marker = marker.with_suffix(".pending")
    if sys.platform != "win32" and _SLEEP_BIN is not None and _MV_BIN is not None:
        bindir = tmp_path / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        launcher = bindir / "python"
        launcher.write_text(
            "#!/bin/sh\n"
            'if [ "$1" != "-m" ] || [ "$2" != "wgsextract_cli.main" ]; then\n'
            f'  exec {shlex.quote(sys.executable)} "$@"\n'
            "fi\n"
            f'printf "%s" "$$" > {shlex.quote(str(pending_marker))}\n'
            f"{shlex.quote(_MV_BIN)} {shlex.quote(str(pending_marker))} {shlex.quote(str(marker))}\n"
            f"exec {shlex.quote(_SLEEP_BIN)} 60\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
    else:
        launcher = python_tool(tmp_path / "bin", "python", f"""
import os, sys, time
from pathlib import Path

if sys.argv[1:3] != ["-m", "wgsextract_cli.main"]:
    os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
Path({str(pending_marker)!r}).write_text(str(os.getpid()))
os.replace({str(pending_marker)!r}, {str(marker)!r})
time.sleep(60)
""")  # fmt: skip
    monkeypatch.setattr(sys, "executable", str(launcher))
    token = CancelToken()

    def cancel_once_the_child_runs() -> None:
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.02)
        token.cancel()

    watcher = threading.Thread(target=cancel_once_the_child_runs)
    watcher.start()
    started = time.monotonic()
    result = run_benchmark(
        DevBenchmarkParams(outdir=tmp_path / "o", profile="smoke", suite="core"),
        cancel=token,
        check=False,
    )
    watcher.join()

    assert marker.exists(), "the step's child never started"
    assert (result.status, result.exit_code) == ("cancelled", 130)
    assert time.monotonic() - started < 30
    assert list((tmp_path / "o" / "runs").iterdir()) == []
    pid = int(marker.read_text(encoding="utf-8"))
    # Windows can still report a PID after the process has terminated.
    deadline = time.monotonic() + 5
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not psutil.pid_exists(pid), f"benchmark child PID {pid} did not disappear"


@dataclass
class BenchmarkRun:
    stdout: str
    run_dir: Path

    @property
    def document(self) -> dict[str, Any]:
        document: dict[str, Any] = json.loads(
            (self.run_dir / "benchmark_results.json").read_text(encoding="utf-8")
        )
        return document

    @property
    def results(self) -> dict[str, dict[str, Any]]:
        return {result["slug"]: result for result in self.document["results"]}


def _install_file_stdin_cli_hook(mp: pytest.MonkeyPatch) -> None:
    """Run file-backed stdin CLI pipe steps (e.g. reads/vcf repair) in-process."""
    prev_spawn = process_registry.ProcessRegistry.spawn

    def hooked_spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> Any:
        cmd = [os.fspath(part) for part in command]
        stdin = kwargs.get("stdin")
        if (
            threading.current_thread() is threading.main_thread()
            and stdin is not None
            and hasattr(stdin, "fileno")
            and _is_wgsextract_cli_command(cmd)
        ):
            env: Mapping[str, str] | None = kwargs.get("env")
            cwd: str | os.PathLike[str] | None = kwargs.get("cwd")
            text = bool(kwargs.get("text") or kwargs.get("encoding"))
            saved_stdin = sys.stdin
            saved_fd0 = os.dup(0)
            was_inheritable = os.get_inheritable(0)
            try:
                stdin.flush()
                os.dup2(stdin.fileno(), 0)
                sys.stdin = os.fdopen(
                    os.dup(0), "r", encoding="utf-8", errors="replace"
                )
                try:
                    return spawn_cli_in_process(
                        cmd[3:],
                        stdin=None,
                        stdout=kwargs.get("stdout"),
                        stderr=kwargs.get("stderr"),
                        env=env,
                        cwd=cwd,
                        text=text,
                        command=cmd,
                    )
                finally:
                    sys.stdin.close()
            finally:
                os.dup2(saved_fd0, 0, inheritable=was_inheritable)
                os.close(saved_fd0)
                sys.stdin = saved_stdin
        return prev_spawn(self, key, command, **kwargs)

    mp.setattr(process_registry.ProcessRegistry, "spawn", hooked_spawn)


def _benchmark(outdir: Path, *argv: str, packaged_templates: Context) -> BenchmarkRun:
    """A real smoke benchmark on generated data, as the user runs it."""
    cli_argv = [
        "dev",
        "benchmark",
        "--profile",
        "smoke",
        "--dataset",
        "fake",
        "--outdir",
        str(outdir),
        *argv,
    ]
    original_spawn = process_registry.ProcessRegistry.spawn
    with (
        spawn_hooks_context(in_process_cli=True, cache_bwa_index=True),
        pytest.MonkeyPatch.context() as mp,
    ):
        install_tool_version_cache(mp)
        install_fast_samtools_collate(mp)
        _install_file_stdin_cli_hook(mp)
        mp.setattr(_benchmark_environment, "get_tool_version", cached_tool_version)
        returncode, stdout, stderr = packaged_templates.run(
            run_cli_in_process, cli_argv
        )
    assert process_registry.ProcessRegistry.spawn is original_spawn
    assert returncode == 0, stdout + stderr
    (run_dir,) = (outdir / "runs").iterdir()
    return BenchmarkRun(stdout, run_dir)


def _session_benchmark(
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
    *argv: str,
    packaged_templates: Context,
) -> BenchmarkRun:
    """Run one smoke benchmark per pytest session, shared across xdist workers."""
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        return _benchmark(
            tmp_path_factory.mktemp(name),
            *argv,
            packaged_templates=packaged_templates,
        )
    base = tmp_path_factory.getbasetemp().parent / "benchmark-session" / name
    complete = base / "complete"
    stdout_path = base / "stdout.txt"

    def load() -> BenchmarkRun:
        (run_dir,) = (base / "runs").iterdir()
        return BenchmarkRun(stdout_path.read_text(encoding="utf-8"), run_dir)

    if complete.is_file():
        return load()
    base.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(f"{base}.lock"):
        if complete.is_file():
            return load()
        if base.exists():
            shutil.rmtree(base)
        base.mkdir(parents=True)
        run = _benchmark(base, *argv, packaged_templates=packaged_templates)
        pending_stdout = base / ".stdout.txt.tmp"
        pending_stdout.write_text(run.stdout, encoding="utf-8")
        os.replace(pending_stdout, stdout_path)
        pending_complete = base / ".complete.tmp"
        pending_complete.write_text("ok\n", encoding="utf-8")
        os.replace(pending_complete, complete)
        return run


@pytest.fixture(scope="module")
def core_run(
    tmp_path_factory: pytest.TempPathFactory, packaged_templates: Context
) -> BenchmarkRun:
    return _session_benchmark(
        tmp_path_factory,
        "core",
        "--suite",
        "core",
        "--region",
        "chrX",
        packaged_templates=packaged_templates,
    )


@pytest.fixture(scope="module")
def heavy_run(
    tmp_path_factory: pytest.TempPathFactory,
    packaged_templates: Context,
) -> BenchmarkRun:
    return _session_benchmark(
        tmp_path_factory,
        "heavy",
        "--threads",
        "1",
        "--region",
        "chrM:1-9000",
        packaged_templates=packaged_templates,
    )


@needs_benchmark_tools
def test_benchmark_prints_machine_progress_and_base_file_size(
    core_run: BenchmarkRun,
) -> None:
    stdout = core_run.stdout
    assert f"Cores: {psutil.cpu_count(logical=False)} physical / " in stdout
    samtools = next(
        tool
        for tool in core_run.document["metadata"]["external_tools"]
        if tool["name"] == "samtools"
    )
    assert samtools["status"] == "active"
    assert f"{samtools['runtime']}: {samtools['path']}" in stdout
    # The thread policy the user didn't override: this machine's default.
    tuning = default_thread_tuning_profile()
    assert f"Threads: {tuning.label}" in stdout
    assert f"Policy: {tuning.reason}" in stdout

    base = core_run.run_dir / "dataset" / "fake.bam"
    (base_line,) = [
        line for line in stdout.splitlines() if "Benchmark base file:" in line
    ]
    assert str(base) in base_line
    assert f"({base.stat().st_size:,} bytes)" in base_line

    # One progress line per step, each PASS, then the summary.
    results = core_run.document["results"]
    assert results and {r["status"] for r in results} == {"PASS"}
    for result in results:
        assert stdout.count(result["name"]) == 1
    assert f"Passed: {len(results)} | Failed: 0 | Skipped: 0" in stdout
    assert "Suite: core" in stdout


@needs_benchmark_tools
def test_issue_856_smoke_benchmark_calls_sparse_sex_chromosomes_with_explicit_ploidy(
    core_run: BenchmarkRun,
) -> None:
    results = core_run.results
    for step in ("08-vcf-snp", "09-vcf-indel", "10-microarray"):
        assert results[step]["status"] == "PASS"
        assert all(Path(path).is_file() for path in results[step]["expected_outputs"])
    info_path = next(core_run.run_dir.glob("steps/info/manifests/*.wgse_info.json"))
    assert json.loads(info_path.read_text(encoding="utf-8"))["gender"] == "Unknown"


@needs_benchmark_tools
def test_heavy_suite_adds_processing_steps_on_the_aligned_bam_and_region(
    heavy_run: BenchmarkRun, core_run: BenchmarkRun
) -> None:
    heavy = heavy_run.results
    assert "Suite: heavy" in heavy_run.stdout
    assert "Policy: explicit --threads override" in heavy_run.stdout
    assert {r["status"] for r in heavy.values()} <= {"PASS", "SKIP"}
    # The core suite's steps, then the heavy ones, among them the commands that
    # only run locally.
    extra = heavy.keys() - core_run.results.keys()
    assert core_run.results.keys() < heavy.keys()
    assert {"12a-ref-count-ns", "12b-ref-verify", "17a-analyze-batch-fixture",
            "17b-analyze-batch-gen", "18a-repair-fixtures", "18b-repair-ftdna-bam",
            "18c-repair-ftdna-vcf"} <= extra  # fmt: skip
    step_numbers = [r["slug"].split("-", 1)[0] for r in heavy_run.document["results"]]
    assert len(step_numbers) == len(set(step_numbers))

    # Heavy steps read the aligned BAM and SNP calls, over the chosen region.
    aligned = heavy["04-fastq-align"]["expected_outputs"][0]
    assert Path(aligned).name == "benchmark_aligned.bam"
    assert aligned in heavy["14f-custom-extract"]["command"]
    assert "chrM:1-9000" in heavy["14f-custom-extract"]["command"]
    snps = next(
        p for p in heavy["08-vcf-snp"]["expected_outputs"] if p.endswith(".vcf.gz")
    )
    assert snps in heavy["16a-vcf-filter"]["command"]
    # contract: --threads reaches every step.
    for result in heavy.values():
        if result["command"] and "wgsextract_cli.main" in result["command"]:
            assert result["command"][-2:] == ["--threads", "1"], result["slug"]


def test_command_region_expands_whole_contig_region(tmp_path: Path) -> None:
    ref = tmp_path / "mini.fa"
    Path(str(ref) + ".fai").write_text("20\t1000\t4\t80\t81\n", encoding="utf-8")

    assert benchmark._command_region("20", ref) == "20:1-1000"
    assert benchmark._command_region("20:10-20", ref) == "20:10-20"
    assert benchmark._command_region(None, ref) is None


def test_target_ranges_match_mito_aliases() -> None:
    assert benchmark._target_ranges([("chrM", 16569)], "MT:10-20") == [("chrM", 10, 20)]
    assert benchmark._target_ranges([("MT", 16569)], "chrM") == [("MT", 1, 16569)]


def test_normalize_region_for_ref_matches_chr_prefix(tmp_path: Path) -> None:
    ref = tmp_path / "grch38.fa"
    Path(str(ref) + ".fai").write_text(
        "chr20\t1000\t6\t80\t81\nchrM\t16569\t1020\t80\t81\n", encoding="utf-8"
    )

    assert benchmark._normalize_region_for_ref("20", ref) == "chr20"
    assert benchmark._normalize_region_for_ref("20:10-20", ref) == "chr20:10-20"
    assert benchmark._normalize_region_for_ref("MT", ref) == "chrM"


def test_direct_real_dataset_manifest_marks_region_safe(tmp_path: Path) -> None:
    spec = benchmark.REAL_BENCHMARK_DATASETS["real-30x"]
    ref = tmp_path / "ref.fa"
    bam = tmp_path / "sample.cram"
    bai = tmp_path / "sample.cram.crai"
    ref.write_text(">chrM\nACGT\n", encoding="utf-8")
    bam.write_bytes(b"cram")
    bai.write_bytes(b"index")

    benchmark._write_direct_dataset_manifest(
        spec,
        tmp_path,
        {"ref": ref, "bam": bam, "bam_index": bai},
    )

    dataset = benchmark._load_real_benchmark_dataset(tmp_path)

    assert dataset.dataset_id == spec.dataset_id
    assert dataset.region_safe is True
    assert dataset.bam == bam


@pytest.mark.parametrize(
    ("build", "region", "expected"),
    [
        ("hg19", "chrM", "MT"),
        ("hg37", "chr20:1-100", "20:1-100"),
        ("hg38", "MT", "chrM"),
        ("t2t", "20", "chr20"),
        ("hg38", None, None),
    ],
)
def test_normalize_region_for_fake_data(build, region, expected) -> None:
    assert benchmark._normalize_region_for_fake_data(region, build) == expected


def test_windows_ram_speed_comes_from_powershell_cim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_bare_name_fakes()
    log = tmp_path / "powershell.json"
    python_tool(tmp_path, "powershell", f"""
import json, sys
open({str(log)!r}, "w").write(json.dumps(sys.argv[1:]))
print("3200\\n3200\\n\\n2667")
""")  # fmt: skip
    python_tool(tmp_path, "wmic", "raise SystemExit('wmic is gone')")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(benchmark.platform, "system", lambda: "Windows")

    assert benchmark._ram_speed() == "3200, 2667 MT/s"
    # contract: wmic is removed from recent Windows 11; CIM replaces it.
    assert (
        "Get-CimInstance Win32_PhysicalMemory"
        in json.loads(log.read_text(encoding="utf-8"))[-1]
    )


def test_dataset_zip_sha256_is_verified(tmp_path: Path) -> None:
    zip_path = tmp_path / "dataset.zip"
    zip_path.write_bytes(b"zip")
    digest = hashlib.sha256(b"zip").hexdigest()
    args = benchmark.BenchmarkJob(dataset_zip=zip_path, dataset_sha256=digest)

    assert benchmark._real_dataset_zip_path(args, tmp_path) == zip_path.resolve()
    args = replace(args, dataset_sha256="0" * 64)
    with pytest.raises(benchmark.WGSExtractError, match="SHA256 mismatch"):
        benchmark._real_dataset_zip_path(args, tmp_path)


def test_benchmark_ignores_configured_output_file_before_dispatch(
    tmp_path, monkeypatch
):
    from tests.fakes.in_process_cli import run_cli_in_process
    from wgsextract_cli.commands.dev.benchmark import runner

    configured = tmp_path / "not-a-directory"
    configured.write_text("keep")
    config = tmp_path / "config.toml"
    config.write_text(f'output_directory = "{configured.as_posix()}"\n')
    monkeypatch.chdir(tmp_path)
    observed = []
    monkeypatch.setattr(
        runner, "run_benchmark", lambda params, **kwargs: observed.append(params)
    )
    code, _, stderr = run_cli_in_process(
        ["dev", "benchmark", "--profile", "smoke", "--config", str(config)]
    )
    assert code == 0, stderr
    assert runner._benchmark_root(observed[0]) == tmp_path / "out" / "benchmark"
    assert configured.read_text() == "keep"
