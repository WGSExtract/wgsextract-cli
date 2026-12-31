"""`wgsextract vep [run]` against a fake `vep` on PATH that logs its command
line and writes what VEP would (a bgzipped copy of its input, or a text table)."""

import json
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.fake_tool_launchers import python_tool
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_htslib,
    sam_to_bam,
    vcf_calls,
    write_fasta,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser
from tests.vep_pgs_helpers import (
    FakeVepTarget,
    InProcessVepDispatcher,
    bgzip_index_fast,
    shared_basetemp_cache,
)
from wgsextract_cli import api
from wgsextract_cli.api import AnnotateVepParams
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _install_guarded_fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install fast_htslib_queries for real bcftools/tabix queries while bypassing
    --version probes and non-htslib tools, and filtering pid <= 0 at terminate_trees."""
    from wgsextract_cli.core import utils as core_utils

    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    for mod in list(sys.modules.values()):
        if getattr(mod, "terminate_trees", None) is real_terminate:
            monkeypatch.setattr(mod, "terminate_trees", _safe_terminate)

    allowed_exes: set[Path] = set()
    for tool_name in ("bcftools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and Path(configured).is_file():
            with suppress(OSError):
                allowed_exes.add(Path(configured).resolve())
    if not allowed_exes:
        return

    real_spawn = process_registry.ProcessRegistry.spawn

    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            not isinstance(cmd, (list, tuple))
            or len(cmd) < 2
            or kwargs.get("shell")
            or "--version" in cmd[1:]
        ):
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        exe = str(cmd[0])
        if kwargs.get("env") is not None and not Path(exe).is_absolute():
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        candidate = (
            exe
            if Path(exe).is_absolute() and Path(exe).is_file()
            else shutil.which(exe)
        )
        if not candidate:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        if resolved not in allowed_exes:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        return fast_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


def _vcf_calls_fast(
    vcf: str | Path, region: str | None = None
) -> list[tuple[str, ...]]:
    """Read (CHROM, POS, REF, ALT, GT) in-process via pysam, with bcftools fallback."""
    if _pysam is None:
        return vcf_calls(vcf, region)
    prev = _pysam.set_verbosity(0)
    try:
        with _pysam.VariantFile(str(vcf)) as vf:
            if len(vf.header.samples) != 1:
                return vcf_calls(vcf, region)
            records = vf.fetch(region=region) if region else vf
            out: list[tuple[str, ...]] = []
            for rec in records:
                alts = ",".join(rec.alts) if rec.alts else "."
                gts: list[str] = []
                for sample in rec.samples.values():
                    alleles = sample.get("GT")
                    if not alleles:
                        gts.append(".")
                    else:
                        sep = "|" if sample.phased else "/"
                        gts.append(
                            sep.join("." if a is None else str(a) for a in alleles)
                        )
                out.append((rec.chrom, str(rec.pos), rec.ref, alts, *gts))
            return out
    except (OSError, ValueError):
        return vcf_calls(vcf, region)
    finally:
        _pysam.set_verbosity(prev)


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


_HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=1,length=1000>\n"
    "##contig=<ID=2,length=1000>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
)

_FAKE_VEP = """import json, os, subprocess, sys, time
from pathlib import Path
argv = sys.argv[1:]
if "-i" not in argv:  # version probes
    sys.exit(0)
if os.environ.get("VEP_CUSTOM") == "https://example.invalid/network-sentinel":
    sys.exit("inherited VEP_CUSTOM would load a remote annotation")
home_config = Path.home() / ".vep" / "vep.ini"
if home_config.is_file() and "example.invalid" in home_config.read_text():
    sys.exit("inherited home INI would load a remote annotation")
if "WGSESpaceProbe" in argv:
    plugins = Path(os.environ.get("VEP_DIR_PLUGINS", Path.home() / ".vep" / "Plugins"))
    if "results with spaces" in str(plugins) or not (plugins / "WGSESpaceProbe.pm").is_file():
        sys.exit("could not load default plugin")
if "LocalPlugin" in argv and os.environ.get("VEP_DIR_PLUGINS"):
    sys.exit("default plugin path overrode explicit VEP directory")
with open({log!r}, "a") as f:
    f.write(json.dumps(argv) + "\\n")
inp, out = argv[argv.index("-i") + 1], argv[argv.index("-o") + 1]
if "--compress_output" in argv:
    subprocess.run([{bcftools!r}, "view", "-Oz", "-o", out, inp], check=True)
else:
    open(out, "w").write("#Uploaded_variation\\tLocation\\n")
