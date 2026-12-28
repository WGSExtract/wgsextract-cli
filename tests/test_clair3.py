import gzip
import hashlib
import logging
import os
import platform
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.disk_volumes import GIB, Volumes
from tests.fake_tool_launchers import expose_tool_fakes, require_bare_name_fakes
from tests.fakes.clair3 import FakeClair3
from tests.fakes.docker import FakeDocker
from tests.fakes.gpu import fake_image_torch, fake_nvidia_smi, set_gpus
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    caller_output_names,
    needs_tools,
    require_runnable,
    snp_sample,
    vcf_calls,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.cli.parser import parse_args
from wgsextract_cli.cli.platform_support import verify_platform_support
from wgsextract_cli.commands.call import clair3, clair3_models
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.resource_estimates import estimate_clair3
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    WGSExtractError,
    run_command,
)

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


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


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_caller_fakes(monkeypatch)
    _install_guarded_fast_htslib(monkeypatch)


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


class _CachedSnpSample:
    """Private copy of cached BAM/FASTA inputs with an on-demand private-ref CRAM."""

    def __init__(self, work: Path, calls: list[tuple[str, ...]]) -> None:
        self._work = work
        self.ref = str(work / "ref.fa")
        self.bam = str(work / "s.bam")
        self.calls = calls

    @property
    def cram(self) -> str:
        cram_path = self._work / "s.cram"
        if not cram_path.is_file():
            run_command(
                [
                    "samtools",
                    "view",
                    "-C",
                    "-T",
                    self.ref,
                    "-o",
                    str(cram_path),
                    self.bam,
                ]
            )
            run_command(["samtools", "index", str(cram_path)])
        return str(cram_path)


def _cached_snp_sample(
    cache_dir: Path, work: Path, read_group: str = "@RG\tID:rg\tSM:S"
) -> _CachedSnpSample:
    """Copy a session-local atomic snp_sample BAM/FASTA into ``work``."""
    digest = hashlib.sha256(read_group.encode("utf-8")).hexdigest()[:16]
    root = cache_dir / f"sample-{digest}"
    names = ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai")
    complete = root / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"sample-{digest}.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not complete.is_file():
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    built = snp_sample(staging, read_group)
                    _clear_path(staging / "s.cram")
                    _clear_path(staging / "s.cram.crai")
                    (staging / "calls.txt").write_text(
                        "\n".join("\t".join(row) for row in built.calls) + "\n",
                        encoding="utf-8",
                    )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
    work.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copyfile(root / name, work / name)
    calls = [
        tuple(line.split("\t"))
        for line in (root / "calls.txt").read_text(encoding="utf-8").splitlines()
        if line
    ]
    return _CachedSnpSample(work, calls)


@pytest.fixture(scope="module")
def _sample_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "clair3-samples")


def run_wgsextract(*argv: str) -> None:
    args, _ = parse_args(*cached_lazy_parser(), list(argv))
    args.func(args)


# Found before fake_pixi replaces PATH.
CORE_TOOLS = {
    tool: shutil.which(tool) for tool in ("samtools", "bcftools", "bgzip", "tabix")
}
DORADO_V500 = "@RG\tID:run_dna_r10.4.1_e8.2_400bps_sup@v5.0.0\tDS:basecall_model=dna_r10.4.1_e8.2_400bps_sup@v5.0.0\n"


def make_model(root: Path, name: str, content: bytes = b"weights") -> Path:
    model = root / name
    model.mkdir(parents=True)
    for file in clair3.MODEL_FILES:
        (model / file).write_bytes(content)
    return model


