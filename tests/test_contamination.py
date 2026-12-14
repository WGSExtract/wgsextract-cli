"""`qc contamination` (#616): VerifyBamID2's FREEMIX, recorded as the sample's
`contamination` fact, and what that fact changes downstream: genotype QC
warnings and confidence labels."""

import json
import logging
import os
import shlex
import shutil
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.contamination_helpers import READ as READ_LEN
from tests.contamination_helpers import build_panel, population, reads_bam
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.session_probe_cache import install_session_probe_cache
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import contamination, process_registry, sample_workspace
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.genotype_qc import AUTOSOMES, warn_low_depth
from wgsextract_cli.core.pixi_tools import pixi_env_tool
from wgsextract_cli.core.results import CommandResult, collecting

from .test_variant_confidence import CALLS, _labels, _run, _vcf

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()


def _env_path(env: Mapping[str, str]) -> str | None:
    if os.name == "nt":
        for key, value in env.items():
            if key.upper() == "PATH":
                return value if isinstance(value, str) and value else None
        return None
    value = env.get("PATH")
    return value if isinstance(value, str) and value else None


def _install_guarded_fast_htslib(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any | None, Any, Any]:
    """Install fast_htslib_queries with pid <= 0 terminate_trees filtering and
    strict executable/flag guards."""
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
        return None, real_terminate, _safe_terminate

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
        env = kwargs.get("env")
        env_path: str | None = None
        if env is not None:
            # `utils.run_command` supplies `restricted_hts_env` (which copies PATH);
            # defer to original spawn whenever a custom env omits/empties PATH.
            if not isinstance(env, Mapping):
                return real_spawn(self, name, cmd, factory=factory, **kwargs)
            env_path = _env_path(env)
            if env_path is None:
                return real_spawn(self, name, cmd, factory=factory, **kwargs)
        if os.sep in exe or "/" in exe:
            candidate: str | None = exe
        elif env_path is not None:
            candidate = shutil.which(exe, path=env_path)
        else:
            candidate = shutil.which(exe)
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
    return _guarded_spawn, real_terminate, _safe_terminate


@pytest.fixture(autouse=True)
def _fast_contamination_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    xdg_cache = shared_basetemp_cache(tmp_path_factory, "contamination-xdg")
    xdg_cache.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache))
    guarded_spawn, real_terminate, safe_terminate = _install_guarded_fast_htslib(
        monkeypatch
    )
    trusted = (guarded_spawn,) if guarded_spawn is not None else ()
    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=trusted)
    try:
        yield
    finally:
        for name, mod in list(sys.modules.items()):
            if (
                mod is not None
                and (name == "wgsextract_cli" or name.startswith("wgsextract_cli."))
                and getattr(mod, "terminate_trees", None) is safe_terminate
            ):
                mod.terminate_trees = real_terminate


def _fast_sam_to_bam(lines: list[str], bam_path: Path) -> str:
    """Write a sorted, indexed BAM (and companion .sam) using in-process pysam."""
    if _pysam is None:
        return sam_to_bam(lines, bam_path)
    bam_path.parent.mkdir(parents=True, exist_ok=True)
    sam_path = bam_path.with_suffix(".sam")
    sam_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    unsorted = bam_path.with_suffix(".unsorted.bam")
    with _PYSAM_LOCK:
        prev = _pysam.set_verbosity(0)
        try:
            with (
                _pysam.AlignmentFile(str(sam_path), "r") as src,
                _pysam.AlignmentFile(str(unsorted), "wb", template=src) as dst,
            ):
                for rec in src:
                    dst.write(rec)
            _pysam.sort("-o", str(bam_path), str(unsorted))
            _pysam.index(str(bam_path))
        finally:
            _pysam.set_verbosity(prev)
            unsorted.unlink(missing_ok=True)
    return str(bam_path)


def _copy_gnomad_inputs(
    tmp_path_factory: pytest.TempPathFactory, folder: Path, tmp_path: Path
) -> tuple[str, str]:
    """Copy session-cached sample and gnomAD VCFs (+ .tbi) into this test."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "contamination-inputs")
    cache_dir.mkdir(parents=True, exist_ok=True)
    ready = cache_dir / ".complete"
    if not ready.is_file():
        with build_lock(str(cache_dir / ".lock")):
            if not ready.is_file():
                _vcf(cache_dir / "s.vcf.gz", CALLS[:1])
                _vcf(
                    cache_dir / "gnomad.vcf.gz",
                    ["100 . C T . . AF=0.0001 GT 0/1"],
                    header='##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n',
                )
                ready.write_text("ok", encoding="utf-8")
    sample = folder / "s.vcf.gz"
    gnomad = tmp_path / "gnomad.vcf.gz"
    for src, dst in (
        (cache_dir / "s.vcf.gz", sample),
        (cache_dir / "gnomad.vcf.gz", gnomad),
    ):
        shutil.copy2(src, dst)
        shutil.copy2(Path(f"{src}.tbi"), Path(f"{dst}.tbi"))
    return str(sample), str(gnomad)


def _cached_reads_bam(
    tmp_path_factory: pytest.TempPathFactory,
    pop: dict[str, Any],
    dest: Path,
    person: int,
    other: int | None = None,
    fraction: float = 0.0,
) -> Path:
    """Copy a session-cached synthetic mixture BAM (+ .bai) into ``dest``."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "contamination-reads")
    cache_dir.mkdir(parents=True, exist_ok=True)
    tag = f"p{person}_o{'none' if other is None else other}_f{fraction:.4f}"
    cached = cache_dir / f"{tag}.bam"
    ready = cache_dir / f".{tag}.complete"
    if not ready.is_file():
        with build_lock(str(cache_dir / f".{tag}.lock")):
            if not ready.is_file():
                reads_bam(pop, cached, person, other, fraction)
                ready.write_text("ok", encoding="utf-8")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cached, dest)
    shutil.copy2(Path(f"{cached}.bai"), Path(f"{dest}.bai"))
    return dest


