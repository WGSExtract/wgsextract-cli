import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import e2e_base, smoke_utils
from tests.fake_tool_launchers import python_tool
from tests.fakes.in_process_cli import run_cli_in_process
from tests.fakes.pixi import fake_pixi as fake_pixi
from tests.home_isolation import isolate_home
from tests.htslib_helpers import needs_htslib
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.pixi_tools import PIXI_TOOL_ENVS
from wgsextract_cli.core.runtime import repo_root
from wgsextract_cli.core.utils import run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
_THIS_FILE = Path(__file__).resolve()


# Finding a tool in another environment sends pixi a multi-line `python -c`,
# which the Windows batch-file stand-in can't pass on.
@pytest.mark.skipif(sys.platform == "win32", reason="batch-file pixi stand-in")
def test_optional_tool_needs_its_pixi_environment_installed(fake_pixi, monkeypatch):
    env = PIXI_TOOL_ENVS["freebayes"]
    monkeypatch.setattr(sys, "prefix", str(fake_pixi.env("default")))
    monkeypatch.setenv("PIXI_ENVIRONMENT_NAME", "default")
    assert not e2e_base.optional_tool_installed("freebayes")  # nowhere

    # Pixi would install the environment on first use: not installed yet.
    prefix = fake_pixi.env(env, locked=("freebayes",), installed=False)
    python_tool(prefix / "bin", "freebayes", "")
    clear_tool_caches()
    assert not e2e_base.optional_tool_installed("freebayes")

    fake_pixi.install(env)
    clear_tool_caches()
    assert e2e_base.optional_tool_installed("freebayes")


def test_optional_tool_on_the_host_is_installed(fake_pixi):
    python_tool(fake_pixi.host_bin, "freebayes", "")
    assert e2e_base.optional_tool_installed("freebayes")


@pytest.mark.parametrize(
    ("returncode", "stdout"),
    [(1, ""), (0, ""), (0, "not json"), (0, "[false]"), (0, json.dumps([0] * 11))],
)
def test_check_tool_unusable_shared_probe_hides_no_sibling_tool(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str
) -> None:
    monkeypatch.setattr(smoke_utils, "_TOOL_CACHE", {})
    monkeypatch.setattr(smoke_utils, "_BATCH_UNUSABLE", False)
    monkeypatch.setenv("PIXI_EXE", "/hidden/pixi")
    probes: list[tuple[list[str], bool]] = []

    def run(
        argv: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        tools = argv[3:]
        probes.append((tools, "PIXI_EXE" in env))
        if len(tools) > 1:  # the shared probe fails or gives no usable answer
            return subprocess.CompletedProcess(argv, returncode, stdout, "")
        found = json.dumps([tools == ["samtools"]])
        return subprocess.CompletedProcess(argv, 0, found, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert not smoke_utils.check_tool("bcftools")
    assert smoke_utils._TOOL_CACHE == {"bcftools": False}
    assert smoke_utils.check_tool("samtools")
    assert len(probes[0][0]) == 11
    assert probes[1:] == [(["bcftools"], False), (["samtools"], False)]
    assert not probes[0][1]


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("shared", 300), OSError("spawn failed")]
)
def test_check_tool_shared_probe_exception_falls_back(monkeypatch, error):
    monkeypatch.setattr(smoke_utils, "_TOOL_CACHE", {})
    monkeypatch.setattr(smoke_utils, "_BATCH_UNUSABLE", False)
    probes = []

    def run(argv, **kwargs):
        tools = argv[3:]
        probes.append(tools)
        if len(tools) > 1:
            raise error
        return subprocess.CompletedProcess(argv, 0, "[true]", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert smoke_utils.check_tool("bcftools")
    assert smoke_utils.check_tool("samtools")
    assert len(probes[0]) == 11
    assert probes[1:] == [["bcftools"], ["samtools"]]
    assert smoke_utils._TOOL_CACHE == {"bcftools": True, "samtools": True}


@needs_htslib
def test_fake_data_generation_keeps_its_run_record_out_of_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#979 (fake-data generation wrote state/ into the checkout): the e2e
    suites isolate the home without a config, so the generating run fell back
    to the checkout's state/."""
    # Imported here: a top-level import puts this file in the serialized
    # shared-smoke group (tests/conftest.py), though it uses its own folder.
    from tests.smoke_utils import ensure_fake_data

    isolate_home(monkeypatch, tmp_path / "home")
    fake = tmp_path / "fake"
    ensure_fake_data(str(fake), coverage=0.02)

    assert (fake / "fake.bam.bai").is_file()
    record = repo_root() / "state" / "last-run.json"
    if record.is_file():
        outputs = json.loads(record.read_text(encoding="utf-8"))["result"]["outputs"]
        assert not any(
            Path(o["path"]).resolve().is_relative_to(fake.resolve()) for o in outputs
        )


def _seeded_fake_data(tmp_path_factory: pytest.TempPathFactory) -> Path:
    names = (
        "fake.bam",
        "fake.bam.bai",
        "fake.cram",
        "fake.cram.crai",
        "fake.vcf.gz",
        "fake.vcf.gz.tbi",
        "fake_ref_hg38_scaled.fa",
        "fake_ref_hg38_scaled.fa.fai",
    )

    def build(root: Path) -> None:
        rc, _, stderr = run_cli_in_process(
            [
                "dev",
                "fake-data",
                "--outdir",
                str(root),
                "--coverage",
                "0.02",
                "--type",
                "bam,cram,vcf",
            ]
        )
        assert rc == 0, stderr

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "e2e-helpers"),
        b"seeded-fake-data-0.02-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools", "bcftools", "bgzip", "tabix"),
        names=names,
        build=build,
    )