@pytest.fixture
def linux_x86(monkeypatch):
    """A host Clair3 supports."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


def _clair3_on_path(tmp_path, monkeypatch, version="2.0.5") -> FakeClair3:
    """Clair3 on PATH with empty bundled models and no configured model."""
    bindir = tmp_path / "clair3" / "bin"
    fake = FakeClair3(bindir, shutil.which("bcftools") or "bcftools", version)
    expose_tool_fakes(monkeypatch, bindir, "run_clair3.sh")
    monkeypatch.delitem(clair3.settings, "clair3_model", raising=False)
    clear_tool_caches()
    return fake


@pytest.fixture
def clair3_on_path(tmp_path, monkeypatch) -> FakeClair3:
    """A launcher and model directory that tests can discover without calling."""
    return _clair3_on_path(tmp_path, monkeypatch)


@pytest.fixture
def fake_clair3(request, tmp_path, monkeypatch) -> FakeClair3:
    require_bare_name_fakes()
    return _clair3_on_path(tmp_path, monkeypatch, getattr(request, "param", "2.0.5"))


@pytest.mark.parametrize(
    ("header", "model"),
    [
        (DORADO_V500, "r1041_e82_400bps_sup_v500"),
        (
            "@PG\tID:basecaller\tPN:dorado\tCL:dorado basecaller "
            "dna_r10.4.1_e8.2_400bps_hac@v4.1.0 pod5/\n",
            "r1041_e82_400bps_hac_v410",
        ),
        ("@RG\tID:x\tDS:basecall_model=dna_r9.4.1_450bps_hac\n", "r941_prom_sup_g5014"),
        (
            "@RG\tID:x\tDS:basecall_model=dna_r9.4.1_e8_fast@v3.4\n",
            "r941_prom_sup_g5014",
        ),
        (
            "@RG\tID:x\tDS:basecall_model=dna_r10.4_e8.1_sup@v3.4\n",
            "r104_e81_sup_g5015",
        ),
    ],
)
def test_basecaller_metadata_selects_model(header, model):
    (chemistry,) = clair3.basecaller_chemistries(header)
    assert clair3.model_for_chemistry(chemistry) == model


def test_only_read_group_and_program_lines_are_metadata():
    header = "@CO\tdna_r9.4.1_450bps_hac\n@RG\tID:x\tSM:HG002\n"
    assert clair3.basecaller_chemistries(header) == set()


def test_model_precedence_cli_then_config_then_metadata(
    tmp_path, monkeypatch, clair3_on_path
):
    for name in ("cli", "config"):
        make_model(tmp_path, name)
    make_model(clair3_on_path.models, "r1041_e82_400bps_sup_v500", b"corrupt")

    pick = clair3.select_model
    monkeypatch.setitem(clair3.settings, "clair3_model", str(tmp_path / "config"))
    assert pick(str(tmp_path / "cli"), DORADO_V500) == tmp_path / "cli"
    assert pick(None, DORADO_V500) == tmp_path / "config"
    monkeypatch.delitem(clair3.settings, "clair3_model")
    # The metadata picks the bundled model, whose weights are then checked.
    with pytest.raises(
        WGSExtractError, match=r"models.r1041_e82_400bps_sup_v500.\w+\.pt doesn't match"
    ):
        pick(None, DORADO_V500)


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        ("@HD\tVN:1.6\n", "doesn't name a known basecaller"),
        (
            DORADO_V500 + "@RG\tID:b\tDS:basecall_model=dna_r9.4.1_450bps_hac\n",
            "several basecaller models",
        ),
    ],
)
def test_unknown_or_mixed_basecaller_requires_model(clair3_on_path, header, reason):
    with pytest.raises(WGSExtractError, match=f"{reason}.*--model"):
        clair3.select_model(None, header)


def test_refusal_lists_only_bundled_ont_models(clair3_on_path):
    for name in ("hifi_revio", "r1041_e82_400bps_sup_v520_with_mv", "ont"):
        make_model(clair3_on_path.models, name)
    with pytest.raises(WGSExtractError, match=r"Bundled ONT models: ont\.$"):
        clair3.select_model(None, "")


def test_missing_pinned_model_names_its_download(clair3_on_path):
    with pytest.raises(
        WGSExtractError, match="clair3_models_rerio_pytorch/r1041_e82_400bps_sup_v420"
    ):
        clair3.select_model("r1041_e82_400bps_sup_v420", "@HD\tVN:1.6\n")


@pytest.mark.parametrize(
    "model",
    [
        "r941_prom_sup_g5014",
        "r104_e81_sup_g5015",
        "r1041_e82_260bps_sup_v400",
        "hifi_revio",
        "ilmn",
        "r1041_e82_400bps_sup_v520_with_mv",
    ],
)
def test_wrong_chemistry_or_platform_model_is_refused(model):
    with pytest.raises(WGSExtractError, match="Clair3 model"):
        clair3.check_model_matches(model, clair3.basecaller_chemistries(DORADO_V500))


def test_other_basecaller_version_only_warns(caplog):
    clair3.check_model_matches(
        "r1041_e82_400bps_hac_v410", clair3.basecaller_chemistries(DORADO_V500)
    )
    assert "different basecaller accuracy" in caplog.text
    assert "r1041_e82_400bps_sup_v500" in caplog.text


def test_r9_model_accepts_any_r9_reads(caplog):
    reads = clair3.basecaller_chemistries(
        "@RG\tID:x\tDS:basecall_model=dna_r9.4.1_450bps_hac\n"
    )
    clair3.check_model_matches("r941_prom_hac_g360+g422", reads)
    clair3.check_model_matches("ont_guppy5", reads)
    assert not caplog.text


def test_model_checksums_are_verified(tmp_path, monkeypatch, caplog):
    good = hashlib.sha256(b"weights").hexdigest()
    pins = {
        "pinned": {
            "url": "https://example.org/pinned/",
            "files": dict.fromkeys(clair3.MODEL_FILES, good),
        }
    }
    monkeypatch.setattr(clair3_models, "pinned_models", lambda: pins)

    clair3.verify_model(make_model(tmp_path / "ok", "pinned"))
    with pytest.raises(WGSExtractError, match="pinned SHA-256.*example.org/pinned"):
        clair3.verify_model(make_model(tmp_path / "bad", "pinned", b"corrupt"))
    clair3.verify_model(make_model(tmp_path, "custom"))
    assert "custom has no pinned checksum" in caplog.text


def test_pinned_manifest_covers_bundled_ont_defaults():
    pins = clair3.pinned_models()
    for name in (
        "r941_prom_sup_g5014",
        "r1041_e82_400bps_sup_v500",
        "r104_e81_sup_g5015",
    ):
        assert set(pins[name]["files"]) == set(clair3.MODEL_FILES)


def test_v1_tensorflow_model_directory_is_refused(tmp_path):
    model = tmp_path / "r941_prom_sup_g5014"
    model.mkdir()
    (model / "pileup.index").write_text("", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="PyTorch models"):
        clair3.resolve_model(str(model), None)


DORADO_RG = (
    "@RG\tID:rg\tSM:HG002\tPL:ONT\tDS:basecall_model=dna_r10.4.1_e8.2_400bps_sup@v5.0.0"
)


@needs_tools("samtools", "bcftools", "tabix")
def test_clair3_calls_the_region_for_the_reads_sample(
    tmp_path, monkeypatch, linux_x86, fake_clair3, open_stdin, _sample_cache_dir
):
    """Clair3 gets the region as a BED, the sample name, a closed stdin and no
    PYTHONPATH of ours; its merged VCF is published and its work folder removed."""
    require_runnable("samtools", "bcftools", "tabix")
    reads = _cached_snp_sample(_sample_cache_dir, tmp_path, DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "our-site-packages"))
    outdir = tmp_path / "out"
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref,
        "--outdir", str(outdir), "--model", str(model), "-r", "chr1:900-1100",
    )  # fmt: skip

    vcf = outdir / "s_snp.indel.clair3.vcf.gz"
    assert _vcf_calls_fast(vcf) == reads.calls[:1]
    samples = run_command(["bcftools", "query", "-l", str(vcf)], capture_output=True)
    assert samples.stdout.split() == ["HG002"]
    assert caller_output_names(outdir) == [
        "s_snp.indel.clair3.vcf.gz",
        "s_snp.indel.clair3.vcf.gz.tbi",
    ]
    (run,) = fake_clair3.runs()
    assert run["bed"] == "chr1\t899\t1100\n"
    # contract: Nanopore reads called with the chosen model.
    assert (run["opts"]["platform"], run["model"]) == ("ont", str(model.resolve()))


def as_cram(reads, version: str, path: Path) -> str:
    run_command(
        ["samtools", "view", "-C", "--output-fmt-option", f"version={version}",
         "-T", reads.ref, "-o", str(path), reads.bam]
    )  # fmt: skip
    run_command(["samtools", "index", str(path)])
    return str(path)


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize(
    ("fake_clair3", "version", "staged"),
    [
        ("2.0.3", "3.0", False),
        ("2.0.3", "3.1", True),
        ("2.0.5", "3.1", False),
        # An unreadable version may be an old htslib: stage to be safe.
        ("unknown", "3.1", True),
    ],
    indirect=["fake_clair3"],
)
def test_clair3_reads_cram_31(
    tmp_path, linux_x86, fake_clair3, caplog, version, staged, _sample_cache_dir
):
    """#604: before 2.0.5, Clair3's bundled htslib fails on CRAM 3.1, so those
    reads are called from a temporary CRAM 3.0 copy; 2.0.5 reads CRAM 3.1
    itself (#613). Either way the calls match the BAM's."""
    require_runnable("samtools", "bcftools", "tabix")
    reads = _cached_snp_sample(_sample_cache_dir, tmp_path, DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    cram = as_cram(reads, version, tmp_path / f"v{version}.cram")
    before = Path(cram).read_bytes()
    # A spaced output folder must not split the staged region (Copilot on #607).
    outdir = tmp_path / "out dir"
    with caplog.at_level("INFO"):
        run_wgsextract(
            "call", "small", "--caller", "clair3", "--input", cram, "--ref", reads.ref,
            "--outdir", str(outdir), "--model", str(model), "-r", "chr1:900-1100",
        )  # fmt: skip

    (run,) = fake_clair3.runs()
    assert run["cram_version"] == ([3, 0] if staged else [3, int(version[-1])])
    assert ("Transcoding CRAM" in caplog.text) == staged
    expected_vcf = f"v{version}_snp.indel.clair3.vcf.gz"
    assert _vcf_calls_fast(outdir / expected_vcf) == reads.calls[:1]
    assert caller_output_names(outdir) == [
        expected_vcf,
        f"{expected_vcf}.tbi",
    ]
    assert Path(cram).read_bytes() == before


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("reads_format", ["bam", "cram"])
def test_clair3_calls_from_paths_with_spaces(
    tmp_path, linux_x86, fake_clair3, reads_format, _sample_cache_dir
):
    """#623: Clair3 splits paths at spaces and then calls nothing; reads,
    reference, model and output under a user folder with a space must still
    give the same calls as without it."""
    require_runnable("samtools", "bcftools", "tabix")
    home = tmp_path / "John Smith"
    home.mkdir()
    reads = _cached_snp_sample(_sample_cache_dir, home, DORADO_RG)
    model = make_model(home / "clair3 models", "my r1041 model")
    source = reads.bam
    if reads_format == "cram":
        source = as_cram(reads, "3.0", home / "my reads.cram")
    outdir = home / "wgse out"
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", source, "--ref", reads.ref,
        "--outdir", str(outdir), "--model", str(model), "-r", "chr1:900-1100",
    )  # fmt: skip

    expected_vcf = (
        "my reads_snp.indel.clair3.vcf.gz"
        if reads_format == "cram"
        else "s_snp.indel.clair3.vcf.gz"
    )
    assert _vcf_calls_fast(outdir / expected_vcf) == reads.calls[:1]
    assert caller_output_names(outdir) == [
        expected_vcf,
        f"{expected_vcf}.tbi",
    ]
    # The header names the user's files, not Clair3's deleted links (#633).
    header = header_lines(outdir / expected_vcf)
    assert f"##reference={reads.ref}" in header
    (cmdline,) = [line for line in header if line.startswith("##cmdline=")]
    for option in (f"--bam_fn={source}", f"--ref_fn={reads.ref}",
                   f"--model_path={model}"):  # fmt: skip
        assert option in cmdline
    assert "wgse_clair3_" not in cmdline.split("--output=")[0]


def header_lines(vcf: Path) -> list[str]:
    result = run_command(["bcftools", "view", "-h", str(vcf)], capture_output=True)
    return result.stdout.splitlines()


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("relative", [".", ".."])
def test_clair3_model_given_as_dot_or_dotdot(
    tmp_path, monkeypatch, linux_x86, fake_clair3, relative, _sample_cache_dir
):
    """#633 review: --model . or .. names the real model folder, whose name
    Clair3 reads, instead of failing on an empty link name."""
    require_runnable("samtools", "bcftools", "tabix")
    reads = _cached_snp_sample(_sample_cache_dir, tmp_path, DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    (model / "sub").mkdir()
    monkeypatch.chdir(model if relative == "." else model / "sub")
    outdir = tmp_path / "out"
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref,
        "--outdir", str(outdir), "--model", relative, "-r", "chr1:900-1100",
    )  # fmt: skip

    assert _vcf_calls_fast(outdir / "s_snp.indel.clair3.vcf.gz") == reads.calls[:1]
    (run,) = fake_clair3.runs()
    assert Path(run["opts"]["model_path"]).name == "my_r1041_model"
    assert run["model"] == str(model.resolve())


@needs_tools("samtools", "bcftools", "tabix")
def test_clair3_links_go_in_the_configured_temp_directory(
    tmp_path, monkeypatch, linux_x86, fake_clair3, _sample_cache_dir
):
    """#633 review: Clair3's space-free links follow temp_directory in
    config.toml, not the system temp folder, and a spaced one is refused with
    advice on choosing another. Paths without spaces need no links (#635)."""
    require_runnable("samtools", "bcftools", "tabix")
    home = tmp_path / "John Smith"
    home.mkdir()
    reads = _cached_snp_sample(_sample_cache_dir, home, DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    spaced = tmp_path / "system temp"
    spaced.mkdir()
    monkeypatch.setenv("TMPDIR", str(spaced))
    monkeypatch.setattr(tempfile, "tempdir", None)
    chosen = tmp_path / "scratch"
    chosen.mkdir()
    monkeypatch.setitem(clair3.settings, "temp_directory", str(chosen))
    args = ("call", "small", "--caller", "clair3", "--ref", reads.ref, "--model", str(model),
            "-r", "chr1:900-1100")  # fmt: skip
    run_wgsextract(*args, "--input", reads.bam, "--outdir", str(tmp_path / "out"))
    (run,) = fake_clair3.runs()
    assert run["opts"]["bam_fn"].startswith(str(chosen))
    assert (
        _vcf_calls_fast(tmp_path / "out" / "s_snp.indel.clair3.vcf.gz")
        == reads.calls[:1]
    )

    plain = _cached_snp_sample(_sample_cache_dir, tmp_path, DORADO_RG)
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--ref", plain.ref, "--model", str(model),
        "-r", "chr1:900-1100", "--input", plain.bam,
        "--outdir", str(tmp_path / "o3"),
    )  # fmt: skip
    assert (
        _vcf_calls_fast(tmp_path / "o3" / "s_snp.indel.clair3.vcf.gz")
        == plain.calls[:1]
    )

    monkeypatch.setitem(clair3.settings, "temp_directory", str(spaced))
    with pytest.raises(WGSExtractError, match="temp_directory"):
        run_wgsextract(*args, "--input", reads.bam, "--outdir", str(tmp_path / "o2"))
    assert len(fake_clair3.runs()) == 2


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize(
    ("log", "stderr"),
    [
        ("log/1_call_var_bam_pileup.log", ""),
        # CheckEnvs and SortVcf write only to the top-level log.
        ("run_clair3.log", ""),
        ("log/1_call_var_bam_pileup.log", "parallel: Warning: job killed"),
    ],
)
def test_clair3_failure_reports_clair3s_own_errors(
    tmp_path, linux_x86, fake_clair3, log, stderr, _sample_cache_dir
):
    """#604: Clair3 reports errors on stdout and in its logs, not stderr; the
    failure must show them instead of "no error output", and keep any stderr."""
    require_runnable("samtools", "bcftools", "tabix")
    reads = _cached_snp_sample(_sample_cache_dir, tmp_path, DORADO_RG)
    model = make_model(tmp_path, "my_r1041_model")
    fake_clair3.fail(
        "[ERROR] Failed to read alignment record (BAM/CRAM decode error).",
        log=log,
        stderr=stderr,
    )
    outdir = tmp_path / "out"
    with pytest.raises(WGSExtractError) as failure:
        run_wgsextract(
            "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref,
            "--outdir", str(outdir), "--model", str(model),
        )  # fmt: skip
    message = str(failure.value)
    assert "Failed to read alignment record" in message
    assert "no error output" not in message
    assert stderr in message
    assert list(outdir.iterdir()) == []


@needs_tools("samtools")
def test_non_ont_input_is_refused(tmp_path, linux_x86, fake_clair3, _sample_cache_dir):
    require_runnable("samtools", "bcftools", "tabix")
    reads = _cached_snp_sample(
        _sample_cache_dir, tmp_path, "@RG\tID:rg\tSM:HG002\tPL:PACBIO"
    )
    with pytest.raises(WGSExtractError, match="looks like pacbio"):
        run_wgsextract(
            "call",
            "small",
            "--caller",
            "clair3",
            "--input",
            reads.bam,
            "--ref",
            reads.ref,
        )
    assert fake_clair3.runs() == []


@pytest.mark.parametrize(
    ("header", "sample"),
    [
        ("@RG\tID:a\tSM:HG002\n@RG\tID:b\tSM:HG002\n", "HG002"),
        ("@RG\tID:a\n", "reads"),
    ],
)
def test_sample_name_comes_from_read_groups(header, sample):
    assert clair3.sample_name(header, "/data/reads.sorted.bam") == sample


def test_several_samples_are_refused():
    with pytest.raises(WGSExtractError, match="several samples"):
        clair3.sample_name("@RG\tID:a\tSM:A\n@RG\tID:b\tSM:B\n", "reads.bam")


def test_mixed_platform_read_groups_are_refused():
    clair3.require_ont_read_groups("@RG\tID:a\tPL:ONT\n@RG\tID:b\n")
    with pytest.raises(WGSExtractError, match="ILLUMINA, ONT"):
        clair3.require_ont_read_groups("@RG\tID:a\tPL:ONT\n@RG\tID:b\tPL:ILLUMINA\n")


@pytest.mark.skipif(
    sys.platform == "win32", reason="a batch file can't take a multi-line argument"
)
def test_missing_clair3_names_its_pixi_environment(fake_pixi, monkeypatch, linux_x86):
    # The host has the core tools, and the lockfile has clair3 for this platform.
    for tool, found in CORE_TOOLS.items():
        if not found:
            pytest.skip(f"{tool} is not on PATH")
        (fake_pixi.host_bin / tool).symlink_to(found)
    monkeypatch.setattr(sys, "prefix", str(fake_pixi.env("default")))
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "default")
    fake_pixi.env("clair3", locked=("clair3",), installed=False)
    clear_tool_caches()

    with pytest.raises(MissingDependencyError, match=r"run_clair3\.sh.*-e clair3"):
        run_wgsextract("call", "small", "--caller", "clair3", "--input", "reads.bam")