open(out + "_summary.html", "w").write("<html/>")
time.sleep({sleep})
sys.exit({exit_code})
"""


def ensembl_test_cache(
    root: Path, assembly: str = "GRCh38", version: str = "116"
) -> Path:
    release = root / "homo_sapiens" / f"{version}_{assembly}"
    (release / "1").mkdir(parents=True)
    (release / "info.txt").touch()
    return root


@pytest.fixture
def fake_vep(tmp_path, monkeypatch):
    """Install a fake `vep`; returns a function giving the logged command lines.
    ``fake_vep.install(exit_code=..., dirname=..., sleep=..., tool=...)``
    reinstalls it (or installs it as ``tool``, such as ``vep-rs``);
    with ``sleep`` it waits that many seconds after writing its outputs."""
    from types import SimpleNamespace

    from wgsextract_cli.api import _platform_support
    from wgsextract_cli.core.config import settings

    # These are Ensembl VEP's command lines; vep-rs has its own tests.
    monkeypatch.setitem(settings, "vep_engine", "ensembl")
    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    ensembl_test_cache(tmp_path)
    ensembl_test_cache(tmp_path, "GRCh37")
    log = tmp_path / "vep_calls.jsonl"
    dispatcher = InProcessVepDispatcher(monkeypatch)
    _install_guarded_fast_htslib(monkeypatch)

    def install(
        exit_code: int = 0, dirname: str = "fakebin", sleep: int = 0, tool: str = "vep"
    ) -> None:
        bindir = tmp_path / dirname
        bindir.mkdir(exist_ok=True)
        source = _FAKE_VEP.format(
            log=str(log),
            bcftools=shutil.which("bcftools"),
            exit_code=exit_code,
            sleep=sleep,
        )
        launcher = python_tool(bindir, tool, source)
        if sleep == 0 and " " not in dirname:
            dispatcher.register(launcher, FakeVepTarget(log, exit_code, sleep))
        else:
            dispatcher.unregister(launcher)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        from wgsextract_cli.core.dependencies import clear_tool_caches

        clear_tool_caches()

    def calls() -> list[list[str]]:
        if not log.exists():
            return []
        return [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]

    install()
    calls.install = install  # type: ignore[attr-defined]
    return calls


def _vcf(path: Path, records: str = "1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n") -> str:
    plain = path.with_suffix("")
    plain.write_text(_HEADER + records, encoding="utf-8")
    return bgzip_index_fast(plain, path)


def _vep(*argv: str) -> None:
    from wgsextract_cli.cli.parser import parse_args

    args, _ = parse_args(*cached_lazy_parser(), ["annotate", "vep", *argv])
    args.func(args)


def _value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_vcf_run_writes_indexed_output_and_moves_report(tmp_path, fake_vep):
    vcf = _vcf(tmp_path / "s.vcf.gz")
    cache = ensembl_test_cache(tmp_path / "cache")

    _vep("-i", vcf, "--vep-cache", str(cache), "--vep-assembly", "GRCh38", "-t", "3")

    out = tmp_path / "WGSEv6" / "s_vep.vcf.gz"
    assert _vcf_calls_fast(out) == [("1", "10", "A", "G", "0/1")]
    assert Path(f"{out}.tbi").exists()
    assert (tmp_path / "WGSEv6" / "reports" / "s_vep.vcf_summary.html").exists()
    assert not list((tmp_path / "WGSEv6").glob(".wgse_*"))
    [cmd] = fake_vep()
    assert _value(cmd, "-i") == vcf
    assert Path(_value(cmd, "-o")).parent.name.startswith(".wgse_stage_")
    assert _value(cmd, "--fork") == "3"
    assert _value(cmd, "--assembly") == "GRCh38"
    assert _value(cmd, "--dir_cache") == str(cache)
    assert _value(cmd, "--cache_version") == "116"
    assert _value(cmd, "--compress_output") == "bgzip"
    assert {"--vcf", "--offline", "--everything"} <= set(cmd)
    assert "--database" not in cmd and "--overlaps" not in cmd


@pytest.mark.skipif(
    sys.platform == "win32", reason="Ensembl VEP doesn't run on Windows"
)
def test_ensembl_only_setup_keeps_ensembl_vep_and_says_how_to_switch(
    tmp_path, fake_vep, monkeypatch
):
    """vep-rs is the default engine (#602); a setup from before, with only
    Ensembl VEP's cache, keeps working and is told how to switch."""
    from wgsextract_cli.core.config import settings

    monkeypatch.delitem(settings, "vep_engine", raising=False)
    vcf = _vcf(tmp_path / "s.vcf.gz")
    cache = ensembl_test_cache(tmp_path / "cache")

    result = api.annotate.vep(
        AnnotateVepParams(input=Path(vcf), vep_cache=cache, vep_assembly="GRCh38")
    )

    [cmd] = fake_vep()
    # contract: annotation must not send sample-derived queries to Ensembl.
    assert "--offline" in cmd and "--database" not in cmd
    assert result.metrics["engine"] == "ensembl"
    [notice] = [w for w in result.warnings if w.code == "vep_engine_fallback"]
    assert "--engine ensembl" in notice.message
    assert "data get vep" in notice.message


def test_existing_output_is_skipped_unless_forced(tmp_path, fake_vep):
    vcf = _vcf(tmp_path / "s.vcf.gz")
    (tmp_path / "WGSEv6").mkdir()
    (tmp_path / "WGSEv6" / "s_vep.vcf.gz").write_text("old", encoding="utf-8")

    _vep("-i", vcf, "--vep-cache", str(tmp_path))
    assert fake_vep() == []
    assert (tmp_path / "WGSEv6" / "s_vep.vcf.gz").read_text(encoding="utf-8") == "old"

    _vep("-i", vcf, "--vep-cache", str(tmp_path), "--force")
    assert len(fake_vep()) == 1
    assert _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz") == [
        ("1", "10", "A", "G", "0/1")
    ]


@pytest.mark.skipif(
    sys.platform == "win32", reason="Ensembl VEP doesn't run on Windows"
)
@pytest.mark.parametrize("cache_state", ["absent", "wrong_release", "incomplete"])
def test_1238_ensembl_missing_cache_fails_without_database(
    tmp_path, fake_vep, monkeypatch, capsys, cache_state
):
    from wgsextract_cli.main import main

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    vcf = _vcf(tmp_path / "s.vcf.gz")
    missing = tmp_path / "no_cache"
    if cache_state == "wrong_release":
        ensembl_test_cache(missing)
    elif cache_state == "incomplete":
        (missing / "homo_sapiens" / "115_GRCh38").mkdir(parents=True)

    params = AnnotateVepParams(
        input=Path(vcf), engine="ensembl", vep_cache=missing,
        vep_assembly="GRCh38", vep_cache_version="115",
    )  # fmt: skip
    with pytest.raises(api.CommandFailed) as caught:
        api.annotate.vep(params)
    assert caught.value.exit_code == 3
    error = caught.value.result.error
    assert error is not None and error.code == "vep_cache_missing"
    assert str(missing / "homo_sapiens" / "115_GRCh38") in error.message
    assert (
        "data get vep --engine ensembl --vep-version 115 --assembly GRCh38"
        in error.message
    )

    # Permission to fetch public data is not permission to query with a sample.
    config = tmp_path / "config.toml"
    config.write_text("allow_reference_downloads = true\n", encoding="utf-8")
    capsys.readouterr()
    with pytest.raises(SystemExit) as cli_exit:
        main([
            "--config", str(config), "--json", "annotate", "vep", "-i", vcf, "--engine", "ensembl",
            "--vep-cache", str(missing), "--assembly", "GRCh38", "--vep-cache-version", "115",
        ])  # fmt: skip
    assert cli_exit.value.code == 3
    captured = capsys.readouterr()
    error_doc = json.loads(captured.out)["error"]
    assert error_doc["code"] == "vep_cache_missing"
    assert error_doc["doc_url"].endswith("/error-codes.html#vep_cache_missing")
    assert error_doc["doc_url"] in captured.err
    # contract: --database sends sample-derived queries; do not launch VEP to annotate.
    assert all("--database" not in args for args in fake_vep())
    assert not fake_vep()


