"""Issue #2650: CLI and API/Server share one runtime execution lifecycle."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._runtime import execute
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.mygenomes.catalog import Entry
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_workspace import SampleWorkspace, current_workspace
from wgsextract_cli.main import main


def test_2650_api_rejects_unsupported_platform_before_creating_outdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API/Server execution enforces platform refusals with the same exit codes
    as CLI before creating the output directory."""
    outdir = tmp_path / "must-not-exist"
    called = False

    def impl(_params: Any) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(sys, "platform", "win32")
    cnv_result = execute(
        api.CallCnvParams(input=tmp_path / "sample.bam", outdir=outdir),
        impl,
        check=False,
    )
    assert cnv_result.exit_code == 1
    assert cnv_result.error is not None
    assert "delly is not supported on Windows" in cnv_result.error.message
    assert not outdir.exists()
    assert not called

    gpu_result = execute(
        api.ReadsAlignParams(
            r1=tmp_path / "r1.fq",
            gpu=True,
            outdir=outdir,
        ),
        impl,
        check=False,
    )
    assert gpu_result.exit_code == 2
    assert gpu_result.error is not None
    assert "--gpu is not supported on this platform" in gpu_result.error.message
    assert not outdir.exists()
    assert not called


def test_2650_cli_runs_params_preflight_before_creating_outdir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI dispatch executes Params.preflight() before making the output folder."""
    outdir = tmp_path / "preflight-out"
    fake_bam = tmp_path / "sample.bam"
    fake_bam.write_bytes(b"placeholder")

    with pytest.raises(SystemExit) as exited:
        main(
            [
                "call",
                "small",
                "--input",
                str(fake_bam),
                "--caller",
                "bcftools",
                "--scatter",
                "--outdir",
                str(outdir),
                "--json",
            ]
        )
    assert exited.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert (
        "--scatter does not apply to --caller bcftools" in payload["error"]["message"]
    )
    assert not outdir.exists()


def test_2650_api_records_outputs_and_stats_in_mygenomes_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API/Server execution catalogues finished runs in My Genomes like CLI."""
    from wgsextract_cli.core.mygenomes.catalog import load_entry

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        lambda path, *, allow_remote=False: None,
    )
    library = tmp_path / "mygenomes"
    entry_dir = library / "alice"
    entry_dir.mkdir(parents=True)
    bam = entry_dir / "alice.bam"
    bam.write_bytes(b"bam")
    Entry(id="alice", folder=entry_dir, name="Alice", kind="genome").save()

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    outdir = tmp_path / "out"
    artifact = outdir / "alice_summary.tsv"

    def fake_info(params: api.InfoParams) -> None:
        result = current_result()
        assert result is not None
        assert params.outdir is not None
        artifact.write_text("metric\tvalue\n", encoding="utf-8")
        result.add_output(artifact, role="summary")
        result.add_metrics(ard_mapped=24.6, sequencer="Illumina", sex="Female")

    with scoped_config(cfg):
        result = execute(
            api.InfoParams(input=bam, outdir=outdir),
            fake_info,
            write_manifest=False,
        )
    assert result.status == "ok"

    loaded = load_entry(entry_dir, "alice")
    assert loaded.find(artifact) is not None
    bam_record = loaded.find(bam)
    assert bam_record is not None
    assert bam_record.stats == {
        "depth": 24.6,
        "sequencer": "Illumina",
        "sex": "Female",
    }


def test_2650_api_activates_sample_workspace_for_genome_entry_inputs(
    tmp_path: Path,
) -> None:
    """API/Server execution enters active_workspace() for My Genomes entries so
    folder-wide overrides apply to nested files just like CLI."""
    library = tmp_path / "mygenomes"
    entry_dir = library / "bob"
    calls_dir = entry_dir / "calls"
    calls_dir.mkdir(parents=True)
    vcf = calls_dir / "bob.vcf.gz"
    vcf.write_bytes(b"vcf")
    Entry(id="bob", folder=entry_dir, name="Bob", kind="genome").save()
    SampleWorkspace(entry_dir).set_overrides({"sex": "male"}, vcf)

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    seen_workspace: list[SampleWorkspace | None] = []
    seen_sex: list[str | None] = []

    def fake_vcf_info(params: api.VcfInfoParams) -> None:
        from wgsextract_cli.core.sample_workspace import known

        seen_workspace.append(current_workspace())
        fact = known("sex", params.vcf_input)
        seen_sex.append(fact.value if fact else None)

    with scoped_config(cfg):
        result = execute(
            api.VcfInfoParams(vcf_input=vcf),
            fake_vcf_info,
            write_manifest=False,
        )
    assert result.status == "ok"
    assert len(seen_workspace) == 1 and seen_workspace[0] is not None
    assert seen_workspace[0].folder == SampleWorkspace(entry_dir).folder
    assert seen_sex == ["Male"]


def test_2650_api_runs_remote_url_alignment_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API/Server runs validate_alignment_input(..., allow_remote=True) for
    remote URL alignment inputs (and skips it during dry_run), matching CLI."""
    url = "https://example.org/sample.cram"
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    validated: list[tuple[object, bool]] = []

    def fake_validate(path: object, *, allow_remote: bool = False) -> None:
        validated.append((path, allow_remote))

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input",
        fake_validate,
    )
    monkeypatch.setattr(
        "wgsextract_cli.api._runtime.check_public",
        lambda _url: None,
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.results.CommandResult.add_input",
        lambda self, *args, **kwargs: None,
    )

    execute(
        api.ReadsRealignParams(
            input=url, ref=ref, outdir=tmp_path / "out", dry_run=False
        ),
        lambda _params: None,
        write_manifest=False,
    )
    assert validated == [(url, True)]

    validated.clear()
    execute(
        api.ReadsRealignParams(
            input=url, ref=ref, outdir=tmp_path / "out-dry", dry_run=True
        ),
        lambda _params: None,
        write_manifest=False,
    )
    assert validated == []