def test_windows_is_refused_before_inputs_are_resolved(monkeypatch):
    args, _ = parse_args(
        *cached_lazy_parser(),
        ["call", "small", "--caller", "clair3", "--input", "reads.bam"],
    )
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(WGSExtractError, match="not available on Windows.*WSL2"):
        verify_platform_support(args)


@pytest.mark.parametrize(
    ("host", "machine"),
    [
        ("linux", "x86_64"),
        ("linux", "aarch64"),
        ("linux", "arm64"),
        ("darwin", "arm64"),
    ],
)
def test_bioconda_clair3_platforms_are_allowed(monkeypatch, host, machine):
    """#613: Clair3 2.0.5 is built for Linux x86-64 and ARM64 and Apple Silicon."""
    monkeypatch.setattr(sys, "platform", host)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    clair3.require_supported_platform()


def test_intel_macos_is_refused(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    with pytest.raises(WGSExtractError, match="no Clair3 2.x build"):
        clair3.require_supported_platform()


# Clair3 on an NVIDIA GPU (#639) ---------------------------------------------


@pytest.fixture
def clair3_gpu(request, tmp_path, tmp_path_factory, monkeypatch):
    """A GPU host: an RTX 3090 with nothing else on it, Docker's NVIDIA runtime
    and HKU's Clair3 GPU image, whose /opt/bin holds FakeClair3 (2.0.6, or the
    version given by indirect parametrization) and whose PyTorch has CUDA; no
    Clair3 on PATH."""
    require_bare_name_fakes()
    monkeypatch.setattr(clair3, "verify_gpu", clair3.verify_cuda)
    require_runnable("samtools", "bcftools", "tabix")
    image_bin = tmp_path / "image" / "bin"
    version = getattr(request, "param", "2.0.6")
    fake = FakeClair3(image_bin, CORE_TOOLS["bcftools"] or "bcftools", version)
    fake_image_torch(image_bin)
    docker = FakeDocker(tmp_path / "docker" / "bin", image_bin)
    docker.set(gpus=True, runtimes='{"nvidia":{},"runc":{}}')
    docker.add_image(clair3.DEFAULT_GPU_IMAGE)
    gpus = tmp_path / "gpus.json"
    set_gpus(gpus, (24_576, 0))
    fake_nvidia_smi(docker.root.parent / "bin", gpus)
    monkeypatch.setenv(
        "PATH", f"{docker.root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )
    monkeypatch.delitem(clair3.settings, "clair3_model", raising=False)
    monkeypatch.delitem(clair3.settings, "clair3_gpu_image", raising=False)
    clear_tool_caches()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "clair3-samples")
    return SimpleNamespace(
        clair3=fake, docker=docker, gpus=gpus, image_bin=image_bin,
        reads=_cached_snp_sample(cache_dir, tmp_path / "reads", DORADO_RG),
        out=tmp_path / "out",
    )  # fmt: skip


def gpu_call(gpu, model: Path, *options: str, reads=None, cram: str = "") -> None:
    """--gpu on ``reads`` (a snp_sample; default the fixture's), or its ``cram``."""
    reads = reads or gpu.reads
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", cram or reads.bam, "--ref", reads.ref,
        "--gpu", "--outdir", str(gpu.out), "--model", str(model),
        "-r", "chr1:900-1100", *options,
    )  # fmt: skip