def test_unindexed_vcf_is_indexed_before_vep(tmp_path, fake_vep):
    vcf = _vcf(tmp_path / "s.vcf.gz")
    Path(f"{vcf}.tbi").unlink()

    _vep("-i", vcf, "--vep-cache", str(tmp_path))

    assert Path(f"{vcf}.tbi").exists()
    assert len(fake_vep()) == 1


@pytest.mark.parametrize(
    ("fmt", "name"), [("tab", "s_vep.txt"), ("json", "s_vep.json")]
)
def test_tab_and_json_are_moved_into_outdir_once_complete(
    tmp_path, fake_vep, fmt, name
):
    vcf = _vcf(tmp_path / "s.vcf.gz")
    outdir = tmp_path / "new" / "out"

    _vep("-i", vcf, "-o", str(outdir), "--format", fmt, "--vep-cache", str(tmp_path))

    [cmd] = fake_vep()
    assert f"--{fmt}" in cmd and "--vcf" not in cmd
    assert "--compress_output" not in cmd
    assert Path(_value(cmd, "-o")).parent.name.startswith(".wgse_stage_")
    assert (outdir / name).read_text(encoding="utf-8").startswith("#Uploaded_variation")
    assert sorted(p.name for p in outdir.iterdir()) == [name, f"{name}_summary.html"]