def _genome_folder(tmp_path: Path, freemix: float) -> tuple[Path, Path]:
    """A genome folder whose BAM `qc contamination` measured at ``freemix``."""
    folder = tmp_path / "genome"
    folder.mkdir()
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    bam = folder / "sample.bam"
    bam.write_bytes(b"BAM\x01")
    assert sample_workspace.SampleWorkspace(folder).record(
        contamination.FACT, bam, freemix, method="VerifyBamID2", confidence="high"
    )
    return folder, bam


@needs_htslib
@pytest.mark.parametrize(("freemix", "label"), [(0.08, "moderate"), (0.004, "high")])
def test_contaminated_sample_caps_its_findings_at_moderate(
    tmp_path, tmp_path_factory, freemix, label
):
    folder, _bam = _genome_folder(tmp_path, freemix)
    sample, gnomad = _copy_gnomad_inputs(tmp_path_factory, folder, tmp_path)
    document = _run(tmp_path, "annotate", "gnomad", "--vcf-input", sample, "--gnomad-file",
                    gnomad, "--max-af", "0.01", "--outdir", str(folder))  # fmt: skip
    reasons = "sample_contaminated" if label == "moderate" else "."
    assert _labels(folder / "gnomad_af_lt_0.01.vcf.gz") == [f"100:{label}:{reasons}"]
    codes = {w["code"] for w in document["warnings"]}
    assert (contamination.WARNING in codes) == (label == "moderate")


@needs_htslib
def test_findings_written_outside_the_genome_folder_are_capped_too(
    tmp_path, tmp_path_factory
):
    """PR #631 review: `annotate gnomad --outdir elsewhere` labels intermediates
    outside the genome folder; the input's estimate still applies."""
    folder, _bam = _genome_folder(tmp_path, 0.08)
    sample, gnomad = _copy_gnomad_inputs(tmp_path_factory, folder, tmp_path)
    out = tmp_path / "elsewhere"
    document = _run(tmp_path, "annotate", "gnomad", "--vcf-input", sample, "--gnomad-file",
                    gnomad, "--max-af", "0.01", "--outdir", str(out))  # fmt: skip
    assert _labels(out / "gnomad_af_lt_0.01.vcf.gz") == [
        "100:moderate:sample_contaminated"
    ]
    assert contamination.WARNING in {w["code"] for w in document["warnings"]}


@needs_htslib
def test_genotype_qc_warns_about_a_contaminated_alignment(tmp_path):
    folder, _ = _genome_folder(tmp_path, 0.06)
    seq = "ACGT" * 25
    bam = _fast_sam_to_bam(
        ["@SQ\tSN:chr1\tLN:1000",
         f"r1\t0\tchr1\t1\t60\t100M\t*\t0\t0\t{seq}\t{'I' * 100}"],
        folder / "other.bam",
    )  # fmt: skip
    result = CommandResult("test")
    with collecting(result):
        warn_low_depth(bam, {AUTOSOMES}, min_depth=0)
    [warning] = [w for w in result.warnings if w.code == contamination.WARNING]
    assert warning.details["freemix"] == 0.06


@needs_htslib
def test_t2t_input_needs_its_own_panel(tmp_path, caplog, monkeypatch):
    from types import SimpleNamespace

    from wgsextract_cli.api import _platform_support

    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    bam = _fast_sam_to_bam(["@SQ\tSN:chr1\tLN:248387328"], tmp_path / "t2t.bam")
    result = api.qc.contamination(
        api.QcContaminationParams(input=Path(bam)), check=False
    )
    assert result.exit_code == 1
    assert "T2T" in result.error.message and "--svd-prefix" in result.error.message


# --- the real VerifyBamID2, on a synthetic population ---------------------------


def _verifybamid2() -> list[str] | None:
    command = pixi_env_tool("verifybamid2")
    return shlex.split(command) if command else None