def clair3_containers(gpu) -> list[dict]:
    return [r for r in gpu.docker.runs() if r["command"][0] == clair3.GPU_CLAIR3]


@needs_tools("samtools", "bcftools", "tabix")
def test_gpu_calls_in_hkus_gpu_image_from_paths_with_spaces(
    tmp_path, clair3_gpu, _sample_cache_dir
):
    """#639: --gpu runs Clair3 on the GPU in HKU's image, which must still
    open the space-free links to the user's files (#623), within --threads."""
    home = tmp_path / "John Smith"
    home.mkdir()
    reads = _cached_snp_sample(_sample_cache_dir, home, DORADO_RG)
    model = make_model(home / "clair3 models", "my r1041 model")
    clair3_gpu.out = home / "wgse out"
    gpu_call(clair3_gpu, model, "--threads", "2", reads=reads)

    outdir = clair3_gpu.out
    assert _vcf_calls_fast(outdir / "s_snp.indel.clair3.vcf.gz") == reads.calls[:1]
    assert caller_output_names(outdir) == [
        "s_snp.indel.clair3.vcf.gz",
        "s_snp.indel.clair3.vcf.gz.tbi",
    ]
    assert f"##reference={reads.ref}" in header_lines(
        outdir / "s_snp.indel.clair3.vcf.gz"
    )
    (run,) = clair3_gpu.clair3.runs()
    # contract: Clair3's networks run on the GPU, with the chosen model.
    assert (run["opts"]["use_gpu"], run["model"]) == ("True", str(model.resolve()))
    (container,) = clair3_containers(clair3_gpu)
    assert (container["image"], container["gpus"]) == (clair3.DEFAULT_GPU_IMAGE, "all")
    # contract: Clair3 starts GPU workers by free GPU memory, not --threads,
    # so the container is held to the thread budget (Copilot on #725).
    assert container["cpus"] == "2"