@pytest.mark.parametrize(
    "fmt, name", [("vcf", "s_vep.vcf.gz"), ("tab", "s_vep.txt"), ("json", "s_vep.json")]
)
def test_1125_vep_output_is_staged_on_destination_without_move(
    tmp_path, fake_vep, monkeypatch, fmt, name
):
    from wgsextract_cli.commands.annotate import vep
    from wgsextract_cli.core.config import settings

    vcf = _vcf(tmp_path / "s.vcf.gz")
    out, scratch = tmp_path / "destination", tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    real_move = vep.move_file
    real_run = vep.run_command
    moves = []

    def move(source, destination):
        # Moving reports is still allowed; moving the main result would copy it on EXDEV.
        assert source.endswith(("_summary.html", "_warnings.txt"))
        moves.append(Path(destination).name)
        real_move(source, destination)

    def run(cmd, **kwargs):
        result = real_run(cmd, **kwargs)
        if "-o" in cmd and "-i" in cmd:
            stage = Path(_value(cmd, "-o"))
            assert stage.parent.parent == out
            assert stage.parent.name.startswith(".wgse_stage_")
            Path(str(stage) + "_warnings.txt").write_text("warning", encoding="utf-8")
        return result

    monkeypatch.setattr(vep, "move_file", move)
    monkeypatch.setattr(vep, "run_command", run)
    _vep(
        "-i",
        vcf,
        "-o",
        str(out),
        "--tmp-dir",
        str(scratch),
        "--format",
        fmt,
        "--vep-cache",
        str(tmp_path),
    )

    report_base = name.removesuffix(".gz") if fmt == "vcf" else name
    expected = [name, report_base + "_summary.html", report_base + "_warnings.txt"]
    if fmt == "vcf":
        expected.append(name + ".tbi")
        assert _vcf_calls_fast(out / name) == [("1", "10", "A", "G", "0/1")]
    assert sorted(p.name for p in out.iterdir()) == sorted(expected)
    assert sorted(moves) == sorted(
        ["report_summary.html", "report_warnings.txt", *expected[1:3]]
    )
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(
    "failure", ["tool", "tabix", "cancel", "prefix", "bgzip", "publication"]
)
def test_1125_forced_vep_failure_keeps_old_output_and_index_and_reruns(
    tmp_path, fake_vep, monkeypatch, failure
):
    from wgsextract_cli.api._runtime import checkpoint
    from wgsextract_cli.commands.annotate import vep
    from wgsextract_cli.commands.data_resources import vep as _vep_resources
    from wgsextract_cli.core.config import settings

    vcf = _vcf(tmp_path / "s.vcf.gz")
    out, scratch = tmp_path / "destination", tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    params = AnnotateVepParams(
        input=Path(vcf), outdir=out, vep_cache=tmp_path, force=True, add_chr=True
    )
    api.annotate.vep(params)
    final = out / "s_vep.vcf.gz"
    index = Path(str(final) + ".tbi")
    original = (final.read_bytes(), index.read_bytes())
    summary = out / "s_vep.vcf_summary.html"
    summary.write_bytes(b"old summary")
    token = api.CancelToken()
    real_run, real_replace = vep.run_command, os.replace
    real_popen = _vep_resources.popen
    children = []

    def failed_bgzip(cmd, **kwargs):
        child = real_popen(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.exit(2)"],
            **kwargs,
        )
        children.append(child)
        return child

    def run(cmd, **kwargs):
        if failure == "tabix" and cmd[0] == "tabix":
            raise WGSExtractError("tabix failed")
        result = real_run(cmd, **kwargs)
        if failure == "cancel" and "-i" in cmd and "-o" in cmd:
            token.cancel()
            checkpoint()
        return result

    def replace(source, destination, *args, **kwargs):
        if Path(destination) == index and ".previous" not in str(source):
            raise OSError("index publication failed")
        return real_replace(source, destination, *args, **kwargs)

    def prefix(*args, **kwargs):
        raise OSError("prefix producer failed")

    with monkeypatch.context() as injected:
        injected.setattr(vep, "run_command", run)
        if failure == "tool":
            fake_vep.install(exit_code=2)
        elif failure == "prefix":
            injected.setattr(vep, "preprocess_vcf_chr_prefix", prefix)
        elif failure == "bgzip":
            injected.setattr(_vep_resources, "popen", failed_bgzip)
        elif failure == "publication":
            injected.setattr(os, "replace", replace)
        result = api.annotate.vep(params, cancel=token, check=False)
    assert result.status == ("cancelled" if failure == "cancel" else "failed")
    assert (final.read_bytes(), index.read_bytes()) == original
    assert summary.read_bytes() == b"old summary"
    assert not list(out.glob(".wgse_*"))
    assert list(scratch.iterdir()) == []
    if failure == "bgzip":
        assert len(children) == 1 and children[0].poll() is not None
    fake_vep.install()
    rerun = api.annotate.vep(params)
    assert rerun.metrics["succeeded"] == 1
    assert _vcf_calls_fast(final) == [("chr1", "10", "A", "G", "0/1")]


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL is a POSIX signal")
def test_1125_sigkill_leaves_hidden_destination_stage_and_allows_rerun(
    tmp_path, fake_vep, monkeypatch
):
    from wgsextract_cli.core.config import settings

    vcf = _vcf(tmp_path / "s.vcf.gz")
    out, scratch = tmp_path / "destination", tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    params = AnnotateVepParams(
        input=Path(vcf), outdir=out, vep_cache=tmp_path, force=True
    )
    api.annotate.vep(params)
    final = out / "s_vep.vcf.gz"
    index = Path(str(final) + ".tbi")
    original = final.read_bytes(), index.read_bytes()
    fake_vep.install(sleep=60)
    code = """
import sys
from pathlib import Path
from wgsextract_cli import api
from wgsextract_cli.api import AnnotateVepParams
from wgsextract_cli.core.config import settings
settings['vep_engine'] = 'ensembl'
settings['temp_directory'] = sys.argv[4]
settings['state_directory'] = str(Path(sys.argv[3]) / 'state')
api.annotate.vep(AnnotateVepParams(input=Path(sys.argv[1]), outdir=Path(sys.argv[2]),
                                 vep_cache=Path(sys.argv[3]), engine='ensembl', force=True))
"""
    with (tmp_path / "killed-run.log").open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-c", code, vcf, str(out), str(tmp_path), str(scratch)],
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 15
            # contract: kill only after VEP has written its output, with a bounded wait.
            while not list(out.glob(".wgse_stage_*/*_summary.html")):
                if proc.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("VEP did not reach the private output stage")
                time.sleep(0.01)
        finally:
            # Tools start in their own session, outside the launcher process group.
            descendants = (
                psutil.Process(proc.pid).children(recursive=True)
                if proc.poll() is None
                else []
            )
            if proc.poll() is None:
                process_registry.safe_killpg(proc.pid, signal.SIGKILL)
            for child in descendants:
                with suppress(psutil.NoSuchProcess):
                    child.kill()
            proc.wait(timeout=10)
            _, alive = psutil.wait_procs(descendants, timeout=10)
            assert all(child.status() == psutil.STATUS_ZOMBIE for child in alive)
    orphaned = list(out.glob(".wgse_stage_*"))
    try:
        assert len(orphaned) == 1
        assert not list(scratch.glob("**/.wgse_stage_*"))
        assert (final.read_bytes(), index.read_bytes()) == original
        fake_vep.install()
        assert api.annotate.vep(params).metrics["succeeded"] == 1
        assert _vcf_calls_fast(final) == [("1", "10", "A", "G", "0/1")]
    finally:
        for stage in orphaned:
            shutil.rmtree(stage)
        for work in scratch.iterdir():
            if work.is_dir():
                shutil.rmtree(work)


@pytest.mark.parametrize(
    ("name", "extra", "sv"),
    [
        ("sample_sv.vcf.gz", [], True),
        ("cnv.vcf.gz", [], True),
        ("sample.vcf.gz", ["--vcf-type", "sv"], True),
        ("sample_sv.vcf.gz", ["--vcf-type", "snp-indel"], False),
    ],
)
def test_structural_variants_get_overlap_options(tmp_path, fake_vep, name, extra, sv):
    vcf = _vcf(tmp_path / name)

    _vep("-i", vcf, "--vep-cache", str(tmp_path), *extra)

    [cmd] = fake_vep()
    assert ("--overlaps" in cmd) is sv
    if sv:
        assert _value(cmd, "--max_sv_size") == "300000000"


def test_preset_and_raw_vep_args_are_appended(tmp_path, fake_vep):
    vcf = _vcf(tmp_path / "s.vcf.gz")

    _vep(
        "-i", vcf, "--vep-cache", str(tmp_path), "--preset", "fast",
        "--vep-args", "--pick --plugin 'Foo,a b'",
    )  # fmt: skip

    [cmd] = fake_vep()
    assert "--everything" not in cmd
    assert cmd[-5:-2] == ["--pick", "--plugin", "Foo,a b"]
    assert cmd.index("--symbol") < cmd.index("--pick")


def test_add_chr_feeds_vep_a_prefixed_copy(tmp_path, fake_vep):
    vcf = _vcf(
        tmp_path / "s.vcf.gz",
        "1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n2\t20\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n",
    )

    _vep("-i", vcf, "--vep-cache", str(tmp_path), "--add-chr")

    [cmd] = fake_vep()
    assert Path(_value(cmd, "-i")).name == "with_chr.vcf.gz"
    assert _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz") == [
        ("chr1", "10", "A", "G", "0/1"),
        ("chr2", "20", "C", "T", "1/1"),
    ]
    assert _vcf_calls_fast(vcf)[0][0] == "1"  # the input is left alone


