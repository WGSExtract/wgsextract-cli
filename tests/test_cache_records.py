"""#3105: uninstalling removes the shared cache entries only that install uses.

The CLI's own commands write the caches here, and the real uninstallers read
the records, so the two sides of the format can't drift apart.
"""

import os
import random
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.fake_tool_launchers import python_tool
from tests.htslib_helpers import bgzip_index, needs_tools, write_fasta
from wgsextract_cli import api
from wgsextract_cli.core import install_record
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.runtime_discovery import runtime_on_path

ROOT = Path(__file__).resolve().parents[1]
MODEL = "dna_r10.4.1_e8.2_400bps_fast@v5.0.0"
_DORADO = f"""
import os, sys
if sys.argv[1:] == ["--version"]:
    sys.exit(print("1.0.0"))
models = sys.argv[sys.argv.index("--models-directory") + 1]
os.makedirs(os.path.join(models, {MODEL!r}), exist_ok=True)
if "fail.pod5" in " ".join(sys.argv):
    sys.exit("dorado: out of memory")
print("@RG\\tID:r\\tDS:basecall_model={MODEL}")
print("read1\\t4\\t*\\t0\\t0\\t*\\t*\\t0\\t0\\tACGT\\t5555\\tRG:Z:r")
"""

Uninstall = Callable[[Path], str]


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The cache folder of a user whose ~/.cache doesn't exist yet."""
    home = tmp_path / "h"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("XDG_CACHE_HOME")
    return home / ".cache" / "wgsextract"


@pytest.fixture(params=["posix", "powershell"])
def uninstall(request: pytest.FixtureRequest, cache: Path) -> Uninstall:
    """Run an uninstaller on an install, keeping nothing of its caches."""
    if request.param == "posix":
        if sys.platform == "win32":
            pytest.skip("uninstall.sh is the macOS and Linux uninstaller")

        def command(install: Path) -> list[str]:
            return ["sh", str(install / "uninstall.sh"), "--yes", "--keep-pixi"]
    else:
        shell = runtime_on_path("pwsh", "powershell.exe")
        if not shell:
            pytest.skip("PowerShell is unavailable")

        def command(install: Path) -> list[str]:
            return [
                shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(ROOT / "scripts/windows_install_layout.ps1"),
                "-Action", "RemoveCaches", "-Root", str(install / "app"),
            ]  # fmt: skip

    def run(install: Path) -> str:
        env = {**os.environ, "POWERSHELL_TELEMETRY_OPTOUT": "1"}
        # PowerShell on macOS and Linux keeps its own cache in ~/.cache.
        env["HOME"] = str(cache.parents[1])
        if request.param == "powershell" and sys.platform != "win32":
            env["HOME"] = str(install.parent)
        result = subprocess.run(
            command(install), env=env, capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    return run


@pytest.fixture
def use_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Path]:
    """Make the CLI run as the named install, created if missing."""

    def use(name: str) -> Path:
        install = tmp_path / name
        app = install / "app"
        app.mkdir(parents=True, exist_ok=True)
        (app / "pixi.toml").touch()
        shutil.copyfile(ROOT / "uninstall.sh", install / "uninstall.sh")
        monkeypatch.setattr(install_record, "source_checkout_root", lambda: app)
        monkeypatch.setitem(settings, "state_directory", str(app / "state"))
        return install

    return use


@pytest.fixture
def basecall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    monkeypatch.setitem(settings, "allow_reference_downloads", True)
    tools = tmp_path / "tools"
    tools.mkdir()
    dorado = python_tool(tools, "dorado", _DORADO)

    def run(pod5: str = "reads.pod5") -> None:
        source = tmp_path / pod5
        source.touch()
        api.reads.basecall(
            api.ReadsBasecallParams(
                input=source,
                model="fast",
                device="cpu",
                dorado_path=str(dorado),
                outdir=tmp_path / "basecalled",
            )
        )

    return run


@needs_tools("bcftools", "bgzip", "tabix", "samtools", "minimap2")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_3105_uninstall_removes_the_caches_its_commands_created(
    tmp_path: Path,
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    install = use_install("one")
    bases = "".join(random.Random(3105).choices("ACGT", k=4000))
    fasta = write_fasta(tmp_path / "genome.fa", {"chr1": bases})
    alt = "A" if bases[99] != "A" else "C"
    plain = tmp_path / "sites.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=4000>\n"
        '##INFO=<ID=AF,Number=A,Type=Float,Description="Frequency">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"chr1\t100\t.\t{bases[99]}\t{alt}\t.\tPASS\tAF=0.5\n",
        encoding="utf-8",
    )
    sites = Path(bgzip_index(plain))
    api.annotate.gnomad(
        api.AnnotateGnomadParams(
            input=sites, ref=fasta, gnomad_file=sites, outdir=tmp_path / "annotated"
        )
    )
    api.ref.index(
        api.RefIndexParams(ref=fasta, aligner="minimap2", preset="map-ont", threads=1)
    )
    basecall()
    assert (cache / "dorado-models" / MODEL).is_dir()
    assert list((cache / "normalized-resources").glob("*/resource.vcf.gz"))

    uninstall(install)

    assert not cache.parent.exists()


def test_3105_uninstall_keeps_what_other_installs_use_or_nobody_recorded(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    """The last install to use a model removes it, whichever downloaded it."""
    models = cache / "dorado-models"
    (models / "downloaded by hand").mkdir(parents=True)
    first = use_install("one")
    basecall()
    second = use_install("two")
    basecall()

    assert "another install uses" in uninstall(first)
    assert (models / MODEL).is_dir()

    uninstall(second)
    assert [path.name for path in models.iterdir()] == ["downloaded by hand"]
    assert [path.name for path in cache.iterdir()] == ["dorado-models"]


def test_3105_reusing_an_unrecorded_model_does_not_claim_it(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    (cache / "dorado-models" / MODEL).mkdir(parents=True)
    install = use_install("one")
    basecall()
    uninstall(install)
    assert (cache / "dorado-models" / MODEL).is_dir()


def test_3105_a_failed_basecall_still_records_the_downloaded_model(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    install = use_install("one")
    with pytest.raises(api.CommandFailed, match="Dorado failed"):
        basecall("fail.pod5")
    assert (cache / "dorado-models" / MODEL).is_dir()
    uninstall(install)
    assert not cache.parent.exists()


@pytest.mark.parametrize("linked", ["entry", "area", "cache"])
def test_3105_uninstall_never_follows_a_link_out_of_the_cache(
    tmp_path: Path,
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
    linked: str,
) -> None:
    install = use_install("one")
    basecall()
    link = {
        "entry": cache / "dorado-models" / MODEL,
        "area": cache / "dorado-models",
        "cache": cache,
    }[linked]
    elsewhere = tmp_path / "elsewhere"
    link.rename(elsewhere)
    try:
        link.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")
    kept = sorted(path.relative_to(elsewhere) for path in elsewhere.rglob("*"))

    assert "eeping cached data" in uninstall(install)

    assert link.is_symlink()
    assert sorted(path.relative_to(elsewhere) for path in elsewhere.rglob("*")) == kept
