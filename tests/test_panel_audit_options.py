"""Fixture audits for opt-in sex, control exclusions, and burden saturation."""

import json
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib
from tests.test_panel_spec import _write
from wgsextract_cli import api


@pytest.fixture
def audit_files(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    vcf, exons = tmp_path / "calls.vcf", tmp_path / "exons.tsv"
    contigs = {"chr1": 248956422, "chrX": 156040895}
    loci = [
        ("SAMD11", "chr1", 923930, ["0/1"] * 4),
        ("ISG15", "chr1", 1013500, ["1/1"]),
        ("MTHFR", "chr1", 11796321, ["0/1"] * 3),
        ("MECP2", "chrX", 154021580, ["1/1"]),
        ("G6PD", "chrX", 154531390, ["1/1", "0/1"]),
    ]
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##INFO=<ID=CSQ,Number=.,Type=String,Description="Format: Allele|Consequence|IMPACT|SYMBOL">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE\n"
        + "".join(
            f"{chrom}\t{pos}\t.\tA\tT\t50\tPASS\tCSQ=T|stop_gained|HIGH|{gene}\tGT\t{call}\n"
            for gene, chrom, start, calls in loci
            for pos, call in enumerate(calls, start)
        ),
        encoding="utf-8",
    )
    exons.write_text(
        "".join(f"#contig\t{c}\t{n}\n" for c, n in contigs.items())
        + "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        + "".join(
            f"{gene}\tNM_{gene}\tMANE Select\t+\t1\t1\t{chrom}\t{pos}\t{pos + 9}\t"
            f"{pos}\t{pos + 9}\t\n"
            for gene, chrom, pos, _ in loci
        ),
        encoding="utf-8",
    )
    return (
        vcf,
        exons,
        {
            "schema": "wgsextract.panel/1",
            "id": "test-panel",
            "name": "Synthetic assay",
            "version": "1",
            "build": "GRCh38",
            "defaults": {"qualify": [{"impacts": ["HIGH"]}]},
            "groups": [{"id": "autosomal", "genes": ["MTHFR"]}],
            "calibration": {"null_sets": 100, "seed": 1886},
        },
    )


def _read_report(result: api.Result) -> dict[str, Any]:
    path = next(Path(o.path) for o in result.outputs if o.role == "panel_audit")
    report: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return report


@needs_htslib
@pytest.mark.parametrize("declared", [False, True])
def test_1886_headerless_x_calibration_uses_workspace_or_sex_flag(
    tmp_path: Path, audit_files: tuple[Path, Path, dict[str, Any]], declared: bool
) -> None:
    vcf, exons, spec = audit_files
    spec["groups"] = [{"id": "x", "genes": ["G6PD"]}]
    panel = _write(tmp_path, spec, ".toml")
    if declared:
        api.library.facts_set(
            api.library.LibraryFactsSetParams(input=vcf, sex="female")
        )
    fallback = _read_report(
        api.health.panel_audit(
            api.HealthPanelAuditParams(
                panel=panel, vcf_input=vcf, exons=exons, research_panel=True
            )
        )
    )
    baseline = fallback["groups"][0]["calibration"]
    if declared:
        assert fallback["sex"] == "Female"
        assert fallback["sex_source"] == "workspace_override"
        assert baseline["observed_allele_copies"] == 3
        skipped = _read_report(
            api.health.panel_audit(
                api.HealthPanelAuditParams(
                    panel=panel, vcf_input=vcf, research_panel=True, no_calibration=True
                )
            )
        )
        assert skipped["calibration_universe"] is None
        assert "sex" not in skipped
    else:
        assert baseline["excluded_targets"] == {"G6PD": "chromosome_out_of_scope"}
    if declared:
        out = tmp_path / "male"
        run_wgsextract(
            "health",
            "panel",
            "audit",
            "--panel",
            str(panel),
            "--vcf-input",
            str(vcf),
            "--exons",
            str(exons),
            "--sex",
            "male",
            "--research-panel",
            "--outdir",
            str(out),
        )
        data = json.loads((out / "calls.panel_audit.json").read_text(encoding="utf-8"))
        null = data["groups"][0]["calibration"]
        assert (data["sex"], data["sex_source"]) == ("Male", "override")
        assert null["strata"][0]["chromosome_class"] == "X_haploid"
        assert null["observed_allele_copies"] == 1
        assert null["null_histogram"] == {"1": 100}


@needs_htslib
@pytest.mark.parametrize("cap", [None, 1.5, 0])
def test_1886_controls_resolve_exclusions_and_share_the_panel_gene_cap(
    tmp_path: Path, audit_files: tuple[Path, Path, dict[str, Any]], cap: float | None
) -> None:
    vcf, exons, spec = audit_files
    spec["calibration"]["exclude_genes"] = ["G1P2", "MTHFR"]
    calls = vcf.read_text(encoding="utf-8").replace(
        "##FORMAT=",
        '##ALT=<ID=DEL,Description="Deletion">\n##FORMAT=',
        1,
    )
    vcf.write_text(
        calls.replace(
            "chrX\t154021580\t",
            "chr1\t11796324\t.\tA\t<DEL>\t50\tPASS\t"
            "CSQ=<DEL>|stop_gained|HIGH|MTHFR\tGT\t0/1\nchrX\t154021580\t",
            1,
        ),
        encoding="utf-8",
    )
    if cap is not None:
        spec["groups"][0]["dosage"] = {"max_gene_weight": cap}
    panel = _write(tmp_path, spec, ".toml")
    check = api.health.panel_check(api.HealthPanelCheckParams(panel=panel))
    assert check.details is not None
    assert check.details["calibration_excluded_genes"] == ["ISG15", "MTHFR"]
    data = _read_report(
        api.health.panel_audit(
            api.HealthPanelAuditParams(
                panel=panel, vcf_input=vcf, exons=exons, research_panel=True
            )
        )
    )
    (group,) = data["groups"]
    (gene,) = group["genes"]
    null = group["calibration"]
    assert gene["symbol"] == "MTHFR" and gene["qualifying_allele_copies"] == 4
    assert null["observed_allele_copies"] == 4
    assert null["control_genes"] == 1
    assert null["null_mean"] == (4 if cap is None else cap)
    if cap is not None:
        assert null["null_mean_allele_copies"] == 4
        assert null["observed_weighted_allele_copies"] == cap
        assert group["burden"]["weighted_allele_copies"] == cap
        assert [a.get("weighted_allele_copies") for a in gene["qualifying"]] == [
            cap / 3,
            cap / 3,
            cap / 3,
            None,
        ]