def test_vep_failure_fails_the_run_and_leaves_no_output(tmp_path, fake_vep):
    fake_vep.install(exit_code=2)
    vcf = _vcf(tmp_path / "s.vcf.gz")

    with pytest.raises(WGSExtractError, match="VEP tasks failed"):
        _vep("-i", vcf, "--vep-cache", str(tmp_path))

    assert len(fake_vep()) == 1
    assert not list((tmp_path / "WGSEv6").glob("s_vep*"))
    assert not list((tmp_path / "WGSEv6").glob(".wgse_*"))


def test_failed_tab_run_is_retried_next_time(tmp_path, fake_vep):
    fake_vep.install(exit_code=2)
    vcf = _vcf(tmp_path / "s.vcf.gz")
    with pytest.raises(WGSExtractError):
        _vep("-i", vcf, "--format", "tab", "--vep-cache", str(tmp_path))

    fake_vep.install(exit_code=0)
    _vep("-i", vcf, "--format", "tab", "--vep-cache", str(tmp_path))
    assert len(fake_vep()) == 2


def test_directory_batch_annotates_each_file_and_summarises(tmp_path, fake_vep, capsys):
    batch = tmp_path / "batch"
    batch.mkdir()
    _vcf(batch / "a.vcf.gz")
    _vcf(batch / "b.vcf.gz")
    (batch / "notes.txt").write_text("not a VCF", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "b_vep.vcf.gz").write_text("done", encoding="utf-8")

    _vep("-i", str(batch), "-o", str(out), "--vep-cache", str(tmp_path))

    assert [Path(_value(c, "-i")).name for c in fake_vep()] == ["a.vcf.gz"]
    assert _vcf_calls_fast(out / "a_vep.vcf.gz")
    summary = capsys.readouterr().out
    assert "VEP Batch Summary" in summary
    assert "a.vcf.gz" in summary and "SUCCESS" in summary
    assert "b.vcf.gz" in summary and "SKIPPED" in summary


def test_directory_rerun_does_not_annotate_its_own_outputs(tmp_path, fake_vep):
    batch = tmp_path / "batch"
    batch.mkdir()
    _vcf(batch / "a.vcf.gz")
    _vep("-i", str(batch), "--vep-cache", str(tmp_path))

    _vep("-i", str(batch), "--vep-cache", str(tmp_path))

    assert not list(batch.glob("*_vep_vep*"))
    assert len(fake_vep()) == 1


def test_batch_inputs_sharing_a_stem_get_separate_outputs(tmp_path, fake_vep):
    batch = tmp_path / "batch"
    batch.mkdir()
    _vcf(batch / "s.chr1.vcf.gz")
    _vcf(batch / "s.chr2.vcf.gz", "2\t20\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n")

    _vep("-i", str(batch), "--vep-cache", str(tmp_path))

    assert len(fake_vep()) == 2
    assert len(list(batch.glob("*_vep*.vcf.gz"))) == 2


def test_unsupported_or_empty_inputs_are_rejected(tmp_path, fake_vep):
    (tmp_path / "x.txt").write_text("", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="Unsupported VEP input"):
        _vep("-i", str(tmp_path / "x.txt"))
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(WGSExtractError, match="No valid genomic files"):
        _vep("-i", str(empty))
    assert fake_vep() == []


def test_vep_under_a_path_with_spaces_runs(tmp_path, fake_vep):
    fake_vep.install(dirname="my tools")
    vcf = _vcf(tmp_path / "s.vcf.gz")

    _vep("-i", vcf, "--vep-cache", str(tmp_path))

    assert len(fake_vep()) == 1


@pytest.mark.parametrize("add_chr", [False, True])
def test_bcf_input_reaches_vep_as_vcf(tmp_path, fake_vep, add_chr):
    from wgsextract_cli.core.utils import run_command

    vcf = _vcf(tmp_path / "s.vcf.gz")
    bcf = tmp_path / "s.bcf"
    run_command(["bcftools", "view", "-Ob", "-o", str(bcf), vcf])
    run_command(["bcftools", "index", str(bcf)])

    _vep(
        "-i",
        str(bcf),
        "--vep-cache",
        str(tmp_path),
        *(["--add-chr"] if add_chr else []),
    )

    [cmd] = fake_vep()
    assert Path(_value(cmd, "-i")).name == (
        "with_chr.vcf.gz" if add_chr else "input.vcf.gz"
    )
    assert _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz") == [
        ("chr1" if add_chr else "1", "10", "A", "G", "0/1")
    ]


@pytest.mark.parametrize("add_chr", [False, True])
def test_region_limits_a_vcf_input(tmp_path, fake_vep, add_chr):
    vcf = _vcf(
        tmp_path / "s.vcf.gz",
        "1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n2\t20\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n",
    )

    _vep(
        "-i",
        vcf,
        "--vep-cache",
        str(tmp_path),
        "-r",
        "2",
        *(["--add-chr"] if add_chr else []),
    )

    assert [c[0] for c in _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz")] == [
        "chr2" if add_chr else "2"
    ]


def test_cache_downloaded_into_reference_library_is_used(tmp_path, fake_vep):
    lib = tmp_path / "lib"
    ensembl_test_cache(lib / "vep")
    vcf = _vcf(tmp_path / "s.vcf.gz")

    _vep("-i", vcf, "--ref", str(lib))

    [cmd] = fake_vep()
    assert _value(cmd, "--dir_cache") == str(lib / "vep")
    assert "--offline" in cmd


