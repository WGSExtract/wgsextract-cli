"""Install Lab's guest workloads must reach the intended offline CLI paths."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.installlab.oracle import EXPECTED_FAILURES, WORKLOAD_STEPS
from tests.bootstrap_fixtures import (
    fake_bootstrap_downloads as fake_bootstrap_downloads,
)
from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.commands.microarray.outputs import template_search_roots
from wgsextract_cli.core import config
from wgsextract_cli.core.builds import resolve_build
from wgsextract_cli.core.microarray.templates import template_resource_paths
from wgsextract_cli.core.runtime_discovery import runtime_on_path

GUEST = Path(__file__).resolve().parents[1] / "scripts/installlab/guest"


@dataclass(frozen=True)
class CapturedWorkload:
    root: Path
    commands: dict[str, list[str]]
    invocations: list[str]


@pytest.fixture(scope="module", params=["posix", "powershell"])
def workload(request, tmp_path_factory) -> CapturedWorkload:
    """Run each real workload with only its process-launch boundary replaced."""
    tmp_path = tmp_path_factory.mktemp(f"lab-cli-{request.param}")
    data = tmp_path / "mini genome"
    out = tmp_path / "lab results"
    if request.param == "posix":
        if sys.platform == "win32":
            pytest.skip("POSIX guest workload; Windows uses PowerShell")
        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX shell is not available")
        launcher = tmp_path / "capture-cli"
        launcher.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$@\"\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        command = [
            shell,
            str(GUEST / "workload.sh"),
            str(launcher),
            str(data),
            str(out),
        ]
    else:
        powershell = runtime_on_path("pwsh", "powershell")
        if powershell is None:
            pytest.skip("PowerShell is not available")
        # Invoke-Step is the Windows process-launch boundary; the guest workload
        # itself runs unchanged, including Join-Path and its CLI argument arrays.
        guest = tmp_path / "guest/windows"
        guest.mkdir(parents=True)
        shutil.copyfile(GUEST / "windows/workload.ps1", guest / "workload.ps1")
        (guest / "lab-common.ps1").write_text(
            "function Invoke-Step {\n"
            "    param($Evidence, $Name, $WorkingDirectory, [string[]]$Command)\n"
            '    Write-Host "step $Name rc=0"\n'
            "    ConvertTo-Json -Compress -InputObject $Command | "
            "Set-Content -Encoding utf8 (Join-Path $Evidence ($Name + '.log'))\n"
            "}\n",
            encoding="utf-8",
        )
        command = [
            powershell, "-NoProfile", "-NonInteractive", "-File",
            str(guest / "workload.ps1"), str(tmp_path / "install dir"),
            str(data), str(out),
        ]  # fmt: skip
    result = subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=30
    )
    commands = {}
    for name in set(WORKLOAD_STEPS):
        text = (out / "evidence" / f"{name}.log").read_text("utf-8-sig")
        commands[name] = (
            json.loads(text)[3:] if request.param == "powershell" else text.splitlines()
        )
    invocations = [
        line.split()[1]
        for line in result.stdout.splitlines()
        if line.startswith("step ")
    ]
    return CapturedWorkload(tmp_path, commands, invocations)


def test_workload_cli_arguments_and_destinations(workload):
    tmp_path = workload.root
    parser, base = build_parser(lazy=True)
    for step, words in workload.commands.items():
        if step == "help":
            with pytest.raises(SystemExit) as exc:
                parse_args(parser, base, words)
            assert exc.value.code == 0
            continue
        args, _ = parse_args(parser, base, words)
        if "--outdir" in words:
            assert Path(args.outdir) == tmp_path / "lab results" / step
        if "--input" in words:
            folder = tmp_path / ("lab results" if step == "basecall" else "mini genome")
            filename = {
                "annotate": "HG00096.hg19-mini.vcf.gz",
                "basecall": "reads.pod5",
                "info_cram": "HG00096.hg19-mini.cram",
                "must_fail": "does-not-exist.bam",
            }.get(step, "HG00096.hg19-mini.bam")
            assert Path(args.input) == folder / filename


def test_workload_y_declares_the_rebased_fixture_build(workload):
    args, _ = parse_args(*build_parser(lazy=True), workload.commands["y_haplo"])
    # Tiny/rebased contig lengths cannot identify a build. The explicit fixture
    # declaration must get past that check, without changing the oracle's reason.
    assert resolve_build(args.build, {"chrY": 1000}, require=True) == "hg19"
    assert EXPECTED_FAILURES["y_haplo"] == "could not predict a Y haplogroup"


def test_workload_bootstrap_makes_vendor_templates_discoverable(
    workload, monkeypatch, fake_bootstrap_downloads
):
    tmp_path = workload.root
    parser, base = build_parser(lazy=True)
    bootstrap, _ = parse_args(parser, base, workload.commands["bootstrap"])
    microarray, _ = parse_args(parser, base, workload.commands["microarray"])
    library = tmp_path / "lab results/reference"
    assert Path(bootstrap.ref) == library
    assert Path(microarray.ref) == tmp_path / "mini genome/hg19-mini.fa.gz"
    assert microarray.formats == "23andme_v5"
    assert Path(microarray.ref_vcf_tab).name == "HG00096.hg19-mini.targets.tab.gz"
    assert Path(microarray.ploidy_file).name == "hg19-mini.ploidy.txt"

    def download_bootstrap(folder, *, cancel_event=None):
        templates = Path(folder) / "microarray/raw_file_templates"
        for part in ("head", "body"):
            (templates / part).mkdir(parents=True, exist_ok=True)
        (templates / "head/23andMe_V5.txt").write_text("# vendor header\n")
        for part in (1, 2):
            (templates / f"body/23andMe_V5_{part}.txt").write_text("rs1\t20\t1\n")
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap",
        download_bootstrap,
    )
    api.data.get(
        api.DataGetParams(
            dataset="bootstrap", ref=library, save_config=bootstrap.save_config
        )
    )
    config.reload_settings()
    roots = template_search_roots(str(microarray.ref), None)
    assert str(library) in roots
    resources = template_resource_paths(roots, "23andMe_V5")
    for part in (1, 2):
        assert (
            library / f"microarray/raw_file_templates/body/23andMe_V5_{part}.txt"
            in resources
        )


def test_3155_workload_step_names_are_unique(workload):
    assert len(WORKLOAD_STEPS) == len(set(WORKLOAD_STEPS))
    assert workload.invocations == WORKLOAD_STEPS
