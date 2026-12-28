import json
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import benchmark_microarray_coverage as coverage
from scripts.benchmark_microarray_coverage import (
    check_resume,
    current_warnings,
    fraction_digits,
    run_identity,
    score,
)
from wgsextract_cli.commands.dev.benchmark.chip import ChipCall
from wgsextract_cli.core import config


def test_score_splits_low_coverage_errors_by_truth_class() -> None:
    truth = {
        "rs1": ChipCall("1", "AG"),
        "rs2": ChipCall("1", "AA"),
        "rs3": ChipCall("2", "CC"),
        "rs4": ChipCall("X", "TT"),
        "rs5": ChipCall("3", "AC"),
    }
    classes = {"rs1": "het", "rs2": "hom_ref", "rs3": "hom_alt", "rs4": "hom_alt"}
    classes["rs5"] = "het"
    kit = {
        "rs1": ChipCall("1", "AA"),  # het lost: one allele sampled
        "rs2": ChipCall("1", "AA"),
        "rs3": ChipCall("2", None),
        "rs4": ChipCall("X", "T"),  # haploid X matches a doubled truth
        "rs5": ChipCall("4", "AC"),  # chromosome mismatch: not eligible
        "rs9": ChipCall("5", "GT"),  # absent from truth: only kit rates
    }
    result = score(kit, truth, classes).as_dict()

    autosomes = result["groups"]["autosomes"]
    assert (autosomes["eligible"], autosomes["called"]) == (3, 2)
    assert (autosomes["concordant"], autosomes["het_called_hom"]) == (1, 1)
    assert result["groups"]["X"]["concordant"] == 1
    classes_out = result["classes"]["autosomes"]
    assert classes_out["het"]["accuracy"] == 0
    assert classes_out["hom_ref"]["accuracy"] == 1
    assert classes_out["hom_alt"]["call_rate"] == 0
    # The kit's own rates, as genotype QC sees them: 5 autosomal rows, 1 no-call.
    assert result["kit_autosomal_no_call_rate"] == pytest.approx(0.2)
    assert result["kit_autosomal_homozygosity"] == pytest.approx(0.5)


def test_fraction_is_written_as_samtools_seed_digits() -> None:
    assert fraction_digits(0.5) == "5"
    assert fraction_digits(0.033333) == "033333"
    for bad in (0.0, 1.0, 0.0000001):
        with pytest.raises(ValueError):
            fraction_digits(bad)


def test_resume_refuses_an_outdir_from_other_inputs(tmp_path) -> None:
    identity = {"input": ["a.cram", 1], "sample": "HG00096", "seed": 42}
    check_resume(tmp_path, identity)
    check_resume(tmp_path, identity)
    with pytest.raises(SystemExit, match="different sample, seed"):
        check_resume(tmp_path, {**identity, "sample": "HG00097", "seed": 7})


@pytest.mark.parametrize("changed", ["input", "ref", "truth_vcf", "config"])
def test_resume_rejects_same_size_replacement(tmp_path: Path, changed: str) -> None:
    paths = {name: tmp_path / name for name in ("input", "ref", "truth_vcf", "config")}
    for path in paths.values():
        path.write_bytes(b'target = "a.tab"\n')
    args = Namespace(**paths, sample="S1", seed=42, formats=["23andMe_V5"])
    check_resume(tmp_path, run_identity(args))
    paths[changed].write_bytes(b'target = "b.tab"\n')
    with pytest.raises(SystemExit, match=f"different {changed}"):
        check_resume(tmp_path, run_identity(args))


def test_aggregate_reports_omit_truth_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = "private-sample-identifier"
    source = tmp_path / "input"
    source.write_bytes(b"fixture")
    (tmp_path / "truth.tsv").write_text("rs1\t1\t12\t0/1\tA/G\n", encoding="utf-8")
    kit = score({}, {}, {}).as_dict()
    depths = {coverage.AUTOSOMES: 20.0}
    cached = {
        "label": "full",
        "measured_depth": depths,
        "warnings": [],
        "kits": {"CombinedKit": kit, "23andMe_V5": kit},
    }
    (tmp_path / "full").mkdir()
    (tmp_path / "full/result.json").write_text(json.dumps(cached), encoding="utf-8")
    monkeypatch.setattr(
        coverage, "target_depths", lambda *args, **kwargs: (depths, "test")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "coverage",
            "--input",
            str(source),
            "--ref",
            str(source),
            "--truth-vcf",
            str(source),
            "--sample",
            sample,
            "--outdir",
            str(tmp_path),
            "--depths",
            "20",
            "--formats",
            "23andMe_V5",
        ],
    )
    coverage.main()
    assert json.loads((tmp_path / "run.json").read_text("utf-8"))["sample"] == sample
    for report in ("summary.json", "summary.md"):
        assert sample not in (tmp_path / report).read_text("utf-8")


def test_cached_warnings_follow_the_current_depth_threshold() -> None:
    result = {
        "measured_depth": {"autosomes": 10.0, "chrX": 5.0, "chrY": 10.0},
        "warnings": ["high_homozygosity"],  # reported when the threshold was 8
    }
    with patch.dict(config.settings, {"qc_min_diploid_depth": 15.0}):
        assert current_warnings(result) == [
            "high_homozygosity",
            "low_coverage:autosomes",
        ]
    result["warnings"].append("low_coverage:autosomes")
    with patch.dict(config.settings, {"qc_min_diploid_depth": 8.0}):
        assert current_warnings(result) == ["high_homozygosity"]