def test_1346_vep_keeps_vcf_build_when_library_has_a_different_reference(
    tmp_path, fake_vep
):
    library = tmp_path / "lib"
    write_fasta(library / "GRCh38.fa", {"chr1": "A" * 100}, assembly="GRCh38")
    ensembl_test_cache(library / "vep", "GRCh37")
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##reference=GRCh37\n##contig=<ID=1>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t10\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
    )

    _vep("-i", bgzip_index_fast(vcf), "--ref", str(library))

    [cmd] = fake_vep()
    # contract: do not annotate a GRCh37 VCF in GRCh38 coordinates.
    assert _value(cmd, "--assembly") == "GRCh37"
    assert "--fasta" not in cmd


# --- BAM/CRAM input: bcftools calls variants first ------------------------------

_GENOME = "ACGTTGCAAGCTTCGATCGGATCCTAGCATGCAAGTCCGATAGCTAGCTTACGGATCAGTCAGGATC" * 8


def _bam_with_snps(tmp_path: Path) -> tuple[str, str]:
    """chr1 reference and a BAM of 20 reads homozygous for a SNP at 101 and 301."""
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": _GENOME})
    alt = {"A": "C", "C": "G", "G": "T", "T": "A"}
    lines = ["@HD\tVN:1.6\tSO:unsorted", f"@SQ\tSN:chr1\tLN:{len(_GENOME)}"]
    for snp in (101, 301):
        start = snp - 50  # 1-based start of a 100 bp read centred on the SNP
        seq = list(_GENOME[start - 1 : start + 99])
        seq[snp - start] = alt[seq[snp - start]]
        for i in range(20):
            lines.append(
                f"r{snp}_{i}\t0\tchr1\t{start}\t60\t100M\t*\t0\t0\t"
                f"{''.join(seq)}\t{'I' * 100}"
            )
    bam = sam_to_bam(lines, tmp_path / "s.bam")
    return str(fasta), bam


@pytest.fixture(scope="module")
def _shared_bam_with_snps(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vep-run")
    root = cache_dir / "snps-bam"
    complete = root / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"snps-bam.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not complete.is_file():
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    _bam_with_snps(staging)
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
    return str(root / "ref.fa"), str(root / "s.bam")


@pytest.fixture(scope="module")
def _shared_deletion_bams(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[bool, tuple[Path, str]]:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vep-run")
    root = cache_dir / "deletion-bams"
    complete = root / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"deletion-bams.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not complete.is_file():
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    rng = random.Random(839)
                    genome = "".join(rng.choice("ACGT") for _ in range(150))
                    seq = genome[:50] + genome[51:]
                    for iupac in (False, True):
                        folder = staging / f"del-{int(iupac)}"
                        folder.mkdir(parents=True)
                        reference = genome[:50] + "R" + genome[51:] if iupac else genome
                        write_fasta(folder / "ref.fa", {"chr1": reference})
                        sam_to_bam(
                            [
                                "@HD\tVN:1.6\tSO:coordinate",
                                "@SQ\tSN:chr1\tLN:150",
                                "@RG\tID:rg\tSM:child",
                                *[
                                    f"r{i}\t0\tchr1\t1\t60\t50M1D99M\t*\t0\t0\t{seq}\t{'I' * 149}\tRG:Z:rg"
                                    for i in range(30)
                                ],
                            ],
                            folder / "deletion.bam",
                        )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
    return {
        iupac: (
            root / f"del-{int(iupac)}" / "ref.fa",
            str(root / f"del-{int(iupac)}" / "deletion.bam"),
        )
        for iupac in (False, True)
    }


@pytest.mark.parametrize("add_chr", [False, True])
def test_bam_input_calls_variants_in_region_then_annotates(
    tmp_path, fake_vep, _shared_bam_with_snps, add_chr
):
    fasta, bam = _shared_bam_with_snps

    _vep(
        "-i", bam, "--ref", fasta, "-r", "chr1:250-350",
        "--ploidy", "1", "--vep-cache", str(tmp_path), "-o", str(tmp_path / "WGSEv6"),
        *(["--add-chr"] if add_chr else []),
    )  # fmt: skip

    [cmd] = fake_vep()
    assert Path(_value(cmd, "-i")).name == (
        "with_chr.vcf.gz" if add_chr else "variants.vcf.gz"
    )
    assert _value(cmd, "--fasta") == fasta
    calls = _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz")
    assert [(c[0], c[1], c[4]) for c in calls] == [("chr1", "301", "1")]


@pytest.mark.parametrize(
    ("name", "vcf_type", "structural"),
    [
        ("sample_sv.bam", "auto", False),
        ("sample_cnv.bam", "auto", False),
        ("sample_sv.bam", "sv", True),
    ],
)
def test_vep_bam_auto_mode_uses_called_variant_type(
    tmp_path, fake_vep, _shared_bam_with_snps, name, vcf_type, structural
):
    fasta, source = _shared_bam_with_snps
    bam = tmp_path / name
    shutil.copy2(source, bam)
    shutil.copy2(f"{source}.bai", f"{bam}.bai")

    result = api.annotate.vep(
        AnnotateVepParams(
            input=bam,
            ref=Path(fasta),
            region="chr1:250-350",
            ploidy="1",
            threads=1,
            vep_cache=tmp_path,
            vcf_type=vcf_type,
        )
    )

    assert result.metrics["succeeded"] == 1
    [cmd] = fake_vep()
    assert ("--overlaps" in cmd) is structural
    assert ("--buffer_size" in cmd) is structural
    if structural:
        assert _value(cmd, "--buffer_size") == "500"


@pytest.mark.parametrize(
    ("iupac", "region"),
    [(False, None), (True, "chr1:1-150")],
    ids=["False-None", "True-chr1:1-150"],
)
def test_839_bam_to_vep_keeps_supported_deletion(
    tmp_path, fake_vep, _shared_deletion_bams, region, iupac
):
    fasta, bam = _shared_deletion_bams[iupac]
    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam),
            ref=fasta,
            outdir=tmp_path / "WGSEv6",
            region=region,
            threads=1,
            ploidy="2",
            vep_cache=tmp_path,
        )
    )

    assert result.status == "ok"
    output = tmp_path / "WGSEv6" / "deletion_vep.vcf.gz"
    calls = _vcf_calls_fast(output, "chr1:1-150")
    assert any(len(ref) == len(alt) + 1 and gt == "1/1" for _, _, ref, alt, gt in calls)
    assert any(
        o.role == "vep_annotated" and Path(o.path) == output for o in result.outputs
    )
    assert all(set(ref + alt) <= set("ACGTN") for _, _, ref, alt, _ in calls)