@needs_tools("samtools", "bcftools", "tabix")
def test_gpu_mounts_model_weights_linked_from_elsewhere(tmp_path, clair3_gpu):
    """#639 (Copilot on #725): a model whose weights link to a separate store
    passes the checks on the host, so the container must see the store too."""
    store = tmp_path / "weights store"
    model = make_model(store, "r1041_e82_400bps_sup_v500")
    linked = tmp_path / "models" / "my_r1041_model"
    linked.mkdir(parents=True)
    for name in clair3.MODEL_FILES:
        (linked / name).symlink_to(model / name)
    gpu_call(clair3_gpu, linked)

    assert (
        _vcf_calls_fast(clair3_gpu.out / "s_snp.indel.clair3.vcf.gz")
        == clair3_gpu.reads.calls[:1]
    )


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("clair3_gpu", ["2.0.3"], indirect=True)
def test_custom_gpu_image_tag_doesnt_decide_its_clair3_version(
    tmp_path, clair3_gpu, monkeypatch
):
    """#639 (Copilot on #725): an image tagged 2.0.6 holding Clair3 2.0.3
    still gets CRAM 3.0 reads; its bundled htslib can't decode CRAM 3.1 (#604)."""
    image = "my/clair3:2.0.6"
    clair3_gpu.docker.add_image(image)
    monkeypatch.setitem(clair3.settings, "clair3_gpu_image", image)
    model = make_model(tmp_path, "my_r1041_model")
    cram = as_cram(clair3_gpu.reads, "3.1", tmp_path / "reads.cram")
    gpu_call(clair3_gpu, model, cram=cram)

    (run,) = clair3_gpu.clair3.runs()
    assert run["cram_version"] == [3, 0]
    assert (
        _vcf_calls_fast(clair3_gpu.out / "reads_snp.indel.clair3.vcf.gz")
        == clair3_gpu.reads.calls[:1]
    )
    assert {c["image"] for c in clair3_containers(clair3_gpu)} == {image}


