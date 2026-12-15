"""Chain annotation forwards CADD's published resource options to its child."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.cli_helpers import run_wgsextract
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_tools, reference_for_vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_annotation_helpers import SAMPLE_ROWS, _query, _sample, _tsv
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.commands.annotate import chain as chain_mod
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

pytestmark = needs_tools("samtools", "bcftools", "bgzip", "tabix")

_CADD_HEADER = "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED"


@pytest.fixture(autouse=True)
def _in_process_chain_cadd(
    monkeypatch: pytest.MonkeyPatch, reuse_tool_versions: None
) -> None:
    del reuse_tool_versions
    install_cached_build_parser(monkeypatch)

    def run_step_command(command: list[str], **kwargs: Any) -> Any:
        if isinstance(command, (list, tuple)) and list(command[:3]) == [
            sys.executable,
            "-m",
            "wgsextract_cli.main",
        ]:
            tokens = list(command[3:])
            admitted_by = None
            if tokens and tokens[0].startswith(WORKSPACE_LEASE_ARGUMENT):
                admitted_by = tokens.pop(0)[len(WORKSPACE_LEASE_ARGUMENT) :]
            code, out, err = run_cli_in_process(
                tokens,
                env=kwargs.get("env"),
                cwd=kwargs.get("cwd"),
                admitted_by=admitted_by,
            )
            if code != 0 and kwargs.get("check", True):
                raise subprocess.CalledProcessError(
                    code, command, output=out, stderr=err
                )
            return subprocess.CompletedProcess(command, code, out, err)
        return run_command(command, **kwargs)

    monkeypatch.setattr(chain_mod, "run_command", run_step_command)


@pytest.fixture(scope="module")
def _cadd_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_root = shared_basetemp_cache(tmp_path_factory, "chain-cadd")
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    if not ready.is_file():
        with build_lock(str(cache_root / ".build.lock")):
            if not ready.is_file():
                sample = _sample(cache_root, SAMPLE_ROWS)
                downloads = cache_root / "downloads"
                downloads.mkdir(parents=True, exist_ok=True)
                _tsv(
                    downloads / "cadd_hg38.tsv.gz",
                    _CADD_HEADER,
                    ["1 100 C T 2.5 24.1"],
                )
                _tsv(
                    downloads / "cadd_indel_hg38.tsv.gz",
                    _CADD_HEADER,
                    ["1 400 CA C 4.2 31"],
                )
                reference_for_vcf(cache_root / "genomes" / "hg38.fa.gz", sample)
                ready.write_text("ok\n", encoding="utf-8")
    return cache_root


@pytest.mark.parametrize("with_indels", [False, True])
def test_1093_chain_cadd_applies_the_resolved_snv_and_indel_resources(
    tmp_path: Path, with_indels: bool, _cadd_inputs: Path
) -> None:
    library = tmp_path / "lib"
    resources = library / "downloads"
    genomes = library / "genomes"
    resources.mkdir(parents=True)
    genomes.mkdir(parents=True)

    sample_dir = tmp_path / "in"
    sample_dir.mkdir()
    sample = sample_dir / "sample.vcf.gz"
    for suffix in ("", ".tbi"):
        shutil.copy2(
            _cadd_inputs / "in" / f"sample.vcf.gz{suffix}", f"{sample}{suffix}"
        )
    shutil.copy2(
        _cadd_inputs / "downloads" / "cadd_hg38.tsv.gz",
        resources / "cadd_hg38.tsv.gz",
    )
    if with_indels:
        shutil.copy2(
            _cadd_inputs / "downloads" / "cadd_indel_hg38.tsv.gz",
            resources / "cadd_indel_hg38.tsv.gz",
        )
    for suffix in ("", ".fai", ".gzi"):
        shutil.copy2(
            _cadd_inputs / "genomes" / f"hg38.fa.gz{suffix}",
            genomes / f"hg38.fa.gz{suffix}",
        )

    output = tmp_path / "out"
    run_wgsextract(
        "annotate", "chain", "--vcf-input", str(sample), "--ref", str(library),
        "--annotations", "cadd", "--outdir", str(output),
    )  # fmt: skip
    scores = dict(
        row.split(":", 1)
        for row in _query(output / "chain_annotated.vcf.gz", "%ID:%CADD_PHRED\n")
    )
    assert scores["snv"] == "24.1"
    assert scores["del"] == ("31" if with_indels else ".")
    assert not list(output.glob("chain_step_*"))
