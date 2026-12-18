"""`health pgs` runs bcftools as its dependency check found it (#1233)."""

import json
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from wgsextract_cli import api
from wgsextract_cli.core import process_registry

FIXTURES = Path(__file__).parent / "fixtures" / "pgs"
_REAL_BCFTOOLS = shutil.which("bcftools")
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not _REAL_BCFTOOLS,
    reason="Pixi executable script fixture; needs real bcftools",
)


def _params(vcf: Path, outdir: Path, sample: str | None = None) -> api.HealthPgsParams:
    return api.HealthPgsParams(
        input=vcf,
        build="GRCh38",
        scoring_file=FIXTURES / "additive.txt",
        outdir=outdir,
        sample=sample,
    )


def _resolve_fake_pixi_run(
    state_file: Path,
    argv: Sequence[str],
    cwd: Path,
    base_env: dict[str, str],
) -> tuple[list[str], dict[str, str]] | None:
    """Resolve a valid ``pixi run`` invocation against FakePixi state in-process
    so managed tool launches execute the real target binary directly without
    spawning FakePixi's Python wrapper on every bcftools call."""
    if len(argv) < 2 or argv[0] != "run":
        return None
    manifest: str | Path | None = None
    env = "default"
    flags: set[str] = set()
    command: list[str] = []
    rest = list(argv[1:])
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--manifest-path":
            if i + 1 >= len(rest):
                return None
            manifest, i = rest[i + 1], i + 2
        elif arg.startswith("--manifest-path="):
            manifest, i = arg.split("=", 1)[1], i + 1
        elif arg in ("-e", "--environment"):
            if i + 1 >= len(rest):
                return None
            env, i = rest[i + 1], i + 2
        elif arg.startswith("--"):
            flags.add(arg)
            i += 1
        else:
            command = rest[i:]
            break
    if not command:
        return None
    state = json.loads(state_file.read_text(encoding="utf-8"))
    if state.get("run_stdout") is not None:
        return None
    manifest = manifest or next(
        (p / "pixi.toml" for p in (cwd, *cwd.parents) if (p / "pixi.toml").is_file()),
        None,
    )
    if manifest is None or (
        state["manifest"] is not None
        and os.path.normcase(os.path.abspath(cwd / manifest))
        != os.path.normcase(os.path.abspath(cwd / state["manifest"]))
    ):
        return None
    if env not in state["envs"]:
        return None
    prefix = state["envs"][env]["prefix"]
    marker = Path(prefix, "conda-meta", "pixi")
    if not marker.is_file():
        return None
    bins = ["Library/bin", "Scripts", "bin", "."] if os.name == "nt" else ["bin"]
    path = os.pathsep.join(
        [os.path.join(prefix, b) for b in bins] + [base_env.get("PATH", "")]
    )
    exe = shutil.which(command[0], path=path)
    if exe is None:
        return None
    run_env = dict(base_env, PATH=path, CONDA_PREFIX=prefix, PIXI_ENVIRONMENT_NAME=env)
    return [exe, *command[1:]], run_env


