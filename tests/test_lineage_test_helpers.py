"""Regression tests for ``tests/lineage_test_helpers.py``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import lineage_test_helpers
from tests.htslib_helpers import needs_htslib
from tests.lineage_test_helpers import (
    prepared_called_snps,
    prepared_clinvar_vcf,
    run_cli_in_process,
)
from wgsextract_cli.core.config import settings


def test_run_cli_in_process_isolates_config_and_returns_exit_codes(
    tmp_path: Path,
) -> None:
    before = dict(settings)
    custom = tmp_path / "custom.toml"
    custom.write_text('network_mode = "off"\n', encoding="utf-8")

    rc_ok, stdout_ok, _stderr_ok = run_cli_in_process(["--version"], stdin_str="")
    assert rc_ok == 0 and stdout_ok.strip()

    rc_err, stdout_err, _stderr_err = run_cli_in_process(
        ["--config", str(custom), "info", "--json"], stdin_str=""
    )
    assert rc_err == 2
    assert json.loads(stdout_err)["error"]["kind"] == "usage"
    assert dict(settings) == before


@needs_htslib
def test_prepared_called_snps_produces_independent_rebased_copies(
    tmp_path: Path,
) -> None:
    one_sample, one_calls = prepared_called_snps(tmp_path / "one")
    two_sample, two_calls = prepared_called_snps(tmp_path / "two")

    one_manifest = json.loads(
        (one_calls / "manifests" / "snps.vcf.manifest.json").read_text(encoding="utf-8")
    )
    two_manifest = json.loads(
        (two_calls / "manifests" / "snps.vcf.manifest.json").read_text(encoding="utf-8")
    )
    assert one_manifest["inputs"][0]["path"] == one_sample.bam
    assert two_manifest["inputs"][0]["path"] == two_sample.bam
    assert one_manifest["outputs"][0]["path"] == str(one_calls / "snps.vcf.gz")
    assert two_manifest["outputs"][0]["path"] == str(two_calls / "snps.vcf.gz")

    # Mutating one copy does not affect the other.
    (one_calls / "snps.vcf.gz.tbi").unlink()
    assert (two_calls / "snps.vcf.gz.tbi").is_file()


@needs_htslib
def test_prepared_clinvar_vcf_falls_back_when_tool_is_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject_cache(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("wrapper tools must not use prepared_files")

    monkeypatch.setattr(lineage_test_helpers, "cacheable_tool", lambda _tool: False)
    monkeypatch.setattr(lineage_test_helpers, "prepared_files", reject_cache)

    out = Path(prepared_clinvar_vcf(tmp_path, [("chr1", "1000", "A", "C", "1/1")]))
    assert out.is_file() and Path(f"{out}.tbi").is_file()
