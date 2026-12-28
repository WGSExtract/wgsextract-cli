"""Semantic genotype and source-status regressions for report delta."""

import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.test_release_recheck_delta import (
    NOVEMBER,
    _clinvar,
    _clinvar_section,
    _delta,
    _edited,
    _run,
    _variant_finding,
)
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.run_delta import compare

pytestmark = needs_htslib


@pytest.fixture(scope="module", autouse=True)
def _fast_run_delta_env() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        install_tool_version_cache(mp)
        install_fast_htslib_queries(mp)
        install_cached_build_parser(mp)
        yield


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Build only the read-only November baseline run, shared across xdist workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "run-delta-november")
    manifest_ptr = cache_dir / "november.path"
    if manifest_ptr.is_file():
        manifest = Path(manifest_ptr.read_text(encoding="utf-8").strip())
        if manifest.is_file():
            return {"november": manifest}

    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(cache_dir / "build.lock")):
        if manifest_ptr.is_file():
            manifest = Path(manifest_ptr.read_text(encoding="utf-8").strip())
            if manifest.is_file():
                return {"november": manifest}
        root = cache_dir / f"bundle.{os.getpid()}"
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        november = _clinvar(root / "clinvar_nov.vcf", "2026-11-15", NOVEMBER)
        manifest = _run(root, "november", november)
        tmp_ptr = cache_dir / f"november.{os.getpid()}.path"
        tmp_ptr.write_text(str(manifest), encoding="utf-8")
        os.replace(tmp_ptr, manifest_ptr)
        return {"november": manifest}


def test_2969_an_unreported_tool_version_is_not_a_change(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    # Released versions saved "Available" for these; new runs leave them out.
    def manifest(name: str, tools: dict[str, str]) -> Path:
        document = json.loads(runs["november"].read_text(encoding="utf-8"))
        document["provenance"]["tools"] = tools
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    delta = compare(
        manifest("before", {"cnvpytor": "Available", "delly": "Unknown", "vep": "1.0"}),
        manifest("after", {"vep": "1.1"}),
    )
    assert [c for c in delta["changes"] if c["area"] == "tool"] == [
        {"area": "tool", "key": "vep", "before": "1.0", "after": "1.1"}
    ]


@pytest.mark.parametrize(
    ("before_calls", "after_calls", "phase_sets", "expected"),
    [
        pytest.param(
            ("0/1", "0/1"), ("1/0", "0/1"), (None, None), set(), id="unphased-order"
        ),
        pytest.param(
            ("0|1", "1|0"),
            ("1|0", "0|1"),
            (None, None),
            set(),
            id="implicit-block-relabel",
        ),
        pytest.param(
            ("0|1", "1|0"),
            ("0|1", "0|1"),
            (None, "."),
            {11, 14},
            id="implicit-trans-to-cis",
        ),
        pytest.param(
            ("0|1", "1|2"),
            ("0|1", "2|1"),
            ("7", "8"),
            {11, 14},
            id="multiallelic-phase",
        ),
        pytest.param(
            ("0/1", "0/1"), ("1/1", "0/1"), (None, None), {11}, id="allele-dosage"
        ),
    ],
)
def test_1923_genotype_delta_compares_alleles_and_relative_phase(
    runs: dict[str, Path],
    tmp_path: Path,
    before_calls: tuple[str, str],
    after_calls: tuple[str, str],
    phase_sets: tuple[str | None, str | None],
    expected: set[int],
) -> None:
    def report(name: str, calls: tuple[str, str], phase_set: str | None) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            for pos, gt in zip((11, 14), calls, strict=True):
                _variant_finding(sections, pos)["variant"].update(
                    genotype=gt, phase_set=phase_set
                )

        return _edited(runs["november"], tmp_path / f"{name}.json", edit)

    section = _clinvar_section(
        _delta(
            report("before", before_calls, phase_sets[0]),
            report("after", after_calls, phase_sets[1]),
        )
    )
    assert {f["key"]: f["changes"] for f in section["findings"]} == {
        key: ["genotype_changed"]
        for pos, key in [(11, "1:11:C:A"), (14, "1:14:T:C")]
        if pos in expected
    }


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        (["second", "first"], []),
        (["second", "updated"], [("first", ["result_changed"])]),
        (["second"], [("first", ["removed"])]),
    ],
)
@pytest.mark.parametrize("after_genotype", ["0|1", "1|0"])
def test_reordered_findings_match_unchanged_evidence_first(
    runs, tmp_path, details, expected, after_genotype
):
    def report(name, evidence, genotype):
        def edit(sections):
            finding = _variant_finding(sections, 11)
            sections["clinvar"]["findings"] = [
                dict(
                    finding,
                    detail=text,
                    variant=dict(finding["variant"], genotype=genotype, phase_set=name),
                    evidence={
                        "file": f"{name}/clinvar.tsv",
                        "manifest": f"{name}/manifest.json",
                    },
                    links=[{"label": "source", "url": f"{name}/report.html"}],
                )
                for text in evidence
            ]

        return _edited(runs["november"], tmp_path / name, edit)

    before = report("before.json", ["first", "second"], "0|1")
    after = report("after.json", details, after_genotype)
    changes = _clinvar_section(_delta(before, after))["findings"]
    assert [(f["before"]["detail"], f["changes"]) for f in changes] == expected


