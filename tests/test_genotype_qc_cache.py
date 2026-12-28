"""Old sampling caches and workspace facts must not retain biased read lengths."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam
from wgsextract_cli.commands.inspect import _reporting, runner
from wgsextract_cli.core import genotype_qc, sample_workspace
from wgsextract_cli.core.alignment import info_cache, metrics
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.sample_facts import FACTS
from wgsextract_cli.core.variant_files import calculate_bam_md5


@pytest.fixture
def short_reads(tmp_path: Path) -> str:
    (tmp_path / "genome-config.toml").write_text("", encoding="utf-8")
    return sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:100",
            "one\t0\tchr1\t1\t60\t1M\t*\t0\t0\tA\tI",
            "three\t0\tchr1\t2\t60\t3M\t*\t0\t0\tAAA\tIII",
        ],
        tmp_path / "short.bam",
    )


def write_cache(alignment: str, version: int | None) -> None:
    payload = {
        "input_signature": info_cache.input_signature(alignment),
        "md5_signature": calculate_bam_md5(alignment, None),
        "avg_read_len": 3.0,
        "contig_bases": {"chr1": 6},
        "chrom_table_csv": "Seq Name,Model Len,Model N Len\nchr1,100,0\n",
        "sex_inference_version": metrics.SEX_INFERENCE_VERSION,
        "n_lengths_digest": "test-basis",
    }
    if version is not None:
        payload["body_sample_version"] = version
    Path(alignment + ".wgse_info.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


@needs_htslib
@pytest.mark.parametrize("version", [None, 0, 1])
def test_read_length_reuses_only_current_sampling_cache(short_reads, version):
    write_cache(short_reads, version)
    assert info_cache.cached_info(short_reads, key="avg_read_len") is not None
    assert genotype_qc.read_length(short_reads) == (3.0 if version == 1 else 2.0)
    fact = sample_workspace.known("read_length", short_reads)
    assert fact is not None
    assert fact.value == (3.0 if version == 1 else 2.0)


@needs_htslib
@pytest.mark.parametrize("version", [None, 0, 1])
def test_cached_depths_require_current_sampling(short_reads, version):
    write_cache(short_reads, version)
    found = genotype_qc._cached_depths(short_reads, None, "test-basis")
    if version == 1:
        assert found is not None
        assert found[genotype_qc.AUTOSOMES] == pytest.approx(0.06)
    else:
        assert found is None


@needs_htslib
def test_read_length_remeasures_old_fact_and_old_cache(short_reads, monkeypatch):
    write_cache(short_reads, None)
    with monkeypatch.context() as old:
        old.setitem(FACTS, "read_length", replace(FACTS["read_length"], version=1))
        sample_workspace.record(
            "read_length", short_reads, 3.0, method="old sampler", confidence="high"
        )
    assert genotype_qc.read_length(short_reads) == 2.0
    fact = sample_workspace.known("read_length", short_reads)
    assert fact is not None and fact.value == 2.0


@needs_htslib
@pytest.mark.parametrize(
    ("name", "version", "value"),
    [("mean_coverage", 2, 3.0), ("target_depths", 4, {"autosomes": 3.0})],
)
def test_old_sampling_derived_facts_are_stale(
    short_reads, tmp_path, monkeypatch, name, version, value
):
    workspace = sample_workspace.SampleWorkspace(tmp_path)
    with monkeypatch.context() as old:
        old.setitem(FACTS, name, replace(FACTS[name], version=version))
        workspace.record(
            name, short_reads, value, method="old sampler", confidence="high"
        )
    assert workspace.detected(name, short_reads) is None
    workspace.record(name, short_reads, value, method="new sampler", confidence="high")
    assert workspace.detected(name, short_reads) is not None


def test_inspect_sampling_versions_are_not_public_details(tmp_path):
    result = CommandResult(command="inspect")
    with collecting(result):
        _reporting._record_info(
            {
                "body_sample_version": runner.BODY_SAMPLE_VERSION,
                "wes_screen_version": 1,
                "avg_read_len": 2.0,
            },
            str(tmp_path / "input.bam"),
        )
    assert result.details == {"avg_read_len": 2.0}
    assert result.metrics["avg_read_len"] == 2.0