@pytest.mark.parametrize("across_contigs", [False, True])
def test_839_indel_after_snp_drops_stale_bias_but_snp_keeps_values(
    tmp_path, fake_vep, across_contigs
):
    rng = random.Random(839)
    genome = "".join(rng.choice("ACGT") for _ in range(400))
    sequences = {"chr1": genome}
    deletion_contig = "chr2" if across_contigs else "chr1"
    if across_contigs:
        sequences["chr2"] = genome
    fasta = write_fasta(tmp_path / "ref.fa", sequences)
    lines = ["@HD\tVN:1.6\tSO:coordinate"]
    lines += [f"@SQ\tSN:{name}\tLN:400" for name in sequences]
    lines += ["@RG\tID:rg\tSM:child"]
    alt = next(base for base in "ACGT" if base != genome[50])
    for i in range(30):
        bases = list(genome[:100])
        if i % 2:
            bases[50] = alt
        lines.append(
            f"snp{i}\t{16 if i % 3 else 0}\tchr1\t1\t{50 + i % 10}\t100M\t*\t0\t0\t"
            f"{''.join(bases)}\t{('I' if i % 2 else '?') * 100}\tRG:Z:rg"
        )
    seq = genome[200:250] + genome[251:350]
    lines += [
        f"del{i}\t0\t{deletion_contig}\t201\t60\t50M1D99M\t*\t0\t0\t"
        f"{seq}\t{'I' * 149}\tRG:Z:rg"
        for i in range(30)
    ]
    bam = sam_to_bam(lines, tmp_path / "mixed.bam")
    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam), ref=fasta, ploidy="2", threads=1, vep_cache=tmp_path
        )
    )
    assert result.status == "ok"
    output = tmp_path / "WGSEv6" / "mixed_vep.vcf.gz"
    if _pysam is not None:
        with _pysam.VariantFile(str(output)) as vf:
            rows = [
                [
                    rec.chrom,
                    str(rec.pos),
                    rec.ref,
                    ",".join(rec.alts) if rec.alts else ".",
                    "." if rec.info.get("BQBZ") is None else str(rec.info.get("BQBZ")),
                    "."
                    if rec.info.get("MQSBZ") is None
                    else str(rec.info.get("MQSBZ")),
                ]
                for rec in vf
            ]
    else:
        rows = [
            line.split("\t")
            for line in run_command(
                [
                    "bcftools",
                    "query",
                    "-f",
                    "%CHROM\t%POS\t%REF\t%ALT\t%INFO/BQBZ\t%INFO/MQSBZ\n",
                    str(output),
                ],
                capture_output=True,
            ).stdout.splitlines()
        ]
    [snp] = [row for row in rows if len(row[2]) == len(row[3]) == 1]
    [deletion] = [row for row in rows if len(row[2]) > len(row[3])]
    assert snp[:2] == ["chr1", "51"]
    assert "." not in snp[4:]
    assert deletion[0] == deletion_contig
    assert deletion[4:] == [".", "."]


def test_bam_input_is_called_with_the_ploidy_file(
    tmp_path, fake_vep, _shared_bam_with_snps
):
    fasta, bam = _shared_bam_with_snps
    ploidy = tmp_path / "haploid.txt"
    ploidy.write_text("* * * M 1\n* * * F 1\n", encoding="utf-8")

    api.annotate.vep(
        AnnotateVepParams(
            input=Path(bam),
            ref=Path(fasta),
            outdir=tmp_path / "WGSEv6",
            ploidy_file=ploidy,
            vep_cache=tmp_path,
        )
    )

    calls = _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz")
    assert [(c[1], c[4]) for c in calls] == [("101", "1"), ("301", "1")]


def test_bam_without_reference_fails_without_running_vep(
    tmp_path, fake_vep, _shared_bam_with_snps
):
    _, src_bam = _shared_bam_with_snps
    bam = tmp_path / "s.bam"
    shutil.copy2(src_bam, bam)
    shutil.copy2(f"{src_bam}.bai", f"{bam}.bai")

    with pytest.raises(WGSExtractError, match="VEP tasks failed"):
        _vep("-i", str(bam), "--vep-cache", str(tmp_path))
    assert fake_vep() == []


# --- typed API -------------------------------------------------------------------


def test_api_run_reports_outputs_and_batch_metrics(tmp_path, fake_vep):
    vcf = _vcf(tmp_path / "s.vcf.gz")

    result = api.annotate.vep(
        AnnotateVepParams(input=Path(vcf), vep_cache=tmp_path, vep_assembly="GRCh37")
    )

    out = tmp_path / "WGSEv6" / "s_vep.vcf.gz"
    assert _vcf_calls_fast(out) == [("1", "10", "A", "G", "0/1")]
    assert {(Path(o.path).name, o.role) for o in result.outputs} >= {
        ("s_vep.vcf.gz", "vep_annotated"),
        ("s_vep.vcf_summary.html", "vep_summary"),
    }
    assert result.metrics["succeeded"] == 1 and result.metrics["failed"] == 0
    [cmd] = fake_vep()
    assert _value(cmd, "--assembly") == "GRCh37"