@needs_tools("samtools", "bcftools", "tabix")
def test_gpu_skips_gpus_that_report_no_free_memory(tmp_path, clair3_gpu):
    """#639 (Copilot on #725): Clair3 fails on a GPU whose free memory
    nvidia-smi reports as N/A, so it is given only the GPUs with room."""
    set_gpus(clair3_gpu.gpus, None, (24_576, 0), (24_576, 20_000))
    gpu_call(clair3_gpu, make_model(tmp_path, "my_r1041_model"))

    (run,) = clair3_gpu.clair3.runs()
    # contract: Clair3's --device picks the GPUs its workers start on.
    assert run["opts"]["device"] == "cuda:1"
    assert (
        _vcf_calls_fast(clair3_gpu.out / "s_snp.indel.clair3.vcf.gz")
        == clair3_gpu.reads.calls[:1]
    )


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize(
    ("setup", "error", "message"),
    [
        pytest.param(lambda gpu: gpu.docker.set(images={}), MissingDependencyError,
                     r"docker pull hkubal/clair3:v2\.0\.6_gpu@sha256:", id="no-image"),
        pytest.param(lambda gpu: set_gpus(gpu.gpus, (24_576, 18_000)), WGSExtractError,
                     r"7\.8 GiB free on \(GPU 0: 6\.4 GiB free\)", id="gpu-busy"),
        pytest.param(lambda gpu: set_gpus(gpu.gpus, None), WGSExtractError,
                     r"GPU 0: free memory unknown \(N/A\)", id="gpu-memory-na"),
        pytest.param(lambda gpu: gpu.docker.set(runtimes='{"runc":{}}'),
                     MissingDependencyError, "no NVIDIA runtime", id="no-runtime"),
        pytest.param(lambda gpu: fake_image_torch(gpu.image_bin, cuda=False),
                     WGSExtractError, r"can't use the GPU.*would run on the CPU",
                     id="cpu-only-torch"),
    ],
)  # fmt: skip
def test_gpu_refuses_a_host_that_cant_run_it_before_any_work(
    tmp_path, clair3_gpu, setup, error, message
):
    """#639: a missing image, a busy GPU (Clair3 would stop only after
    pileup calling and phasing), no NVIDIA runtime or an image whose PyTorch
    can't use CUDA (Clair3 would quietly call on the CPU) is named up front."""
    setup(clair3_gpu)
    with pytest.raises(error, match=message):
        gpu_call(clair3_gpu, make_model(tmp_path, "my_r1041_model"))
    assert clair3_gpu.clair3.runs() == []
    assert not clair3_gpu.out.exists()