def _chr1_read_count(path: Path, ref: Path | None = None) -> int:
    if _pysam is not None:
        mode = "rc" if ref is not None else "rb"
        kwargs = {"reference_filename": str(ref)} if ref is not None else {}
        with _pysam.AlignmentFile(str(path), mode, **kwargs) as af:
            return af.count("chr1")
    cmd = ["samtools", "view", "-c"]
    if ref is not None:
        cmd.extend(["-T", str(ref)])
    cmd.extend([str(path), "chr1"])
    return int(run_command(cmd, capture_output=True).stdout)


def _has_chr1_variants(vcf: Path) -> bool:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf)) as vf:
            return sum(1 for _ in vf.fetch("chr1")) > 0
    return bool(
        run_command(
            ["bcftools", "view", "-H", "-r", "chr1", vcf],
            capture_output=True,
        ).stdout
    )


@needs_htslib
@pytest.mark.parametrize("missing", ["cram", "crai", "indexes"])
def test_1512_completes_seeded_fake_data_without_rewriting_inputs(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, missing: str
) -> None:
    # This fixture is private to the test, not in the shared-smoke group.
    from tests.smoke_utils import ensure_fake_data

    seeded = _seeded_fake_data(tmp_path_factory)
    fake = tmp_path / "fake"
    fake.mkdir()
    skip = {"fake.cram", "fake.cram.crai"} if missing == "cram" else set()
    for item in seeded.iterdir():
        if item.is_file() and item.name != "complete" and item.name not in skip:
            shutil.copyfile(item, fake / item.name)
    cram = fake / "fake.cram"
    crai = fake / "fake.cram.crai"
    if missing == "cram":
        assert not cram.exists()
    else:
        crai.unlink()
    if missing == "indexes":
        (fake / "fake.bam.bai").unlink()
        (fake / "fake.vcf.gz.tbi").unlink()
    original = {
        path: path.stat().st_mtime_ns for path in fake.iterdir() if path.is_file()
    }

    ensure_fake_data(str(fake))

    assert all(path.stat().st_mtime_ns == mtime for path, mtime in original.items())
    assert crai.is_file()
    cram_reads = _chr1_read_count(cram, ref=fake / "fake_ref.fa")
    bam_reads = _chr1_read_count(fake / "fake.bam")
    assert cram_reads == bam_reads > 0
    assert _has_chr1_variants(fake / "fake.vcf.gz")


@pytest.mark.parametrize("machine", ["aarch64", "arm64"])
def test_2963_gatk_e2e_skips_unsupported_native_host_even_when_installed(
    monkeypatch: pytest.MonkeyPatch, machine: str
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(e2e_base, "optional_tool_installed", lambda _tool: True)
    case = e2e_base.E2EBase()
    case.fake = True

    def unexpected_run(*args: object, **kwargs: object) -> None:
        pytest.fail("Unsupported GATK must not run")

    monkeypatch.setattr(case, "run_real", unexpected_run)
    with pytest.raises(
        pytest.skip.Exception, match="GATK is not supported on Linux ARM64"
    ):
        case.test_37_vcf_gatk_chrm()