@pytest.fixture
def managed_bcftools(fake_pixi: FakePixi, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Issue #1233: bcftools only in the CLI's Pixi environment, not on PATH.
    Dependency checks found it there, but the sample and header probes ran a
    bare `bcftools` and failed with "No such file or directory"."""
    assert _REAL_BCFTOOLS
    prefix = fake_pixi.env("default", locked=("bcftools",))
    (prefix / "bin" / "bcftools").symlink_to(_REAL_BCFTOOLS)

    pixi_exe = os.path.normcase(os.path.abspath(fake_pixi.exe))
    state_file = fake_pixi.root / "pixi-state.json"
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _fast_pixi_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            isinstance(cmd, (list, tuple))
            and len(cmd) >= 3
            and not kwargs.get("shell")
            and os.path.normcase(os.path.abspath(str(cmd[0]))) == pixi_exe
            and str(cmd[1]) == "run"
        ):
            cwd = Path(kwargs["cwd"]) if kwargs.get("cwd") else Path.cwd()
            base_env = (
                dict(kwargs["env"])
                if kwargs.get("env") is not None
                else dict(os.environ)
            )
            resolved = _resolve_fake_pixi_run(
                state_file, [str(part) for part in cmd[1:]], cwd, base_env
            )
            if resolved is not None:
                target_cmd, target_env = resolved
                return prev_spawn(
                    self,
                    name,
                    target_cmd,
                    factory=factory,
                    **{**kwargs, "env": target_env},
                )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _fast_pixi_spawn)
    return prefix / "bin"


def _two_samples(path: Path, chr1_length: int = 100) -> Path:
    """sample.vcf with a second sample, OTHER, homozygous for the effect
    allele at chr1:10 (a score of 1.5 rather than SAMPLE's 1.0)."""
    lines = []
    for line in (FIXTURES / "sample.vcf").read_text(encoding="utf-8").splitlines():
        if line.startswith("##contig"):
            line = f"##contig=<ID=chr1,length={chr1_length}>"
        elif line.startswith("#CHROM"):
            line += "\tOTHER"
        elif not line.startswith("#"):
            fields = line.split("\t")
            line += "\t" + ("1/1:50:30" if fields[1] == "10" else fields[-1])
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.mark.usefixtures("managed_bcftools")
def test_1233_managed_bcftools_selects_the_sample_and_scores(tmp_path: Path) -> None:
    vcf = _two_samples(tmp_path / "two.vcf")
    unselected = api.health.pgs(_params(vcf, tmp_path / "a"), check=False)
    assert unselected.exit_code == 2
    assert unselected.error is not None and "--sample" in unselected.error.message

    result = api.health.pgs(_params(vcf, tmp_path / "b", sample="OTHER"))
    assert result.metrics["score_sum"] == pytest.approx(1.5)


@pytest.mark.usefixtures("managed_bcftools")
def test_1233_managed_bcftools_header_still_checks_the_build(tmp_path: Path) -> None:
    vcf = _two_samples(tmp_path / "grch37.vcf", chr1_length=249250621)
    result = api.health.pgs(_params(vcf, tmp_path, sample="SAMPLE"), check=False)
    assert result.exit_code == 2
    assert result.error is not None and "--build" in result.error.message


@pytest.mark.usefixtures("managed_bcftools")
def test_1233_unreadable_vcf_reports_what_bcftools_said(tmp_path: Path) -> None:
    vcf = tmp_path / "broken.vcf"
    vcf.write_text("not a VCF\n", encoding="utf-8")
    result = api.health.pgs(_params(vcf, tmp_path), check=False)
    assert result.error is not None
    assert "bcftools" in result.error.message
    assert "broken.vcf" in result.error.message


@pytest.fixture
def raw_managed_bcftools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Ordinary FakePixi with no spawn rewrite so discovery and error
    propagation through the real Pixi wrapper stay exercised end-to-end."""
    assert _REAL_BCFTOOLS
    pixi = FakePixi(
        tmp_path / "pixi", Path(__file__).resolve().parents[1] / "pixi.toml"
    )
    prefix = pixi.env("default", locked=("bcftools",))
    (prefix / "bin" / "bcftools").symlink_to(_REAL_BCFTOOLS)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setenv("PATH", str(pixi.host_bin))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "host-python"))
    return prefix / "bin"


def test_1233_failed_header_read_names_bcftools_not_pixi(
    raw_managed_bcftools: Path, tmp_path: Path
) -> None:
    """PR #1312 review: a header read failing through the Pixi wrapper was
    reported as "pixi failed"."""
    real = (raw_managed_bcftools / "bcftools").resolve()
    (raw_managed_bcftools / "bcftools").unlink()
    python_tool(
        raw_managed_bcftools,
        "bcftools",
        "import os, sys\n"
        "if sys.argv[1:3] == ['view', '-h']:\n"
        "    print('header is truncated', file=sys.stderr)\n"
        "    sys.exit(7)\n"
        f"os.execv({str(real)!r}, [{str(real)!r}, *sys.argv[1:]])\n",
    )
    result = api.health.pgs(_params(FIXTURES / "sample.vcf", tmp_path), check=False)
    assert result.error is not None
    message = result.error.message
    assert "VCF header" in message and "bcftools" in message
    assert "exit 7" in message and "header is truncated" in message
    assert "pixi" not in message