# Clair3's temporary space (#811) ---------------------------------------------


@needs_tools("samtools", "bcftools", "tabix")
def test_gpu_refuses_before_calling_when_its_tensors_wont_fit(
    tmp_path, clair3_gpu, monkeypatch, caplog
):
    """#811: Clair3's GPU mode writes every full-alignment tensor beside the
    output before predicting any (about 100 GiB for a whole genome), so a
    disk without room is refused up front, not hours in."""
    clair3_gpu.out.mkdir()
    volumes = Volumes(monkeypatch)
    volumes.free[clair3_gpu.out] = 0
    model = make_model(tmp_path, "my_r1041_model")
    with pytest.raises(
        WGSExtractError,
        match=r"Clair3 run's requirement: .*GiB disk on .*--no-preflight",
    ):
        gpu_call(clair3_gpu, model)
    assert clair3_gpu.clair3.runs() == []
    assert not (clair3_gpu.out / "s_snp.indel.clair3.vcf.gz").exists()

    gpu_call(clair3_gpu, model, "--no-preflight")
    assert (
        _vcf_calls_fast(clair3_gpu.out / "s_snp.indel.clair3.vcf.gz")
        == clair3_gpu.reads.calls[:1]
    )
    assert "Preflight disk   LOW" in caplog.text


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("reference_id", [-2, -3, 99])
def test_ambiguous_cram_index_cannot_excuse_missing_clair3_evidence(
    tmp_path, _sample_cache_dir, reference_id
):
    reads = _cached_snp_sample(_sample_cache_dir, tmp_path)
    cram = reads.cram
    Path(f"{cram}.crai").write_text(
        f"{reference_id}\t1\t3000\t500\t20\t600\n", encoding="ascii"
    )
    assert clair3._calls_contigs_with_reads(cram, reads.ref, {"chr1": [(0, 3000)]})


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("index", ["bai", "plain crai"])
def test_temp_space_is_sized_for_the_contigs_the_reads_are_on(
    tmp_path, clair3_gpu, monkeypatch, index
):
    """#811: without --region Clair3 calls chr1-22, X and Y where the index
    places reads, so reads on one 3 kb contig of a 103 kb reference are sized
    for that contig, not the whole reference; also from an uncompressed CRAI
    (Copilot on #819)."""
    reads = clair3_gpu.reads
    path = reads.bam
    if index == "plain crai":
        path = reads.cram
        crai = Path(f"{path}.crai")
        crai.write_bytes(gzip.decompress(crai.read_bytes()))
    ref = tmp_path / "genome.fa"
    ref.write_text(Path(reads.ref).read_text(encoding="utf-8") + ">chr2\n" + "ACGT" * 25000 + "\n", encoding="utf-8")  # fmt: skip
    run_command(["samtools", "faidx", str(ref)])
    clair3_gpu.out.mkdir()
    volumes = Volumes(monkeypatch)
    room = estimate_clair3(str(clair3_gpu.out), 10 * 3000, gpu=True).resources[0]
    assert room.estimated_bytes
    volumes.free[clair3_gpu.out] = room.estimated_bytes / GIB
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", path, "--ref", str(ref), "--gpu",
        "--outdir", str(clair3_gpu.out),
        "--model", str(make_model(tmp_path, "my_r1041_model")),
    )  # fmt: skip
    assert clair3_gpu.clair3.runs()