@pytest.mark.skipif(
    sys.platform == "win32", reason="killing a .cmd fake leaves its Python running"
)
def test_cancelled_batch_stops_and_leaves_no_partial_output(tmp_path, fake_vep):
    """#478: cancelling while VEP runs stops the batch (no 'input_failed' for
    the killed run, no later inputs) and leaves no partial output."""
    fake_vep.install(sleep=60)
    batch = tmp_path / "batch"
    batch.mkdir()
    _vcf(batch / "a.vcf.gz")
    _vcf(batch / "b.vcf.gz")
    token = api.CancelToken()

    def cancel_once_vep_writes() -> None:
        deadline = time.monotonic() + 30
        while not list(batch.glob(".wgse_stage_*/*_summary.html")):
            if time.monotonic() > deadline:
                return
            time.sleep(0.01)
        token.cancel()

    watcher = threading.Thread(target=cancel_once_vep_writes)
    watcher.start()
    started = time.monotonic()
    result = api.annotate.vep(
        AnnotateVepParams(input=batch, vep_cache=tmp_path), cancel=token, check=False
    )
    watcher.join()

    assert (result.status, result.exit_code) == ("cancelled", 130)
    assert time.monotonic() - started < 30
    assert len(fake_vep()) == 1
    assert "input_failed" not in {w.code for w in result.warnings}
    assert sorted(p.name for p in batch.iterdir() if "vep" in p.name) == []
    assert sorted(
        p.name for p in (batch / "manifests").iterdir() if "vep" in p.name
    ) == ["vep.manifest.json"]


def test_api_expands_home_in_every_path(tmp_path, fake_vep, monkeypatch):
    """#478: `~` paths reach VEP expanded, with no literal `~` folder."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    _vcf(tmp_path / "s.vcf.gz")
    ensembl_test_cache(tmp_path / "cache")

    api.annotate.vep(
        AnnotateVepParams(
            input=Path("~/s.vcf.gz"),
            outdir=Path("~/annotated"),
            vep_cache=Path("~/cache"),
        )
    )

    assert _vcf_calls_fast(tmp_path / "annotated" / "s_vep.vcf.gz")
    [cmd] = fake_vep()
    assert _value(cmd, "--dir_cache") == str(tmp_path / "cache")
    assert "--offline" in cmd
    assert not (tmp_path / "~").exists()


def test_api_reads_a_home_relative_bam(
    tmp_path, fake_vep, _shared_bam_with_snps, monkeypatch
):
    """Copilot review of #491: the BAM/CRAM preflight saw the literal `~`
    and refused an input that exists."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    src_fasta, src_bam = _shared_bam_with_snps
    shutil.copy2(src_fasta, tmp_path / "ref.fa")
    shutil.copy2(f"{src_fasta}.fai", tmp_path / "ref.fa.fai")
    shutil.copy2(src_bam, tmp_path / "s.bam")
    shutil.copy2(f"{src_bam}.bai", tmp_path / "s.bam.bai")

    api.annotate.vep(
        AnnotateVepParams(
            input=Path("~/s.bam"),
            ref=Path("~/ref.fa"),
            region="chr1:250-350",
            ploidy="1",
            vep_cache=Path("~"),
        )
    )

    calls = _vcf_calls_fast(tmp_path / "WGSEv6" / "s_vep.vcf.gz")
    assert [(c[0], c[1]) for c in calls] == [("chr1", "301")]


@pytest.mark.parametrize("engine", [None, "ensembl", "vep-rs"])
def test_1125_add_chr_refuses_missing_bgzip_before_annotation(
    tmp_path, fake_vep, monkeypatch, engine
):
    from wgsextract_cli.commands.annotate import vep
    from wgsextract_cli.core import dependencies
    from wgsextract_cli.core.vep_engines import ENGINES

    vcf = _vcf(tmp_path / "s.vcf.gz")
    if engine == "vep-rs":
        fake_vep.install(tool="vep-rs")
    monkeypatch.setattr(
        vep, "resolve_engine", lambda *_: (ENGINES[engine or "ensembl"], None)
    )
    real_get = dependencies.get_tool_path
    monkeypatch.setattr(
        dependencies,
        "get_tool_path",
        lambda tool, **kw: None if tool == "bgzip" else real_get(tool, **kw),
    )
    with pytest.raises(api.CommandFailed, match="bgzip"):
        api.annotate.vep(
            AnnotateVepParams(
                input=Path(vcf), engine=engine, add_chr=True, vep_assembly="GRCh38"
            )
        )
    assert fake_vep() == []
    assert not (tmp_path / "WGSEv6").exists()


def test_3161_vep_batch_ignores_directories(tmp_path):
    from wgsextract_cli.commands.annotate.vep import _vep_input_files

    sample = tmp_path / "sample.vcf"
    sample.touch()
    (tmp_path / "sample.bam").mkdir()
    assert _vep_input_files(str(tmp_path)) == [str(sample)]


@pytest.mark.parametrize(
    "info", [None, [], {"variation_cols": None}, {"variation_cols": 7}]
)
def test_3161_vep_gap_metadata_is_optional(tmp_path, info):
    from wgsextract_cli.commands.annotate.vep import _warn_about_cache_gaps

    (tmp_path / "variations").mkdir()
    (tmp_path / "info.json").write_text(json.dumps(info))
    _warn_about_cache_gaps(tmp_path)


def test_forced_vep_retires_obsolete_warning_report(tmp_path, fake_vep):
    vcf = _vcf(tmp_path / "s.vcf.gz")
    params = AnnotateVepParams(
        input=Path(vcf), vep_cache=tmp_path, vep_assembly="GRCh37", force=True
    )
    api.annotate.vep(params)
    stale = tmp_path / "WGSEv6" / "reports" / "s_vep.vcf_warnings.txt"
    stale.write_text("warnings from the previous run")
    result = api.annotate.vep(params)
    assert not stale.exists()
    assert "vep_warnings" not in {output.role for output in result.outputs}
