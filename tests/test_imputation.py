"""`call impute` and `data get imputation` on real HG002 data (#621).

tests/fixtures/imputation_hg002 (provenance.json) holds, for GRCh38
chr20:10,000,000-10,300,000: HG002 Illumina reads downsampled to about 1x, the
1000 Genomes 30x panel's common biallelic SNPs there (all 3,202 samples, GT
only), GLIMPSE's genetic map, GIAB v4.2.1's calls and confident regions, and a
23andMe v5-like chip VCF of HG002's truth genotypes at the chip's sites, with
contigs named 20 as chip exports name them. The panel and map stand in for the
pinned downloads; GLIMPSE2, Beagle and bcftools run for real.
"""

import csv
import errno
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.call import imputation as imputation_cmd
from wgsextract_cli.commands.call.imputation import beagle_command
from wgsextract_cli.core import (
    _managed_popen,
    dependencies,
    imputation_panel,
    process_registry,
    runtime,
    utils,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_tools import pixi_env_prefix
from wgsextract_cli.core.tool_catalog import (
    imputation_host_supported,
    platform_unavailable_tools,
)
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
)

pytestmark = [pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()
_REAL_GLIMPSE_VERSION = imputation_panel.glimpse_version
_REAL_PIXI_ENV_PREFIX = pixi_env_prefix
_GLIMPSE_VERSION_CACHE: dict[str, str] = {}


def _get_pysam() -> Any:
    try:
        import pysam
    except ImportError:  # pragma: no cover - Windows/minimal fallback
        return None
    return pysam


def _shared_cache(tmp_path_factory: pytest.TempPathFactory, namespace: str) -> Path:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    return shared_basetemp_cache(tmp_path_factory, namespace)


def bgzip_index(plain: str | Path, dest: str | Path | None = None) -> str:
    from tests.vcf_pipeline_helpers import fast_bgzip_index

    return fast_bgzip_index(plain, dest)


def _write_ready_atomic(ready: Path) -> None:
    tmp = ready.with_name(f"{ready.name}.{os.getpid()}.tmp")
    tmp.write_bytes(b"ok\n")
    tmp.replace(ready)


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
    except FileNotFoundError:
        pass


@cache
def _imputation_env_prefix() -> Path | None:
    checkout = runtime.source_checkout_root()
    if checkout is not None:
        candidate = checkout / ".pixi" / "envs" / "imputation"
        if (candidate / "conda-meta" / "pixi").is_file():
            return candidate
    return _REAL_PIXI_ENV_PREFIX("imputation")


def _cached_pixi_env_prefix(env: str) -> Path | None:
    if env == "imputation":
        return _imputation_env_prefix()
    return _REAL_PIXI_ENV_PREFIX(env)


@cache
def _direct_imputation_bin() -> Path | None:
    """POSIX ``imputation`` Pixi bin dir when GLIMPSE2 binaries run directly."""
    if sys.platform == "win32":
        return None
    prefix = _imputation_env_prefix()
    if prefix is None:
        return None
    bindir = prefix / "bin"
    phase = bindir / "GLIMPSE2_phase"
    if not phase.is_file():
        return None
    try:
        probe = subprocess.run(
            [str(phase), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if probe.returncode == 0 and "Version" in probe.stdout:
        return bindir
    return None


def _cached_glimpse_version() -> str:
    tool = get_tool_path("GLIMPSE2_phase")
    if not tool:
        return _REAL_GLIMPSE_VERSION()
    cached = _GLIMPSE_VERSION_CACHE.get(tool)
    if cached is not None:
        return cached
    version = _REAL_GLIMPSE_VERSION()
    _GLIMPSE_VERSION_CACHE[tool] = version
    return version


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def safe_terminate(processes: Sequence[Any]) -> None:
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(proc, _CompletedProcess) or not (
                isinstance(pid, int) and pid > 0
            ):
                if hasattr(proc, "terminate"):
                    proc.terminate()
            else:
                real.append(proc)
        if real:
            real_terminate(real)

    for module in (process_registry, utils, _managed_popen):
        monkeypatch.setattr(module, "terminate_trees", safe_terminate)
    for mod_name in (
        "wgsextract_cli.core.containers",
        "wgsextract_cli.core._tabix_sweep",
        "wgsextract_cli.commands.vcf.export",
    ):
        loaded = sys.modules.get(mod_name)
        if loaded is not None and hasattr(loaded, "terminate_trees"):
            monkeypatch.setattr(loaded, "terminate_trees", safe_terminate)


def _install_guarded_fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import fast_htslib_queries

    # Pre-resolve tool paths before hooking ProcessRegistry.spawn so spawn
    # never calls get_tool_path() (or triggers pixi info) under locks.
    pre_resolved: dict[str, str] = {}
    allowed_paths: set[Path] = set()
    samtools_exe: Path | None = None
    for tool_name in ("bcftools", "samtools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and cacheable_tool(configured):
            pre_resolved[tool_name] = configured
            with suppress(OSError):
                resolved = Path(configured).resolve()
                if tool_name in ("bcftools", "tabix"):
                    allowed_paths.add(resolved)
                elif tool_name == "samtools":
                    samtools_exe = resolved
    if not allowed_paths and samtools_exe is None:
        return
    monkeypatch.setattr(fast_htslib_queries, "get_tool_path", pre_resolved.get)
    prev_spawn = process_registry.ProcessRegistry.spawn
    fast_htslib_queries.install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [os.fspath(part) for part in cmd]
        if (
            len(cmd_list) >= 2
            and not kwargs.get("shell")
            and cmd_list[1:] != ["--version"]
        ):
            exe = cmd_list[0]
            env = kwargs.get("env")
            if env is not None and not Path(exe).is_absolute():
                return prev_spawn(self, name, cmd, factory=factory, **kwargs)
            candidate = (
                shutil.which(exe) if os.sep not in exe and "/" not in exe else exe
            )
            if candidate:
                with suppress(OSError):
                    resolved = Path(candidate).resolve()
                    if resolved in allowed_paths:
                        return fast_spawn(self, name, cmd, factory=factory, **kwargs)
                    pysam_mod = _get_pysam()
                    if (
                        resolved == samtools_exe
                        and pysam_mod is not None
                        and len(cmd_list) == 5
                        and cmd_list[1] == "view"
                        and set(cmd_list[2:4]) == {"-H", "--no-PG"}
                    ):
                        cwd = kwargs.get("cwd")
                        stdin = kwargs.get("stdin")
                        same_cwd = (
                            cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
                        )
                        target = cmd_list[4]
                        if (
                            same_cwd
                            and stdin in (None, subprocess.DEVNULL)
                            and target != "-"
                            and Path(target).is_file()
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam_mod.set_verbosity(0)
                                try:
                                    with pysam_mod.AlignmentFile(target, "rb") as af:
                                        header_text = str(af.header)
                                except (OSError, ValueError):
                                    header_text = None
                                finally:
                                    pysam_mod.set_verbosity(prev)
                            if header_text is not None:
                                text = bool(
                                    kwargs.get("text") or kwargs.get("encoding")
                                )
                                out_stream, out_data = _deliver_stream(
                                    kwargs.get("stdout"),
                                    header_text,
                                    text=text,
                                    fallback_stream=None,
                                )
                                err_target = (
                                    None
                                    if kwargs.get("stderr") == subprocess.STDOUT
                                    else kwargs.get("stderr")
                                )
                                err_stream, err_data = _deliver_stream(
                                    err_target,
                                    "",
                                    text=text,
                                    fallback_stream=None,
                                )
                                return _CompletedProcess(
                                    cmd_list,
                                    0,
                                    out_stream,
                                    err_stream,
                                    stdout_data=out_data,
                                    stderr_data=err_data,
                                )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", guarded_spawn)


@pytest.fixture(scope="module", autouse=True)
def _direct_imputation_path() -> Any:
    """Expose direct GLIMPSE2 binaries on PATH and refresh tool caches."""
    bindir = _direct_imputation_bin()
    changed_path = False
    try:
        with pytest.MonkeyPatch.context() as mp:
            if bindir is not None:
                current_path = os.environ.get("PATH", "")
                parts = current_path.split(os.pathsep) if current_path else []
                if str(bindir) not in parts:
                    mp.setenv(
                        "PATH",
                        f"{bindir}{os.pathsep}{current_path}"
                        if current_path
                        else str(bindir),
                    )
                    dependencies.clear_tool_caches()
                    changed_path = True
            yield
    finally:
        if changed_path:
            dependencies.clear_tool_caches()


@pytest.fixture(autouse=True)
def _fast_imputation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate(monkeypatch)
    _install_guarded_fast_htslib_queries(monkeypatch)
    monkeypatch.setattr(imputation_panel, "glimpse_version", _cached_glimpse_version)
    monkeypatch.setattr(imputation_cmd, "pixi_env_prefix", _cached_pixi_env_prefix)


FIXTURE = Path(__file__).parent / "fixtures" / "imputation_hg002"
_FIXTURE_CHUNK_OPTIONS = (
    "--window-mb",
    "0.1",
    "--buffer-mb",
    "0.02",
    "--window-cm",
    "0.05",
    "--buffer-cm",
    "0.01",
    "--window-count",
    "200",
    "--buffer-count",
    "20",
)


def _query(vcf: Path, fmt: str, *args: str) -> list[list[str]]:
    pysam_mod = _get_pysam()
    if pysam_mod is not None and not args:
        if fmt == "%INFO/IMP\t%FILTER\n":
            with _PYSAM_LOCK, pysam_mod.VariantFile(str(vcf)) as vf:
                if "IMP" in vf.header.info:
                    return [
                        [
                            "1" if rec.info.get("IMP") else ".",
                            ";".join(rec.filter) if list(rec.filter) else ".",
                        ]
                        for rec in vf
                    ]
        if fmt == "%POS\t%INFO/IMP\n":
            with _PYSAM_LOCK, pysam_mod.VariantFile(str(vcf)) as vf:
                if "IMP" in vf.header.info:
                    return [
                        [str(rec.pos), "1" if rec.info.get("IMP") else "."]
                        for rec in vf
                    ]
        if fmt == "%CHROM\t%POS\t%REF\t%ALT\t%FILTER[\t%GT\t%DS\t%GP]\n":
            with _PYSAM_LOCK, pysam_mod.VariantFile(str(vcf)) as vf:
                if {"GT", "DS", "GP"}.issubset(vf.header.formats):
                    rows: list[list[str]] = []
                    for rec in vf:
                        filt = list(rec.filter)
                        row = [
                            rec.chrom,
                            str(rec.pos),
                            rec.ref,
                            ",".join(rec.alts or ()),
                            ";".join(filt) if filt else ".",
                        ]
                        for sample in rec.samples.values():
                            ds = sample.get("DS")
                            if isinstance(ds, tuple):
                                ds_str = ",".join(str(v) for v in ds)
                            else:
                                ds_str = "." if ds is None else str(ds)
                            gp = sample.get("GP")
                            if isinstance(gp, tuple):
                                gp_str = ",".join(str(v) for v in gp)
                            else:
                                gp_str = "." if gp is None else str(gp)
                            row.extend(
                                [_gt_str(sample["GT"], sample.phased), ds_str, gp_str]
                            )
                        rows.append(row)
                    return rows
    out = subprocess.run(
        [get_tool_path("bcftools"), "query", *args, "-f", fmt, str(vcf)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout
    return [line.split("\t") for line in out.splitlines()]


def _header(vcf: Path) -> str:
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(vcf)) as vf:
            return str(vf.header)
    return subprocess.run(
        [get_tool_path("bcftools"), "view", "-h", str(vcf)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _dosage(gt: str) -> int:
    return sum(allele == "1" for allele in gt.replace("|", "/").split("/"))


def _gt_str(gt: tuple[int | None, ...] | None, phased: bool) -> str:
    if not gt:
        return "."
    sep = "|" if phased else "/"
    return sep.join("." if allele is None else str(allele) for allele in gt)


@cache
def _truth() -> dict[int, int]:
    """Alt dosage at every confident panel site (0 where GIAB has no call)."""
    bed = [
        tuple(map(int, line.split()[1:3]))
        for line in (FIXTURE / "truth.bed").read_text(encoding="utf-8").splitlines()
    ]
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        calls: dict[int, tuple[str, str, int]] = {}
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(FIXTURE / "truth.vcf.gz")) as vf:
            for rec in vf:
                sample = rec.samples[0]
                gt = sample["GT"]
                calls[rec.pos] = (
                    rec.ref,
                    ",".join(rec.alts or ()),
                    sum(allele == 1 for allele in (gt or ())),
                )
        truth: dict[int, int] = {}
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(FIXTURE / "panel.vcf.gz")) as vf:
            for rec in vf:
                p = rec.pos
                if not any(start < p <= end for start, end in bed):
                    continue
                alt = ",".join(rec.alts or ())
                if p in calls and calls[p][:2] != (rec.ref, alt):
                    continue
                truth[p] = calls[p][2] if p in calls else 0
        return truth
    calls = {
        int(pos): (ref, alt, _dosage(gt))
        for pos, ref, alt, gt in _query(
            FIXTURE / "truth.vcf.gz", "%POS\t%REF\t%ALT\t[%GT]\n"
        )
    }
    truth = {}
    for pos, ref, alt in _query(FIXTURE / "panel.vcf.gz", "%POS\t%REF\t%ALT\n"):
        p = int(pos)
        if not any(start < p <= end for start, end in bed):
            continue
        if p in calls and calls[p][:2] != (ref, alt):
            continue
        truth[p] = calls[p][2] if p in calls else 0
    return truth


@cache
def _chip_probes() -> tuple[frozenset[int], frozenset[int]]:
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        chip: set[int] = set()
        missing: set[int] = set()
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(FIXTURE / "chip.vcf.gz")) as vf:
            for rec in vf:
                gt = rec.samples[0]["GT"]
                if not gt or any(allele is None for allele in gt):
                    missing.add(rec.pos)
                else:
                    chip.add(rec.pos)
        return frozenset(chip), frozenset(missing)
    probes = _query(FIXTURE / "chip.vcf.gz", "%POS\t[%GT]\n")
    return (
        frozenset(int(pos) for pos, gt in probes if "." not in gt),
        frozenset(int(pos) for pos, gt in probes if "." in gt),
    )


_PANEL_COUNTS_CACHE: dict[bytes, dict[tuple[str, str, str], tuple[str, str]]] = {}


def _panel_counts(panel: Path) -> dict[tuple[str, str, str], tuple[str, str]]:
    key = hashlib.sha256(panel.read_bytes()).digest()
    cached = _PANEL_COUNTS_CACHE.get(key)
    if cached is not None:
        return cached
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        counts: dict[tuple[str, str, str], tuple[str, str]] = {}
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(panel)) as vf:
            for rec in vf:
                ac = rec.info.get("AC")
                ac_str = (
                    ",".join(str(v) for v in ac)
                    if isinstance(ac, tuple)
                    else ("." if ac is None else str(ac))
                )
                an = rec.info.get("AN")
                an_str = "." if an is None else str(an)
                counts[str(rec.pos), rec.ref, ",".join(rec.alts or ())] = (
                    ac_str,
                    an_str,
                )
        _PANEL_COUNTS_CACHE[key] = counts
        return counts
    counts = {
        (pos, ref, alt): (ac, an)
        for pos, ref, alt, ac, an in _query(panel, "%POS\t%REF\t%ALT\t%AC\t%AN\n")
    }
    _PANEL_COUNTS_CACHE[key] = counts
    return counts


def _concordance(vcf: Path) -> tuple[float, int]:
    """Genotype concordance of the confident (PASS) imputed calls with GIAB at
    its confident panel sites, and how many such sites there are."""
    truth = _truth()
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        calls: dict[int, int] = {}
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(vcf)) as vf:
            for rec in vf:
                if rec.pos not in truth:
                    continue
                filt = list(rec.filter)
                if filt != ["PASS"]:
                    continue
                gt = rec.samples[0]["GT"]
                calls[rec.pos] = sum(allele == 1 for allele in (gt or ()))
        agree = sum(calls[p] == truth[p] for p in calls)
        return agree / len(calls), len(calls)
    calls = {
        int(pos): _dosage(gt)
        for pos, gt in _query(vcf, "%POS\t[%GT]\n", "-i", 'FILTER="PASS"')
        if int(pos) in truth
    }
    agree = sum(calls[p] == truth[p] for p in calls)
    return agree / len(calls), len(calls)


@pytest.fixture(scope="module")
def _imputation_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _shared_cache(tmp_path_factory, "imputation-reflib")


@cache
def _prepared_reflib(cache_dir: Path) -> Path:
    """Build the fixture chr20 imputation panel once across xdist workers."""
    repo_root = Path(__file__).resolve().parents[1]
    parts = [
        b"imputation-reflib-v2",
        (FIXTURE / "panel.vcf.gz").read_bytes(),
        (FIXTURE / "chr20.b38.gmap.gz").read_bytes(),
        Path(imputation_panel.__file__).read_bytes(),
        (repo_root / "pixi.lock").read_bytes(),
        repr(_FIXTURE_CHUNK_OPTIONS).encode(),
        _cached_glimpse_version().encode(),
    ]
    for tool in ("bcftools", "GLIMPSE2_chunk", "GLIMPSE2_split_reference"):
        resolved = get_tool_path(tool) or ""
        parts.append(resolved.encode())
    digest = hashlib.sha256(b"\0".join(parts)).hexdigest()
    root = cache_dir / f"imputation-reflib-{digest}"
    ready = root / ".ready"
    marker_rel = (
        Path("imputation") / imputation_panel.PANEL_ID / "chr20" / ".installed.json"
    )
    if ready.is_file() and (root / marker_rel).is_file():
        return root
    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"imputation-reflib-{digest}.{os.getpid()}.staging"
    with build_lock(str(root) + ".lock"):
        if not (ready.is_file() and (root / marker_rel).is_file()):
            _remove_path(root)
            _remove_path(staging)
            staging.mkdir(parents=True)
            try:

                def _fetch(
                    url: str, dest: str, *args: object, **kwargs: object
                ) -> bool:
                    source = (
                        "chr20.b38.gmap.gz"
                        if url.endswith(".gmap.gz")
                        else "panel.vcf.gz"
                    )
                    shutil.copy(FIXTURE / source, dest)
                    return True

                with pytest.MonkeyPatch.context() as mp:
                    mp.setattr(imputation_panel, "download_file", _fetch)
                    mp.setattr(
                        imputation_panel, "CHUNK_OPTIONS", _FIXTURE_CHUNK_OPTIONS
                    )
                    api.data.get(
                        api.DataGetParams(
                            dataset="imputation",
                            chromosomes="chr20",
                            ref=staging,
                            threads=2,
                        )
                    )
                _write_ready_atomic(staging / ".ready")
                staging.replace(root)
            except BaseException:
                _remove_path(staging)
                raise
    return root


@pytest.fixture
def panel_downloads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Serve the fixture's panel and map for the pinned downloads; returns the
    URLs fetched."""
    fetched: list[str] = []

    def fetch(url: str, dest: str, *args: object, **kwargs: object) -> bool:
        fetched.append(url)
        source = "chr20.b38.gmap.gz" if url.endswith(".gmap.gz") else "panel.vcf.gz"
        shutil.copy(FIXTURE / source, dest)
        return True

    monkeypatch.setattr(imputation_panel, "download_file", fetch)
    # The fixture's 300 kb is smaller than one default GLIMPSE2 window.
    monkeypatch.setattr(imputation_panel, "CHUNK_OPTIONS", _FIXTURE_CHUNK_OPTIONS)
    return fetched


@pytest.fixture
def reflib(
    tmp_path: Path, panel_downloads: list[str], _imputation_cache_dir: Path
) -> Path:
    del panel_downloads
    template = _prepared_reflib(_imputation_cache_dir)
    library = tmp_path / "reference"
    shutil.copytree(template, library, ignore=shutil.ignore_patterns(".ready"))
    return library


needs_glimpse = pytest.mark.skipif(
    not imputation_host_supported()
    or any(
        not get_tool_path(tool)
        for tool in ("GLIMPSE2_phase", "GLIMPSE2_ligate", "GLIMPSE2_chunk")
    ),
    reason="supported imputation host and GLIMPSE2 tools required",
)


@needs_htslib
@pytest.mark.parametrize("missing", ["map.plink", "panel.vcf.gz.tbi"])
def test_install_repairs_local_panel_artifacts_without_download(
    tmp_path, monkeypatch, missing
):
    base = imputation_panel.folder(str(tmp_path)) / "chr20"
    base.mkdir(parents=True)
    shutil.copy(FIXTURE / "panel.vcf.gz", base / "panel.vcf.gz")
    shutil.copy(FIXTURE / "panel.vcf.gz.tbi", base / "panel.vcf.gz.tbi")
    shutil.copy(FIXTURE / "chr20.b38.gmap.gz", base / "map.gmap.gz")
    imputation_panel._write_plink_map(base / "map.gmap.gz", base / "map.plink")
    (base / "bins").mkdir()
    chunk = base / "bins" / "saved.bin"
    chunk.write_bytes(b"saved binary reference")
    marker = base / imputation_panel._MARKER
    marker.write_text(
        json.dumps(
            {
                "layout": imputation_panel.LAYOUT_VERSION,
                "panel_sha256": imputation_panel._PANEL["chr20"][1],
                "glimpse": "test-version",
                "chunks": [["chr20:1-100", "chr20:1-100", "bins/saved.bin"]],
            }
        )
    )
    before = {
        name: (base / name).read_bytes()
        for name in (
            "panel.vcf.gz",
            "map.gmap.gz",
            imputation_panel._MARKER,
            "bins/saved.bin",
        )
    }
    (base / missing).unlink()
    monkeypatch.setattr(imputation_panel, "glimpse_version", lambda: "test-version")

    def unexpected_download(*args, **kwargs):
        pytest.fail("Repairing a derived map or index must not download the panel")

    monkeypatch.setattr(imputation_panel, "download_file", unexpected_download)
    if missing == "map.plink":
        assert (
            imputation_panel.require("chr20", str(tmp_path), "test-version").panel
            == base / "panel.vcf.gz"
        )
    assert (
        imputation_panel.needed_bytes(["chr20"], str(tmp_path), version="test-version")
        == 0
    )
    assert imputation_panel.install_chromosome("chr20", str(tmp_path), 1) == base
    assert (base / missing).stat().st_size > 0
    assert imputation_panel.installed("chr20", str(tmp_path))
    assert {name: (base / name).read_bytes() for name in before} == before


@needs_htslib
@needs_glimpse
def test_ref_imputation_installs_a_chromosome_once(tmp_path, panel_downloads):
    library = tmp_path / "reference"
    library.mkdir()
    api.data.get(
        api.DataGetParams(
            dataset="imputation", chromosomes="chr20", ref=library, threads=2
        )
    )
    assert imputation_panel.installed_chromosomes(str(library)) == ["chr20"]
    fetched = len(panel_downloads)
    assert fetched > 0

    api.data.get(
        api.DataGetParams(
            dataset="imputation", chromosomes="20", ref=library, threads=2
        )
    )

    assert len(panel_downloads) == fetched
    api.data.remove(
        api.DataRemoveParams(dataset="imputation", chromosomes="chr20", ref=library)
    )
    assert imputation_panel.installed_chromosomes(str(library)) == []


@needs_htslib
@needs_glimpse
def test_glimpse2_imputes_1x_reads_and_labels_them(
    reflib, tmp_path, tmp_path_factory, monkeypatch, caplog
):
    caplog.set_level("INFO")
    result = api.call.impute(
        api.CallImputeParams(
            input=FIXTURE / "reads.bam",
            ref=reflib,
            outdir=tmp_path / "out",
            threads=2,
        )
    )

    (output,) = [Path(o.path) for o in result.outputs if o.role == "imputed_variants"]
    header = _header(output)
    assert "##wgsextract_imputation=<Tool=GLIMPSE2" in header
    assert "##source=GLIMPSE_phase" in header
    assert "##FILTER=<ID=ImpLowConf" in header
    rows = _query(output, "%INFO/IMP\t%FILTER\n")
    assert rows and all(imp == "1" for imp, _f in rows)
    metrics = result.metrics
    assert metrics["imputed_sites"] == len(rows)
    assert "Preflight impute" in caplog.text
    assert "reference bases" in caplog.text
    assert 0 < metrics["low_confidence_sites"] < len(rows)
    concordance, sites = _concordance(output)
    assert sites > 500
    assert concordance >= 0.95

    # qc vcf tells the user the genotypes are imputed, not sequenced.
    stats = api.qc.vcf(api.QcVcfParams(vcf_input=output, outdir=tmp_path / "qc"))
    assert stats.metrics["imputed_by"] == "GLIMPSE2"
    assert "imputed_vcf" in {w.code for w in stats.warnings}


def _imputed_genotypes(reflib: Path, outdir: Path, threads: int) -> list[list[str]]:
    result = api.call.impute(
        api.CallImputeParams(
            input=FIXTURE / "reads.bam", ref=reflib, outdir=outdir, threads=threads
        )
    )
    (output,) = [Path(o.path) for o in result.outputs if o.role == "imputed_variants"]
    return _query(output, "%CHROM\t%POS\t%REF\t%ALT\t%FILTER[\t%GT\t%DS\t%GP]\n")


@needs_htslib
@needs_glimpse
def test_1118_chunks_side_by_side_impute_what_one_at_a_time_does(reflib, tmp_path):
    chunks = imputation_panel.require("chr20", str(reflib), None).chunks
    assert len(chunks) >= 2  # so they run side by side

    one = _imputed_genotypes(reflib, tmp_path / "one", threads=1)
    many = _imputed_genotypes(reflib, tmp_path / "many", threads=len(chunks))

    assert len(one) > 1000
    assert many == one


@needs_htslib
@needs_glimpse
@pytest.mark.parametrize("source", ["option", "config"])
def test_1118_auto_memory_imputes_reads(
    reflib, tmp_path, tmp_path_factory, monkeypatch, source
):
    if source == "config":
        monkeypatch.setitem(settings, "memory_limit", "auto")

    result = api.call.impute(
        api.CallImputeParams(
            input=FIXTURE / "reads.bam",
            ref=reflib,
            outdir=tmp_path,
            threads=2,
            memory="auto" if source == "option" else None,
        )
    )

    assert result.metrics["imputed_sites"] > 1000


@needs_htslib
@needs_glimpse
def test_1118_a_failed_chunk_names_itself_and_writes_no_output(reflib, tmp_path):
    _in, region, binary = imputation_panel.require("chr20", str(reflib), None).chunks[1]
    binary.write_bytes(binary.read_bytes()[:1000])

    with pytest.raises(api.CommandFailed, match=re.escape(f"chr20 chunk 2 ({region})")):
        api.call.impute(
            api.CallImputeParams(
                input=FIXTURE / "reads.bam", ref=reflib, outdir=tmp_path, threads=4
            )
        )
    assert not (tmp_path / "imputed.vcf.gz").exists()


@needs_htslib
@needs_glimpse
def test_1125_imputation_retires_phased_chunks_before_gather(
    reflib: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    files: list[str] = []
    real_popen = subprocess.Popen

    def launch(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        if isinstance(argv, (list, tuple)) and any(
            Path(tool).stem == "bcftools" and subcommand == "concat"
            for tool, subcommand in zip(argv, argv[1:], strict=False)
        ):
            files.extend(path.name for path in scratch.rglob("*.bcf*"))
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    result = api.call.impute(
        api.CallImputeParams(
            input=FIXTURE / "reads.bam",
            ref=reflib,
            outdir=tmp_path / "out",
            threads=2,
        )
    )

    assert "chr20.bcf" in files
    assert not [name for name in files if re.match(r"chr20\.\d+\.bcf", name)]
    sites = result.metrics["imputed_sites"]
    assert isinstance(sites, int) and sites > 1000


@needs_htslib
@needs_glimpse
def test_1125_empty_ligation_does_not_publish_an_imputed_vcf(
    reflib: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_popen = subprocess.Popen

    def launch(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        if (
            isinstance(argv, (list, tuple))
            and "--output" in argv
            and any(Path(arg).stem.casefold() == "glimpse2_ligate" for arg in argv)
        ):
            output = argv[argv.index("--output") + 1]
            argv = [
                sys.executable, "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                output,
            ]  # fmt: skip
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    out = tmp_path / "out"
    with pytest.raises(api.CommandFailed, match=r"GLIMPSE2_ligate wrote no chr20"):
        api.call.impute(
            api.CallImputeParams(
                input=FIXTURE / "reads.bam", ref=reflib, outdir=out, threads=2
            )
        )
    assert not (out / "imputed.vcf.gz").exists()


def _beagle_installed() -> bool:
    prefix = _imputation_env_prefix()
    return bool(prefix and list(prefix.glob("share/beagle-*/beagle.jar")))


@needs_htslib
@needs_glimpse
@pytest.mark.skipif(not _beagle_installed(), reason="imputation env not installed")
@pytest.mark.parametrize(
    ("min_gp", "min_info", "threshold"),
    [(None, None, 0.95), (0.9, None, 0.9), (None, 0.8, 0.95)],
)
def test_beagle_preserves_hom_alt_pass_and_labels_filled_chip_no_calls(
    reflib, tmp_path, tmp_path_factory, monkeypatch, min_gp, min_info, threshold
):
    result = api.call.impute(
        api.CallImputeParams(
            vcf_input=FIXTURE / "chip.vcf.gz",
            ref=reflib,
            outdir=tmp_path / "out",
            threads=2,
            memory="1G",
            min_info=min_info,
            min_gp=min_gp,
        )
    )

    (output,) = [Path(o.path) for o in result.outputs if o.role == "imputed_variants"]
    assert "##wgsextract_imputation=<Tool=Beagle" in _header(output)
    chip, missing = _chip_probes()
    panel_counts = _panel_counts(
        imputation_panel.require("chr20", str(reflib), None).panel
    )
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        rows: dict[int, str] = {}
        filters: list[tuple[str, str, str, str, str]] = []
        with _PYSAM_LOCK, pysam_mod.VariantFile(str(output)) as vf:
            for rec in vf:
                imp = "1" if rec.info.get("IMP") else "."
                rows[rec.pos] = imp
                ac = rec.info.get("WGSE_PANEL_AC")
                ac_str = (
                    ",".join(str(v) for v in ac)
                    if isinstance(ac, tuple)
                    else ("." if ac is None else str(ac))
                )
                an = rec.info.get("WGSE_PANEL_AN")
                an_str = "." if an is None else str(an)
                assert (ac_str, an_str) == panel_counts[
                    str(rec.pos), rec.ref, ",".join(rec.alts or ())
                ]
                dr2 = rec.info.get("DR2")
                if isinstance(dr2, tuple):
                    dr2 = dr2[0] if dr2 else None
                sample = rec.samples[0]
                gp = sample.get("GP")
                gp_str = (
                    ",".join(str(v) for v in gp)
                    if isinstance(gp, tuple)
                    else ("." if gp is None else str(gp))
                )
                gt_str = _gt_str(sample["GT"], sample.phased)
                filt_list = list(rec.filter)
                filt_str = ";".join(filt_list) if filt_list else "."
                filters.append(
                    (imp, "." if dr2 is None else str(dr2), gp_str, gt_str, filt_str)
                )
    else:
        rows = {int(pos): imp for pos, imp in _query(output, "%POS\t%INFO/IMP\n")}
        for pos, ref, alt, ac, an in _query(
            output, "%POS\t%REF\t%ALT\t%WGSE_PANEL_AC\t%WGSE_PANEL_AN\n"
        ):
            assert (ac, an) == panel_counts[pos, ref, alt]
        filters = [
            (imp, dr2, gp, gt, filt)
            for imp, dr2, gp, gt, filt in _query(
                output, "%INFO/IMP\t%INFO/DR2\t[%GP]\t[%GT]\t%FILTER\n"
            )
        ]
    assert {p for p, imp in rows.items() if imp != "1"} == chip
    assert len(rows) > 10 * len(chip)
    confident_hom_alt = [
        filt
        for imp, dr2, gp, gt, filt in filters
        if imp == "1"
        and float(dr2) == 0
        and gt.replace("|", "/") == "1/1"
        and max(map(float, gp.split(","))) >= threshold
    ]
    assert confident_hom_alt
    # #732: a single target's DR2=0 must not turn confident hom-alts into no-calls.
    if min_info is None:
        assert all("ImpLowConf" not in filt for filt in confident_hom_alt)
    else:
        assert all("ImpLowConf" in filt for filt in confident_hom_alt)
    # #732: Beagle otherwise fills a ./., but leaves it unmarked as imputed.
    assert missing and all(rows[pos] == "1" for pos in missing)
    table = api.vcf.export(
        api.VcfExportParams(
            vcf_input=output,
            outdir=tmp_path / "table",
            all_alleles=True,
            no_sqlite=True,
        )
    )
    (tsv,) = [Path(o.path) for o in table.outputs if o.role == "variant_table"]
    with tsv.open(encoding="utf-8") as stream:
        missing_rows = [
            r
            for r in csv.DictReader(stream, delimiter="\t")
            if int(r["pos"]) in missing
        ]
    assert missing_rows and all(
        r["imputed"] == "1" and "." not in r["genotype"] for r in missing_rows
    )
    concordance, sites = _concordance(output)
    # An explicit cohort-style site screen deliberately removes most single-target calls.
    assert sites > (300 if min_info is None else 100)
    assert concordance >= 0.9


def test_impute_takes_reads_or_a_vcf_not_both(tmp_path):
    with pytest.raises(UsageError, match="exactly one of --input"):
        api.CallImputeParams(
            input=FIXTURE / "reads.bam", vcf_input=FIXTURE / "chip.vcf.gz"
        )


@needs_glimpse
def test_ref_imputation_rejects_chromosomes_without_a_panel(tmp_path):
    with pytest.raises(api.CommandFailed, match="chrX is not supported"):
        api.data.get(
            api.DataGetParams(dataset="imputation", chromosomes="chrX", ref=tmp_path)
        )


@needs_glimpse
def test_ref_imputation_checks_free_space_before_downloading(
    tmp_path, panel_downloads, monkeypatch
):
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=10**9))

    with pytest.raises(api.CommandFailed, match=r"needs about 1\.7 GB free"):
        api.data.get(
            api.DataGetParams(dataset="imputation", chromosomes="chr20", ref=tmp_path)
        )
    assert panel_downloads == []


@needs_htslib
@needs_glimpse
def test_impute_without_an_installed_panel_says_how_to_install_it(tmp_path):
    with pytest.raises(api.CommandFailed, match="data get imputation"):
        api.call.impute(
            api.CallImputeParams(
                vcf_input=FIXTURE / "chip.vcf.gz", ref=tmp_path, outdir=tmp_path
            )
        )


@pytest.mark.parametrize("operation", ["impute", "install"])
def test_732_windows_arm64_remains_unsupported(tmp_path, monkeypatch, operation):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "ARM64")
    with pytest.raises(api.CommandFailed, match="Windows ARM64"):
        if operation == "install":
            api.data.get(
                api.DataGetParams(
                    dataset="imputation", ref=tmp_path, chromosomes="chr20"
                )
            )
        else:
            api.call.impute(
                api.CallImputeParams(
                    vcf_input=FIXTURE / "chip.vcf.gz", ref=tmp_path, outdir=tmp_path
                )
            )
    assert "GLIMPSE2_phase" in platform_unavailable_tools()


@pytest.mark.parametrize(
    ("system", "machine"),
    [("win32", "AMD64"), ("darwin", "arm64"), ("linux", "aarch64"), ("linux", "arm64")],
)
@pytest.mark.parametrize("operation", ["impute", "install"])
def test_1398_supported_platforms_validate_missing_tools(
    tmp_path, monkeypatch, operation, system, machine
):
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    # Tool discovery is the OS boundary; no external tools are installed here.
    monkeypatch.setattr(shutil, "which", lambda command: None)
    monkeypatch.setattr(dependencies, "get_tool_path", lambda tool: None)
    assert "GLIMPSE2_phase" not in platform_unavailable_tools()
    with pytest.raises(api.CommandFailed, match="Missing required .*tool"):
        if operation == "install":
            api.data.get(
                api.DataGetParams(
                    dataset="imputation", ref=tmp_path, chromosomes="chr20"
                )
            )
        else:
            api.call.impute(
                api.CallImputeParams(
                    input=FIXTURE / "reads.bam", ref=tmp_path, outdir=tmp_path
                )
            )


def test_1398_apple_silicon_reports_intel_glimpse_without_rosetta(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    binary = tmp_path / "GLIMPSE2_ligate"
    binary.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    launch = subprocess.Popen

    def simulate_rosetta(command, *args, **kwargs):
        if command[0] == str(binary):
            raise OSError(getattr(errno, "EBADARCH", 86), "Bad CPU type in executable")
        return launch(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", simulate_rosetta)
    try:
        with pytest.raises(MissingDependencyError, match="incompatible CPU") as error:
            verify_dependencies(["GLIMPSE2_ligate"])
        assert "Rosetta" in str(error.value)
        assert "pixi install --locked -e imputation" in str(error.value)
    finally:
        dependencies.clear_tool_caches()


@pytest.mark.parametrize(
    ("system", "java_path"),
    [
        ("win32", "Library/bin/java.exe"),
        ("linux", "bin/java"),
        ("darwin", "lib/jvm/bin/java"),
    ],
)
def test_1398_beagle_validates_all_packaged_java_layouts(
    tmp_path, monkeypatch, system, java_path
):
    monkeypatch.setattr(sys, "platform", system)
    with pytest.raises(WGSExtractError, match="Beagle jar missing") as error:
        beagle_command(tmp_path)
    assert str(tmp_path / "share") in str(error.value)
    jar = tmp_path / "share" / "beagle-5.5" / "beagle.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"not the pinned jar")
    java = tmp_path / java_path
    with pytest.raises(WGSExtractError, match="Java executable missing") as error:
        beagle_command(tmp_path)
    assert str(java) in str(error.value)
    assert "OpenJDK" in str(error.value)
    java.parent.mkdir(parents=True)
    java.touch()
    with pytest.raises(WGSExtractError, match="not the pinned Beagle"):
        beagle_command(tmp_path)


@needs_glimpse
@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_732_imputation_never_overwrites_its_source(tmp_path, alias):
    source = tmp_path / "input.vcf.gz"
    source.write_bytes((FIXTURE / "chip.vcf.gz").read_bytes())
    output = tmp_path / "imputed.vcf.gz"
    if alias == "same":
        source.rename(output)
        source = output
    elif alias == "symlink":
        try:
            output.symlink_to(source)
        except OSError:
            pytest.skip("symlinks are unavailable")
    else:
        os.link(source, output)
    before = source.read_bytes()
    with pytest.raises(api.CommandFailed, match="overwrite its input"):
        api.call.impute(api.CallImputeParams(vcf_input=source, outdir=tmp_path))
    assert source.read_bytes() == before


@needs_htslib
@needs_glimpse
@pytest.mark.skipif(not _beagle_installed(), reason="imputation env not installed")
def test_732_lengthless_chip_contig_explains_how_to_verify_build(reflib, tmp_path):
    chip = tmp_path / "lengthless.vcf"
    with gzip.open(FIXTURE / "chip.vcf.gz", "rt", encoding="utf-8") as source:
        chip.write_bytes(re.sub(r",length=\d+", "", source.read()).encode("utf-8"))
    with pytest.raises(api.CommandFailed, match="cannot verify GRCh38") as error:
        api.call.impute(
            api.CallImputeParams(vcf_input=chip, ref=reflib, outdir=tmp_path, threads=2)
        )
    assert "bcftools reheader" in str(error.value)


@needs_htslib
@needs_glimpse
@pytest.mark.skipif(not _beagle_installed(), reason="imputation env not installed")
def test_732_reimputed_source_calls_keep_the_imputed_label(reflib, tmp_path):
    chip = tmp_path / "already-imputed.vcf"
    with gzip.open(FIXTURE / "chip.vcf.gz", "rt", encoding="utf-8") as source:
        lines = source.read().splitlines()
    first = next(i for i, line in enumerate(lines) if not line.startswith("#"))
    fields = lines[first].split("\t")
    fields[7] = "IMP"
    tagged_pos = fields[1]
    lines[first] = "\t".join(fields)
    lines.insert(
        1, '##INFO=<ID=IMP,Number=0,Type=Flag,Description="Previously imputed">'
    )
    chip.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    indexed = Path(bgzip_index(chip))
    result = api.call.impute(
        api.CallImputeParams(
            vcf_input=indexed,
            ref=reflib,
            outdir=tmp_path / "out",
            threads=2,
            memory="1G",
        )
    )
    output = next(Path(o.path) for o in result.outputs if o.role == "imputed_variants")
    imputed = dict(_query(output, "%POS\t%INFO/IMP\n"))
    assert imputed[tagged_pos] == "1"


@needs_htslib
@needs_glimpse
@pytest.mark.parametrize("interruption", ["unfinished", "different-version"])
def test_732_panel_retry_checks_space_for_pending_binary_chunks(
    reflib, panel_downloads, monkeypatch, interruption
):
    marker = next(reflib.glob("imputation/*/chr20/.installed.json"))
    state = json.loads(marker.read_text(encoding="utf-8"))
    if interruption == "unfinished":
        state.pop("chunks")
    else:
        state["glimpse"] = "an older GLIMPSE2 build"
    marker.write_text(json.dumps(state), encoding="utf-8")
    usage = shutil.disk_usage(reflib)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=1))
    fetched = len(panel_downloads)
    with pytest.raises(api.CommandFailed, match="needs about"):
        api.data.get(
            api.DataGetParams(
                dataset="imputation", ref=reflib, chromosomes="chr20", threads=2
            )
        )
    assert len(panel_downloads) == fetched


@needs_htslib
@needs_glimpse
def test_1118_glimpse_version_mismatch_explains_offline_rebuild(
    reflib: Path, panel_downloads: list[str], tmp_path: Path
) -> None:
    reflib = reflib.rename(tmp_path / "custom reference library")
    marker = next(reflib.glob("imputation/*/chr20/.installed.json"))
    state = json.loads(marker.read_text(encoding="utf-8"))
    state["glimpse"] = "an older GLIMPSE2 build"
    marker.write_text(json.dumps(state), encoding="utf-8")
    fetched = len(panel_downloads)
    params = api.CallImputeParams(
        input=FIXTURE / "reads.bam", ref=reflib, outdir=tmp_path / "out", threads=2
    )
    with pytest.raises(api.CommandFailed, match="without downloading") as error:
        api.call.impute(params)
    assert (
        f"wgsextract data get imputation --chromosomes chr20 --ref '{reflib}'"
        in str(error.value)
    )

    api.data.get(
        api.DataGetParams(
            dataset="imputation", ref=reflib, chromosomes="chr20", threads=2
        )
    )
    result = api.call.impute(params)
    assert any(o.role == "imputed_variants" for o in result.outputs)
    assert len(panel_downloads) == fetched


@needs_htslib
@needs_glimpse
def test_1399_glimpse_201_marker_rebuilds_offline_for_210(
    reflib: Path, panel_downloads: list[str]
) -> None:
    """#1399: a GLIMPSE2 2.0.1 panel marker invalidates cleanly on 2.1.0 and
    rebuilds binary chunks from local panel.vcf.gz without downloading."""
    current = imputation_panel.glimpse_version()
    # GLIMPSE2 2.0.1 binaries reported v2.0.0 in their --help banner.
    legacy = "GLIMPSE2_phase v2.0.0 / commit = 88915f7 / release = 2023-04-24"
    if sys.platform != "win32":
        assert "v2.1." in current
        prior_marker = legacy
    else:
        assert "v2.0." in current or "v2.1." in current
        # Windows retains glimpse2-1 (2.0.1) until glimpse2-2 (2.1.0) is published;
        # never skip (os_tests.yml enforces zero skips in imputation tests).
        prior_marker = (
            legacy
            if "v2.1." in current
            else "GLIMPSE2_phase v1.9.9 / commit = prior / release = 2022-01-01"
        )
    assert prior_marker != current
    marker = next(reflib.glob("imputation/*/chr20/.installed.json"))
    state = json.loads(marker.read_text(encoding="utf-8"))
    state["glimpse"] = prior_marker
    marker.write_text(json.dumps(state), encoding="utf-8")

    assert imputation_panel.needed_bytes(["chr20"], str(reflib), version=current) > 0
    with pytest.raises(WGSExtractError, match="without downloading"):
        imputation_panel.require("chr20", str(reflib), current)

    fetched = len(panel_downloads)
    api.data.get(
        api.DataGetParams(
            dataset="imputation", ref=reflib, chromosomes="chr20", threads=2
        )
    )
    assert len(panel_downloads) == fetched
    refreshed = json.loads(marker.read_text(encoding="utf-8"))
    assert refreshed["glimpse"] == current
    assert imputation_panel.require("chr20", str(reflib), current).chunks


@needs_htslib
def test_2642_imputation_threads_and_streaming_summary(tmp_path, monkeypatch):
    from wgsextract_cli.commands.call import imputation as imp

    def effective_bcftools_threads(cmd: list[str]) -> int:
        return 1 + int(cmd[cmd.index("--threads") + 1]) if "--threads" in cmd else 1

    plain = tmp_path / "imp.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr20,length=1000>\n"
        '##FILTER=<ID=ImpLowConf,Description="low">\n'
        '##INFO=<ID=IMP,Number=0,Type=Flag,Description="imp">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="gt">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr20\t10\t.\tA\tG\t.\tPASS\tIMP\tGT\t0/1\n"
        "chr20\t20\t.\tC\tT\t.\tImpLowConf\tIMP\tGT\t1/1\n"
        "chr20\t30\t.\tG\tA\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    vcf = bgzip_index(plain, tmp_path / "imp.vcf.gz")

    before_entries = set(tmp_path.iterdir())
    assert imp._summary(vcf) == {
        "imputed_sites": 2,
        "low_confidence_sites": 1,
        "confident_nonref_genotypes": 1,
    }
    assert set(tmp_path.iterdir()) == before_entries

    recorded_cmds: list[list[str]] = []
    recorded_pipes: list[list[list[str]]] = []
    monkeypatch.setattr(
        imp,
        "run_command",
        lambda cmd, **kw: recorded_cmds.append([str(c) for c in cmd]),
    )
    monkeypatch.setattr(
        imp,
        "run_pipeline",
        lambda stages, **kw: recorded_pipes.append(
            [[str(c) for c in s] for s in stages]
        ),
    )
    imp._label(
        [tmp_path / "chr20.bcf"],
        "GLIMPSE2",
        "2.0.1",
        api.CallImputeParams(input=tmp_path / "r.bam"),
        tmp_path,
        str(tmp_path / "out.vcf.gz"),
        threads="8",
    )
    bgzip_cmd = next(cmd for cmd in recorded_cmds if cmd[0] == "bgzip")
    assert bgzip_cmd[bgzip_cmd.index("-@") + 1] == "8"
    concat_cmd, ann_cmd, filter_cmd = recorded_pipes[-1]
    assert effective_bcftools_threads(concat_cmd) == 2
    assert effective_bcftools_threads(ann_cmd) == 1
    assert effective_bcftools_threads(filter_cmd) == 5
    assert sum(effective_bcftools_threads(s) for s in recorded_pipes[-1]) == 8

    # Low budgets (e.g. 2 across 3 stages) emit no extra worker threads.
    imp._label(
        [tmp_path / "chr20.bcf"],
        "Beagle",
        "5.5",
        api.CallImputeParams(vcf_input=tmp_path / "in.vcf.gz"),
        tmp_path,
        str(tmp_path / "out2.vcf.gz"),
        threads="2",
    )
    assert all("--threads" not in stage for stage in recorded_pipes[-1])


@needs_htslib
def test_2642_beagle_index_validation_and_pipeline_thread_budget(tmp_path, monkeypatch):
    import os
    import shutil

    from wgsextract_cli.commands.call import imputation as imp
    from wgsextract_cli.core.imputation_panel import ChromosomePanel
    from wgsextract_cli.core.utils import run_command

    def effective_bcftools_threads(cmd: list[str]) -> int:
        return 1 + int(cmd[cmd.index("--threads") + 1]) if "--threads" in cmd else 1

    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr20,length=64444167>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="gt">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    rec1 = "chr20\t100\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
    rec2 = "chr20\t200\t.\tC\tT\t.\tPASS\t.\tGT\t1/1\n"

    # 1. Freshly bgzipped and indexed VCF -> usable (-r).
    plain1 = tmp_path / "fresh.vcf"
    plain1.write_text(header + rec1, encoding="utf-8")
    fresh_gz = bgzip_index(plain1, tmp_path / "fresh.vcf.gz")
    assert imp._has_usable_vcf_index(fresh_gz, header) is True

    # 2. Plain VCF with a leftover .tbi sidecar -> NOT usable (must stream -t).
    plain_with_tbi = tmp_path / "plain.vcf"
    plain_with_tbi.write_text(header + rec1 + rec2, encoding="utf-8")
    shutil.copyfile(f"{fresh_gz}.tbi", f"{plain_with_tbi}.tbi")
    assert imp._has_usable_vcf_index(str(plain_with_tbi), header) is False

    # 3. Compressed VCF modified after indexing -> NOT usable (must stream -t).
    updated_plain = tmp_path / "updated_src.vcf"
    updated_plain.write_text(header + rec1 + rec2, encoding="utf-8")
    updated_gz = tmp_path / "updated.vcf.gz"
    with updated_gz.open("wb") as fh:
        run_command(["bgzip", "-c", str(updated_plain)], stdout=fh)
    stale_tbi = Path(f"{updated_gz}.tbi")
    shutil.copyfile(f"{fresh_gz}.tbi", stale_tbi)
    older = updated_gz.stat().st_mtime - 60
    os.utime(stale_tbi, (older, older))
    assert imp._has_usable_vcf_index(str(updated_gz), header) is False

    # Exercise _beagle's prep pipeline on all 3 inputs and check flags & thread budget.
    # Create a tiny real panel BCF so _panel_length reads its header directly.
    panel_vcf = tmp_path / "panel.vcf"
    panel_vcf.write_text(header + rec1, encoding="utf-8")
    panel_bcf = tmp_path / "panel.bcf"
    run_command(["bcftools", "view", "-Ob", "-o", str(panel_bcf), str(panel_vcf)])
    panel = ChromosomePanel(
        chrom="chr20",
        panel=panel_bcf,
        gmap=tmp_path / "gmap.txt",
        plink_map=tmp_path / "map.txt",
        chunks=(),
    )
    monkeypatch.setattr(imp, "pixi_env_prefix", lambda _env: tmp_path)
    monkeypatch.setattr(imp, "beagle_command", lambda _prefix: ["fake-java", "beagle"])
    real_run_pipeline = imp.run_pipeline
    real_run_command = imp.run_command

    captured_pipes: list[list[list[str]]] = []
    gt_records: list[str] = []

    def spy_pipeline(stages, **kw):
        captured_pipes.append([[str(c) for c in s] for s in stages])
        return real_run_pipeline(stages, **kw)

    def fake_beagle_run(cmd, **kw):
        if cmd and str(cmd[0]) == "fake-java":
            gt_arg = next(str(c) for c in cmd if str(c).startswith("gt="))
            gt_path = gt_arg.removeprefix("gt=")
            out_arg = next(str(c) for c in cmd if str(c).startswith("out="))
            out_prefix = out_arg.removeprefix("out=")
            rows = real_run_command(
                ["bcftools", "view", "-H", gt_path], capture_output=True
            ).stdout.splitlines()
            gt_records.extend(rows)
            shutil.copyfile(gt_path, f"{out_prefix}.vcf.gz")
            return None
        if (
            cmd
            and len(cmd) >= 2
            and str(cmd[0]) == "bcftools"
            and str(cmd[1]) == "annotate"
        ):
            out_path = str(cmd[cmd.index("-o") + 1])
            shutil.copyfile(str(cmd[-1]), out_path)
            return None
        return real_run_command(cmd, **kw)

    monkeypatch.setattr(imp, "run_pipeline", spy_pipeline)
    monkeypatch.setattr(imp, "run_command", fake_beagle_run)
    for label, vcf_path, expected_flag, expected_sites in (
        ("fresh", fresh_gz, "-r", 1),
        ("plain_sidecar", str(plain_with_tbi), "-t", 2),
        ("modified_after_index", str(updated_gz), "-t", 2),
    ):
        work = tmp_path / f"work_{label}"
        work.mkdir()
        captured_pipes.clear()
        gt_records.clear()
        imp._beagle(
            api.CallImputeParams(vcf_input=Path(vcf_path)),
            "S",
            [panel],
            "8",
            "1G",
            work,
        )
        prep_stages = captured_pipes[-1]
        assert expected_flag in prep_stages[0]
        assert len(gt_records) == expected_sites
        # All 4 concurrent stages (view, norm, view, annotate) fit within budget 8.
        assert sum(effective_bcftools_threads(s) for s in prep_stages) <= 8


@needs_htslib
@pytest.mark.parametrize("chromosomes", [None, "chr20"])
@pytest.mark.skipif(
    not imputation_host_supported(), reason="requires a supported imputation host"
)
def test_2787_missing_imputation_panel_exits_with_code_3(
    tmp_path: Path, chromosomes: str | None
) -> None:
    """Missing imputation panels must follow the exit-code-3 missing-prerequisite
    contract whether --chromosomes is omitted or named explicitly."""
    empty_reflib = tmp_path / "empty_reflib"
    empty_reflib.mkdir()
    result = api.call.impute(
        api.CallImputeParams(
            vcf_input=FIXTURE / "chip.vcf.gz",
            chromosomes=chromosomes,
            ref=empty_reflib,
            outdir=tmp_path / "out",
        ),
        check=False,
    )
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "public_data_missing"
    assert "data get imputation" in result.error.message


def test_2181_imputation_check_and_list_reject_interrupted_install(
    tmp_path: Path,
) -> None:
    """#2181 P1: empty or partially prepared imputation chromosome dirs fail check and list as missing."""
    from wgsextract_cli.api.data import DataCheckParams, DataListParams

    lib = tmp_path / "reflib"
    lib.mkdir()
    base = imputation_panel.folder(str(lib))

    # Empty chromosome directory created before download failed.
    (base / "chr20").mkdir(parents=True)

    # Prepared panel files without GLIMPSE2 chunks (interrupted mid-install).
    chr21 = base / "chr21"
    chr21.mkdir(parents=True)
    (chr21 / "panel.vcf.gz").write_bytes(b"vcf")
    (chr21 / "map.gmap.gz").write_bytes(b"gmap")
    marker_path = chr21 / imputation_panel._MARKER
    marker_path.write_text(
        json.dumps(
            {
                "layout": imputation_panel.LAYOUT_VERSION,
                "panel_sha256": imputation_panel._PANEL["chr21"][1],
            }
        ),
        encoding="utf-8",
    )

    for chrom in ("chr20", "chr21"):
        res = api.data.check(
            DataCheckParams(dataset="imputation", chromosomes=chrom, ref=lib),
            check=False,
        )
        assert res.exit_code != 0
        assert res.error is not None
        assert chrom in res.error.message

    listing = api.data.list(DataListParams(ref=lib))
    imp_row = next(
        row for row in listing.details["datasets"] if row["id"] == "imputation"
    )
    assert imp_row["installed"] is False
    assert imp_row["status"] == "missing"

    # A marker listing chunks whose referenced binary files are missing (e.g. an
    # interrupted GLIMPSE2 rebuild after bins/ was cleared) must fail verification.
    marker_path.write_text(
        json.dumps(
            {
                "layout": imputation_panel.LAYOUT_VERSION,
                "panel_sha256": imputation_panel._PANEL["chr21"][1],
                "chunks": [["chr21:1-100", "chr21:1-100", "bins/0_chr21.bin"]],
            }
        ),
        encoding="utf-8",
    )
    assert imputation_panel.installed("chr21", str(lib)) is False
    assert imputation_panel.installed_chromosomes(str(lib)) == []
    missing_bin = api.data.check(
        DataCheckParams(dataset="imputation", chromosomes="chr21", ref=lib),
        check=False,
    )
    assert missing_bin.exit_code != 0
    assert missing_bin.error is not None
    assert "chr21" in missing_bin.error.message
    listing_missing_bin = api.data.list(DataListParams(ref=lib))
    imp_row_missing_bin = next(
        row
        for row in listing_missing_bin.details["datasets"]
        if row["id"] == "imputation"
    )
    assert imp_row_missing_bin["installed"] is False
    assert imp_row_missing_bin["status"] == "missing"

    # An empty 0-byte chunk binary file also fails verification.
    chunk_bin = chr21 / "bins" / "0_chr21.bin"
    chunk_bin.parent.mkdir(parents=True)
    chunk_bin.write_bytes(b"")
    assert imputation_panel.installed("chr21", str(lib)) is False
    empty_bin = api.data.check(
        DataCheckParams(dataset="imputation", chromosomes="chr21", ref=lib),
        check=False,
    )
    assert empty_bin.exit_code != 0

    # Complete the consumer artifacts as well as the referenced binary chunk.
    (chr21 / "map.plink").write_text("chr21\t.\t0\t1\n", encoding="utf-8")
    (chr21 / "panel.vcf.gz.tbi").write_bytes(b"index")
    chunk_bin.write_bytes(b"glimpse2-chunk-binary")
    assert imputation_panel.installed("chr21", str(lib)) is True
    assert imputation_panel.installed_chromosomes(str(lib)) == ["chr21"]
    ok = api.data.check(
        DataCheckParams(dataset="imputation", chromosomes="chr21", ref=lib)
    )
    assert ok.exit_code == 0, ok.error
    still_missing = api.data.check(
        DataCheckParams(dataset="imputation", chromosomes="chr20", ref=lib),
        check=False,
    )
    assert still_missing.exit_code != 0

    listing_after = api.data.list(DataListParams(ref=lib))
    imp_row_after = next(
        row for row in listing_after.details["datasets"] if row["id"] == "imputation"
    )
    assert imp_row_after["installed"] is True
    assert imp_row_after["status"] == "installed"


def test_3157_require_uses_one_receipt(tmp_path, monkeypatch):
    base = tmp_path / "chr20"
    base.mkdir()
    for name in ("panel.vcf.gz", "map.gmap.gz", "chunk.bin"):
        (base / name).write_bytes(b"data")
    marker = {
        "layout": imputation_panel.LAYOUT_VERSION,
        "panel_sha256": imputation_panel._PANEL["chr20"][1],
    }
    final = dict(marker, chunks=[["a", "b", "chunk.bin"]])
    receipt = base / imputation_panel._MARKER
    receipt.write_text(json.dumps(marker))
    original_read = Path.read_text

    def replacing_read(path, *args, **kwargs):
        text = original_read(path, *args, **kwargs)
        if path == receipt:
            receipt.write_text(json.dumps(final))
        return text

    monkeypatch.setattr(imputation_panel, "folder", lambda ref: tmp_path)
    monkeypatch.setattr(Path, "read_text", replacing_read)
    from wgsextract_cli.core.errors import DownloadRequired

    with pytest.raises(DownloadRequired):
        imputation_panel.require("chr20", None, None)


def test_3157_disk_probe_stops_at_unavailable_root(monkeypatch):
    monkeypatch.setattr(imputation_panel, "needed_bytes", lambda *a, **kw: 1)
    monkeypatch.setattr(imputation_panel, "glimpse_version", lambda: "test")
    monkeypatch.setattr(imputation_panel, "folder", lambda ref: Path("/missing"))
    calls = 0

    def absent(path):
        nonlocal calls
        calls += 1
        assert calls < 5, "ancestor probe revisited inaccessible root"
        return False

    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", absent)
        with pytest.raises(WGSExtractError, match="inaccessible"):
            imputation_panel.check_disk(["chr20"])