@needs_tools("samtools", "bcftools", "tabix")
def test_region_is_sized_at_its_own_depth(tmp_path, clair3_gpu, caplog):
    """#811 (Copilot on #819): a region shallower than the rest of the reads
    (a man's chrX, or here chr1:1-3000 with reads over 500-2500) is sized at
    its own depth, which needs more tensors."""
    caplog.set_level(logging.INFO)
    reads = clair3_gpu.reads
    bed = tmp_path / "region.bed"
    bed.write_text("chr1\t0\t3000\n", encoding="utf-8")
    bedcov = run_command(
        ["samtools", "bedcov", "-j", str(bed), reads.bam], capture_output=True
    ).stdout
    depth = int(bedcov.split()[3]) / 3000
    run_wgsextract(
        "call", "small", "--caller", "clair3", "--input", reads.bam, "--ref", reads.ref, "--gpu",
        "--outdir", str(clair3_gpu.out), "-r", "chr1:1-3000",
        "--model", str(make_model(tmp_path, "my_r1041_model")),
    )  # fmt: skip
    assert f" at {depth:.0f}x." in caplog.text


def test_gpu_estimate_covers_the_measured_whole_genome_and_shallow_reads(tmp_path):
    """#811: the 43x HG002 whole genome peaked at 99.7 GiB of tensors; the
    estimate covers it, and shallower reads (more low-quality candidates)
    need more."""

    def gib(depth: float) -> float:
        estimate = estimate_clair3(str(tmp_path), 3_088_269_832, gpu=True, depth=depth)
        return (estimate.resources[0].estimated_bytes or 0) / GIB

    assert 99.7 < gib(43) < 1.5 * 99.7
    assert gib(10) > 3 * gib(43)


@needs_tools("samtools", "bcftools", "tabix")
def test_clair3_states_its_host_requirement_and_only_warns_short_of_ram(
    tmp_path, clair3_gpu, ram, caplog
):
    """#690: Clair3 states its disk, RAM and time before it starts. Its RAM
    is one measured --gpu run's (#431), so a computer with less is warned,
    not refused."""
    caplog.set_level(logging.INFO)
    ram(4 * GIB)
    gpu_call(clair3_gpu, make_model(tmp_path, "my_r1041_model"))
    assert re.search(
        r"this Clair3 run needs \S+ GiB disk on .*, ~\d+ GiB RAM, "
        r"~[\d.]+ (h|min) on \d+ threads?",
        caplog.text,
    )
    assert clair3_gpu.clair3.runs()
    assert (clair3_gpu.out / "s_snp.indel.clair3.vcf.gz").is_file()


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("clair3_gpu", ["2.0.3"], indirect=True)
def test_staged_reads_state_the_host_requirement_once(
    tmp_path, clair3_gpu, ram, monkeypatch, caplog
):
    """#690 review: the disk recheck after a CRAM 3.0 copy is written printed
    Clair3's requirement and recorded its RAM warning a second time."""
    from wgsextract_cli.core.results import CommandResult, collecting

    caplog.set_level(logging.INFO)
    ram(4 * GIB)
    # Clair3 2.0.3 in an image whose tag doesn't say so: its reads are staged.
    clair3_gpu.docker.add_image("my/clair3:latest")
    monkeypatch.setitem(clair3.settings, "clair3_gpu_image", "my/clair3:latest")
    cram = as_cram(clair3_gpu.reads, "3.1", tmp_path / "reads.cram")
    result = CommandResult(command="call small")
    with collecting(result):
        gpu_call(clair3_gpu, make_model(tmp_path, "my_r1041_model"), cram=cram)

    assert clair3_gpu.clair3.runs()[0]["cram_version"] == [3, 0]
    assert caplog.text.count("Host requirement:") == 1
    codes = [warning.code for warning in result.warnings]
    assert codes.count("host_requirement_memory") == 1


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("clair3_gpu", ["2.0.3"], indirect=True)
def test_staged_copy_counts_in_the_host_requirement_before_transcoding(
    tmp_path, clair3_gpu, monkeypatch, caplog
):
    """#690 review: a disk with room for the CRAM 3.0 copy or the tensors,
    not both, passed both checks and wrote the whole copy before the recheck
    refused. The first requirement now counts both."""
    caplog.set_level(logging.INFO)
    clair3_gpu.docker.add_image("my/clair3:latest")
    monkeypatch.setitem(clair3.settings, "clair3_gpu_image", "my/clair3:latest")
    cram = as_cram(clair3_gpu.reads, "3.1", tmp_path / "reads.cram")
    clair3_gpu.out.mkdir()
    # Exactly the copy's 64 MiB minimum.
    Volumes(monkeypatch).free[clair3_gpu.out] = 64 / 1024
    with pytest.raises(WGSExtractError, match=r"Clair3 run's requirement: .*GiB disk"):
        gpu_call(clair3_gpu, make_model(tmp_path, "my_r1041_model"), cram=cram)
    assert "Transcoding CRAM" not in caplog.text
    assert clair3_gpu.clair3.runs() == []