def test_1923_removed_phase_partner_is_not_a_genotype_change(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    def phased(sections: dict[str, Any]) -> None:
        for pos, gt in ((11, "0|1"), (14, "1|0")):
            _variant_finding(sections, pos)["variant"].update(
                genotype=gt, phase_set="7"
            )

    def remove(sections: dict[str, Any]) -> None:
        sections["clinvar"]["findings"].remove(_variant_finding(sections, 14))

    before = _edited(runs["november"], tmp_path / "before.json", phased)
    after = _edited(before, tmp_path / "after.json", remove)
    section = _clinvar_section(_delta(before, after))
    assert {f["key"]: f["changes"] for f in section["findings"]} == {
        "1:14:T:C": ["removed"]
    }


@pytest.mark.parametrize(
    ("after_calls", "changed"),
    [
        pytest.param(
            ("0|0|1|1", "0|1|0|1", "1|0|0|1"), True, id="different-haplotypes"
        ),
        pytest.param(
            ("1|1|0|0", "1|0|1|0", "0|1|1|0"), False, id="relabelled-haplotypes"
        ),
    ],
)
def test_1923_polyploid_phase_delta_detects_whole_block_changes(
    runs: dict[str, Path],
    tmp_path: Path,
    after_calls: tuple[str, str, str],
    changed: bool,
) -> None:
    def report(name: str, calls: tuple[str, str, str]) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            for pos, gt in zip((11, 14, 15), calls, strict=True):
                _variant_finding(sections, pos)["variant"].update(
                    genotype=gt, phase_set="7"
                )

        return _edited(runs["november"], tmp_path / f"{name}.json", edit)

    section = _clinvar_section(
        _delta(
            report("before", ("0|0|1|1", "0|1|0|1", "0|1|1|0")),
            report("after", after_calls),
        )
    )
    expected = {
        key: ["genotype_changed"]
        for key in ("1:11:C:A", "1:14:T:C", "1:15:A:G")
        if changed
    }
    assert {f["key"]: f["changes"] for f in section["findings"]} == expected


def test_repeated_overview_builds_cannot_hide_a_conflict(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    def edit(sections: dict[str, Any]) -> None:
        sections["overview"]["facts"] = [
            {"name": "build", "value": "hg19"},
            {"name": "build", "value": "GRCh38"},
        ]

    mixed = _edited(runs["november"], tmp_path / "mixed.json", edit)
    with pytest.raises(CodedError) as error:
        compare(runs["november"], mixed)
    assert error.value.code == "delta_build_mismatch"


def test_gene_status_changes_without_findings(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    def report(status: str) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            sections["clinvar"].update(
                findings=[], genes=[{"gene": "BRCA1", "status": status}]
            )

        return _edited(runs["november"], tmp_path / f"{status}.json", edit)

    delta = _delta(report("negative"), report("uncertain"))
    assert {
        "area": "gene",
        "key": "clinvar BRCA1",
        "before": "status negative",
        "after": "status uncertain",
    } in delta["changes"]


def test_1923_empty_shared_section_reports_source_failure(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    def report(status: str) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            section = sections["clinvar"]
            section["findings"] = []
            section["genes"] = []
            section["sources"][0]["status"] = status
            section["sources"].append(
                dict(section["sources"][0], command="health cyp2d6", status="ok")
            )

        return _edited(runs["november"], tmp_path / f"{status}.json", edit)

    delta = _delta(report("ok"), report("failed"))
    assert {
        "area": "status",
        "key": "clinvar annotate clinvar",
        "before": "ok",
        "after": "failed",
    } in delta["changes"]
    section = _clinvar_section(delta)
    assert section["not_compared"] == ["annotate clinvar"]
    assert section["findings"] == []


def test_2181_report_diff_rejects_unmigrated_legacy_report_manifests(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    """Two pre-upgrade manifests with ``command == 'report'`` differing by one
    finding must be rejected with migration instructions rather than silently
    compared as non-report manifests with zero finding changes."""
    import json

    from wgsextract_cli import api
    from wgsextract_cli.core.command_migration import migrate_paths

    before_path = _edited(
        runs["november"],
        tmp_path / "before_legacy.manifest.json",
        lambda sections: sections["clinvar"]["findings"].pop(),
    )
    after_path = _edited(
        runs["november"],
        tmp_path / "after_legacy.manifest.json",
        lambda _sections: None,
    )
    for manifest_path in (before_path, after_path):
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        doc["command"] = "report"
        manifest_path.write_text(json.dumps(doc), encoding="utf-8")

    refused = api.report.diff(
        api.ReportDiffParams(before=before_path, after=after_path), check=False
    )
    assert refused.status == "failed"
    assert refused.error is not None
    assert refused.error.code == "unsupported_schema"
    assert f"wgsextract library migrate {before_path}" in refused.error.message

    assert migrate_paths([before_path, after_path]).rewritten == 2
    migrated = _delta(before_path, after_path)
    assert migrated["summary"]["findings_added"] == 1