@pytest.fixture(scope="module")
def panel(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        install_session_probe_cache(mp, tmp_path_factory)
        command = _verifybamid2()
    if command is None:
        pytest.skip("VerifyBamID2 isn't installed (pixi install -e verifybamid2)")
    pop = population(tmp_path_factory.mktemp("population"))
    return pop, build_panel(pop, command)


@needs_htslib
@pytest.mark.parametrize(
    ("fraction", "low", "high"), [(0.0, 0.0, 0.02), (0.10, 0.07, 0.13)]
)
def test_freemix_measures_a_mixture_and_is_recorded(
    tmp_path, tmp_path_factory, panel, fraction, low, high
):
    """#1087: reports go in WGSEv6/, leaving the lab's input folder untouched."""
    pop, prefix = panel
    folder = tmp_path / "genome"
    folder.mkdir()
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    bam = _cached_reads_bam(
        tmp_path_factory, pop, folder / "s.bam", 0, 1 if fraction else None, fraction
    )
    result = api.qc.contamination(
        api.QcContaminationParams(
            input=bam, ref=pop["fasta"], svd_prefix=str(prefix), threads=1
        )
    )
    freemix = result.metrics["freemix"]
    assert low <= freemix <= high
    out = folder / "WGSEv6"
    report = out / "s.contamination.selfSM"
    assert report.is_file() and (out / "s.contamination.Ancestry").is_file()
    assert not list(folder.glob("s.contamination.*"))
    assert Path(result.manifest).parent == out / "manifests"
    assert (
        json.loads(Path(result.manifest).read_text(encoding="utf-8"))["metrics"][
            "freemix"
        ]
        == freemix
    )
    fact = sample_workspace.SampleWorkspace(folder).fact(contamination.FACT, bam)
    assert fact is not None and fact.value == freemix
    codes = {w.code for w in result.warnings}
    assert (contamination.WARNING in codes) == (fraction > 0)


@needs_htslib
def test_a_missing_svd_panel_is_a_usage_error(
    tmp_path, tmp_path_factory, panel, caplog
):
    pop, _prefix = panel
    bam = _cached_reads_bam(tmp_path_factory, pop, tmp_path / "s.bam", 0)
    with caplog.at_level(logging.ERROR):
        result = api.qc.contamination(
            api.QcContaminationParams(
                input=bam, ref=pop["fasta"], svd_prefix=str(tmp_path / "none")
            ),
            check=False,
        )
    assert result.exit_code == 2
    assert ".UD" in result.error.message


def _renamed_panel(prefix: str, folder: Path, rename) -> str:
    """A copy of the panel with its contigs renamed (chr20 to 20, say)."""
    folder.mkdir()
    local = str(folder / "panel")
    for suffix, sep in ((".bed", "\t"), (".mu", ":")):
        lines = (
            Path(prefix + suffix).read_text(encoding="utf-8").splitlines(keepends=True)
        )
        Path(local + suffix).write_text(
            "".join(
                rename(ln.partition(sep)[0]) + sep + ln.partition(sep)[2]
                for ln in lines
            ),
            encoding="utf-8",
        )
    for suffix in (".UD", ".V"):
        if Path(prefix + suffix).is_file():
            shutil.copy2(prefix + suffix, local + suffix)
    return local


@needs_htslib
def test_a_chromosome_only_bam_matches_a_panel_named_without_chr(
    tmp_path, tmp_path_factory, panel
):
    """PR #631 review: a chr20-only BAM (no chr1 to tell its naming) against
    a panel naming the contig 20."""
    pop, prefix = panel
    numeric = _renamed_panel(
        prefix, tmp_path / "numeric", lambda c: c.removeprefix("chr")
    )
    bam = _cached_reads_bam(tmp_path_factory, pop, tmp_path / "s.bam", 0, 1, 0.10)
    result = api.qc.contamination(
        api.QcContaminationParams(
            input=bam, ref=pop["fasta"], svd_prefix=numeric, threads=1
        )
    )
    assert 0.07 <= result.metrics["freemix"] <= 0.13


@needs_htslib
def test_no_reads_at_panel_sites_records_no_estimate(tmp_path, panel):
    """PR #631 review: an extract with no reads at any panel site (mtDNA only,
    full sequence dictionary) must not record a meaningless FREEMIX."""
    pop, prefix = panel
    folder = tmp_path / "genome"
    folder.mkdir()
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    seq = pop["seq"][:READ_LEN]
    bam = Path(_fast_sam_to_bam(
        ["@SQ\tSN:chr20\tLN:1200000", "@SQ\tSN:chrM\tLN:16569",
         f"r1\t0\tchrM\t1\t60\t{READ_LEN}M\t*\t0\t0\t{seq}\t{'I' * READ_LEN}"],
        folder / "mt.bam",
    ))  # fmt: skip
    result = api.qc.contamination(
        api.QcContaminationParams(
            input=bam, ref=pop["fasta"], svd_prefix=prefix, threads=1
        ),
        check=False,
    )
    assert result.exit_code == 1
    assert "no reads" in result.error.message
    assert "freemix" not in result.metrics
    assert (
        sample_workspace.SampleWorkspace(folder).fact(contamination.FACT, bam) is None
    )
