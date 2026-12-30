"""Focused personal_report sections regressions."""

import json
import shutil
from html import escape
from pathlib import Path
from typing import Any

import pytest

from tests import test_panel_spec as _panel_spec_mod
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.test_panel_spec import _audit_inputs
from tests.test_personal_report import (
    _acmg_run as _acmg_run,
)
from tests.test_personal_report import (
    _acmg_section as _acmg_section,
)
from tests.test_personal_report import (
    _cli as _cli,
)
from tests.test_personal_report import (
    _manifest as _manifest,
)
from tests.test_personal_report import (
    _overview_contamination as _overview_contamination,
)
from tests.test_personal_report import (
    _touch as _touch,
)
from tests.test_personal_report import (
    _validate_report as _validate_report,
)
from tests.test_personal_report import (
    sample as sample,
)
from tests.test_personal_report import (
    served_lists as served_lists,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index,
    install_cached_build_parser,
)
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import personal_report as pr
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.step_identity import file_fingerprint
from wgsextract_cli.core.utils import run_command


@pytest.fixture(autouse=True)
def _fast_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


@pytest.fixture(scope="module")
def _sections_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "personal-report-sections")


def _cached_audit_inputs(dest: Path, cache_dir: Path) -> tuple[Path, Path, Path]:
    bgzip = get_tool_path("bgzip")
    tabix = get_tool_path("tabix")
    if bgzip is None or tabix is None:
        return _audit_inputs(dest, phase_set="1")
    cached = atomic_fixture_cache(
        cache_dir,
        b"audit-inputs-phase-set-1",
        source_files=(Path(__file__), Path(_panel_spec_mod.__file__)),
        tools=(bgzip, tabix),
        names=("panel.json", "audit.vcf.gz", "audit.vcf.gz.tbi", "audit.g.vcf"),
        build=lambda root: _audit_inputs(root, phase_set="1"),
    )
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("panel.json", "audit.vcf.gz", "audit.vcf.gz.tbi", "audit.g.vcf"):
        shutil.copy2(cached / name, dest / name)
    return dest / "panel.json", dest / "audit.vcf.gz", dest / "audit.g.vcf"


def test_pgx_and_lineage_labels_come_from_the_callers_evidence(sample):
    sections = pr.build_report(sample)["sections"]
    (cyp2d6,) = sections["pharmacogenomics"]["findings"]
    assert (cyp2d6["value"], cyp2d6["confidence"]) == ("*1/*2", "high")
    (mt,) = sections["lineage"]["findings"]
    assert (mt["value"], mt["confidence"]) == ("H1a", "high")
    assert any("H1a" in link["url"] for link in mt["links"])


@pytest.fixture
def family_vcf(tmp_path: Path) -> Path:
    family = tmp_path / "family.vcf"
    family.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=50>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tCHILD\tMOTHER\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/0\t1/1\n",
        encoding="utf-8",
    )
    return family


@needs_htslib
def test_1967_folder_override_requires_a_single_person(
    tmp_path: Path, family_vcf: Path
) -> None:
    folder = tmp_path / "workspace"
    folder.mkdir()
    (folder / "genome-config.toml").touch()
    only_child = folder / "child.vcf"
    run_command(["bcftools", "view", "-s", "CHILD", "-o", only_child, family_vcf])
    _manifest(folder, "child", "vcf stats", inputs=((only_child, "vcf_input"),))
    SampleWorkspace(folder).set_overrides({"sex": "Female"})

    def declared_sex(
        input_file: Path | None, sample: str | None = None
    ) -> list[tuple[object, object]]:
        report = pr.build_report(folder, input_file=input_file, sample=sample)
        return [
            (fact["value"], fact["source"])
            for fact in report["sections"]["overview"]["facts"]
            if fact["name"] == "sex"
        ]

    assert declared_sex(None) == [("Female", "override")]
    other_reads = Path(sam_to_bam([
        "@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:50",
        "@RG\tID:run\tSM:MOTHER",
        "read\t0\tchr1\t1\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:run",
    ], tmp_path / "MOTHER.bam"))  # fmt: skip
    separate = _manifest(
        folder, "mother", "lineage mt", inputs=((other_reads, "input"),)
    )
    assert declared_sex(only_child) == []
    separate.unlink()

    # Even an untracked callset is evidence this isn't a single-person folder.
    (folder / ".archive").mkdir()
    joint = Path(shutil.copyfile(family_vcf, folder / ".archive" / "family.vcf"))
    assert declared_sex(only_child) == []
    assert declared_sex(joint, "MOTHER") == []


@needs_htslib
@pytest.mark.parametrize("version", ["2.1", "3.0", "3.1"])
def test_1967_cram_report_evidence_requires_a_matching_header(
    tmp_path: Path, family_vcf: Path, version: str
) -> None:
    (tmp_path / "genome-config.toml").touch()
    reference = write_fasta(tmp_path / "tiny.fa", {"chr1": "A" * 50})
    for label, rg, extra, haplogroup in (
        ("MOTHER", "\tSM:MOTHER", "", "J1a"),
        ("unknown", "", "", "K1a"),
        ("CHILD", "\tSM:CHILD", "", "H1a"),
        ("partial", "\tSM:CHILD", "@RG\tID:other\n", "U5a"),
    ):
        reads = tmp_path / f"{label}.cram"
        sam = reads.with_suffix(".sam")
        sam.write_text(
            "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:50\n"
            f"@RG\tID:run{rg}\n{extra}"
            "read\t0\tchr1\t1\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:run\n"
            + (
                "other\t0\tchr1\t6\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:other\n"
                if extra
                else ""
            ),
            encoding="utf-8",
        )
        run_command([
            "samtools", "view", "-C", "--output-fmt-option", f"version={version}",
            "-T", reference, "-o", reads, sam,
        ])  # fmt: skip
        evidence = _touch(tmp_path / f"{label}-lineage.txt")
        _manifest(
            tmp_path, f"{label}-lineage", "lineage mt",
            inputs=((reads, "input"),), outputs=((evidence, "haplogroup_report"),),
            metrics={"haplogroup": haplogroup, "haplogroup_quality": 0.99},
        )  # fmt: skip
        if label == "unknown":
            with pytest.raises(pr.UsageError, match="--input"):
                pr.build_report(tmp_path)
    reference.unlink()

    with pytest.raises(pr.UsageError, match="--input"):
        pr.build_report(tmp_path)
    for reads in tmp_path.glob("*.cram"):
        _manifest(tmp_path, f"{reads.stem}-phase", "call phase",
                  inputs=((family_vcf, "vcf_input"), (reads, "input")))  # fmt: skip
    for participant, expected in (("CHILD", "H1a"), ("MOTHER", "J1a")):
        report = pr.build_report(tmp_path, input_file=family_vcf, sample=participant)
        assert [f["value"] for f in report["sections"]["lineage"]["findings"]] == [
            expected
        ]
    other = tmp_path / "only-mother.vcf"
    run_command(["bcftools", "view", "-s", "MOTHER", "-o", other, family_vcf])
    _manifest(
        tmp_path, "only-mother", "vcf stats",
        inputs=((other, "vcf_input"),), finished="2099-01-01T00:00:00+00:00",
    )  # fmt: skip
    report = pr.build_report(tmp_path, input_file=tmp_path / "partial.cram")
    assert report["sample"]["vcf"] is None
    assert [f["value"] for f in report["sections"]["lineage"]["findings"]] == ["H1a"]
    with pytest.raises(pr.UsageError, match="--sample"):
        pr.build_report(tmp_path, input_file=tmp_path / "unknown.cram")
    sites = tmp_path / "sites.vcf"
    run_command(["bcftools", "view", "-G", "-o", sites, family_vcf])
    _manifest(
        tmp_path, "sites", "vcf stats",
        inputs=((sites, "vcf_input"),), finished="2099-01-02T00:00:00+00:00",
    )  # fmt: skip
    with pytest.raises(pr.UsageError, match="--sample"):
        pr.build_report(tmp_path, input_file=tmp_path / "unknown.cram")
    with pytest.raises(pr.UsageError, match="--input"):
        pr.build_report(tmp_path)
    workspace = SampleWorkspace(tmp_path)
    for participant in ("CHILD", "MOTHER"):
        workspace.record(
            "mean_coverage", tmp_path / f"{participant}.cram", 40,
            method="depth", confidence="high",
        )  # fmt: skip
    with pytest.raises(pr.UsageError, match="--input"):
        pr.build_report(tmp_path, sources=[])
    external_only = tmp_path / "external-only"
    external_only.mkdir()
    (external_only / "genome-config.toml").touch()
    SampleWorkspace(external_only).set_overrides({"sex": "Female"})
    for participant in ("CHILD", "MOTHER"):
        _manifest(
            external_only, participant, "lineage mt",
            inputs=((tmp_path / f"{participant}.cram", "input"),),
        )  # fmt: skip
        if participant == "CHILD":
            report = pr.build_report(external_only)
            assert [
                f["value"]
                for f in report["sections"]["overview"]["facts"]
                if f["name"] == "sex"
            ] == ["Female"]
    with pytest.raises(pr.UsageError, match="--input"):
        pr.build_report(external_only)


@needs_htslib
def test_1900_shared_vcf_reports_do_not_borrow_other_participants_reads(
    tmp_path: Path, family_vcf: Path
) -> None:
    (tmp_path / "genome-config.toml").touch()
    family = family_vcf
    for subject, haplogroup, sex in (
        ("CHILD", "H1a", "Male"),
        ("MOTHER", "J1a", "Female"),
    ):
        bam = Path(sam_to_bam([
            "@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:50",
            f"@RG\tID:run\tSM:{subject}",
            "read\t0\tchr1\t1\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:run",
        ], tmp_path / f"{subject}.bam"))  # fmt: skip
        _manifest(tmp_path, f"{subject}-phase", "call phase",
                  inputs=((family, "vcf_input"), (bam, "input")))  # fmt: skip
        evidence = _touch(tmp_path / f"{subject}-lineage.txt")
        manifest = _manifest(
            tmp_path, f"{subject}-lineage", "lineage mt",
            inputs=((bam, "input"),), outputs=((evidence, "haplogroup_report"),),
            metrics={"haplogroup": haplogroup, "haplogroup_quality": 0.99},
        )  # fmt: skip
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
        recorded["inputs"][0]["fingerprint"] = file_fingerprint(bam)
        manifest.write_text(json.dumps(recorded), encoding="utf-8")
        SampleWorkspace(tmp_path).record(
            "sex", bam, sex, method="read evidence", confidence="high"
        )

    for subject, expected in (("CHILD", "H1a"), ("MOTHER", "J1a")):
        sections = pr.build_report(tmp_path, input_file=family, sample=subject)[
            "sections"
        ]
        assert [f["value"] for f in sections["lineage"]["findings"]] == [expected]
        assert [
            f["value"] for f in sections["overview"]["facts"] if f["name"] == "sex"
        ] == ["Male" if subject == "CHILD" else "Female"]
    shutil.copyfile(tmp_path / "CHILD.bam", tmp_path / "MOTHER.bam")
    lineage = pr.build_report(tmp_path, input_file=family, sample="CHILD")["sections"][
        "lineage"
    ]
    assert [finding["value"] for finding in lineage["findings"]] == ["H1a"]


@needs_htslib
@pytest.mark.parametrize("weighted", [False, True])
def test_1287_1617_report_shows_the_samples_matched_research_statistic(
    tmp_path: Path, weighted: bool, _sections_cache_dir: Path
) -> None:
    panel, vcf, _ = _cached_audit_inputs(tmp_path, _sections_cache_dir)
    if weighted:
        spec = json.loads(panel.read_text(encoding="utf-8"))
        spec["defaults"]["qualify"][0]["weight"] = 0.5
        panel.write_text(json.dumps(spec), encoding="utf-8")
    assert "panel_audit" not in pr.build_report(tmp_path, input_file=vcf)["sections"]
    # Only one of the two qualifying calls is in the matched coding region.
    exons = tmp_path / "exons.tsv"
    exons.write_text(
        "#contig\tchr1\t248956422\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        "MTHFR\tNM_MTHFR\tMANE Select\t+\t1\t1\tchr1\t11796321\t11796321\t11796321\t11796321\t\n"
        "NOC2L\tNM_NOC2L\tMANE Select\t+\t1\t1\tchr1\t944210\t944210\t944210\t944210\t\n",
        encoding="utf-8",
    )
    audit = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=vcf,
            exons=exons,
            null_sets=100,
            research_panel=True,
            outdir=tmp_path,
        )
    )
    failed_attempt = _manifest(
        tmp_path,
        "later-same-panel",
        "health panel audit",
        inputs=((vcf, "vcf_input"), (panel, "panel")),
        status="failed",
        finished="2099-01-01T00:00:00+00:00",
    )
    other_panel = _touch(tmp_path / "other-panel.toml")
    _manifest(
        tmp_path,
        "later-other-panel",
        "health panel audit",
        inputs=((vcf, "vcf_input"), (other_panel, "panel")),
        status="failed",
        finished="2099-01-02T00:00:00+00:00",
    )
    result = api.report.make(api.ReportMakeParams(input=vcf, outdir=tmp_path))
    outputs = {output.role: Path(output.path) for output in result.outputs}
    report = json.loads(outputs["report_json"].read_text(encoding="utf-8"))
    _validate_report(report)
    section = report["sections"]["panel_audit"]
    assert section["research_only"] is True
    (source,) = section["sources"]
    assert audit.manifest is not None
    audit_manifest = Path(audit.manifest).relative_to(tmp_path).as_posix()
    assert source["manifest"] == audit_manifest
    assert source["latest_attempt"]["manifest"] == (
        failed_attempt.relative_to(tmp_path).as_posix()
    )
    assert "newer_attempt_failed" in {w["code"] for w in section["warnings"]}
    (finding,) = section["findings"]
    assert finding["value"] == "2 qualifying allele copies"
    null_scope = (
        "0.5 weighted ALT copies (1 qualifying allele copy) across 1 eligible gene"
        if weighted
        else "1 qualifying allele copy across 1 eligible gene"
    )
    assert f"{null_scope}: empirical upper-tail p=" in finding["detail"]
    assert finding["evidence"]["file"] == "audit.panel_audit.json"
    assert finding["evidence"]["manifest"] == audit_manifest
    for role in ("report_html", "report_markdown", "findings_table"):
        content = outputs[role].read_text(encoding="utf-8")
        assert "Research use only; not a diagnosis" in content
        assert "audit.panel_audit.json" in content
        assert null_scope in content


@needs_htslib
def test_1287_shared_panel_file_never_connects_another_samples_audit(
    tmp_path: Path, _sections_cache_dir: Path
) -> None:
    alice = tmp_path / "alice"
    bob = tmp_path / "bob"
    shared = tmp_path / "results"
    alice.mkdir()
    bob.mkdir()
    (alice / "genome-config.toml").touch()
    alignment = _touch(alice / "alice.bam")
    panel, calls, gvcf = _cached_audit_inputs(bob, _sections_cache_dir)
    panel = panel.rename(alice / "shared-panel.json")
    api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=calls,
            research_panel=True,
            outdir=shared,
        )
    )
    report = pr.build_report(alice, input_file=alignment, results=(shared,))
    assert "panel_audit" not in report["sections"]
    own_gvcf = gvcf.rename(alice / "sample.g.vcf")
    api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=calls,
            gvcf=own_gvcf,
            research_panel=True,
            outdir=shared,
        )
    )
    report = pr.build_report(alice, input_file=alignment, results=(shared,))
    assert report["sections"]["panel_audit"]["findings"][0]["value"] == (
        "2 qualifying allele copies"
    )


@pytest.mark.parametrize("cyrius_filter", ["PASS", "LowQ_high_CN"])
def test_cyp2d6_unresolved_call_counts_as_ambiguous(sample, cyrius_filter):
    manifest = sample / "manifests" / "HG002_cyp2d6.manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["metrics"].update(cyp2d6_call_status="unresolved", cyp2d6_filter=cyrius_filter)
    manifest.write_text(json.dumps(data), encoding="utf-8")
    section = pr.build_report(sample)["sections"]["pharmacogenomics"]
    (finding,) = section["findings"]
    assert finding["value"] == "unresolved (Cyrius: *1/*2)"
    assert section["summary"] == "1 ambiguous gene(s)"


def test_cyp2d6_from_runs_before_issue_844_is_not_high_or_called_d6_copies(sample):
    # Issue 844: older runs recorded Cyrius's CYP2D6+CYP2D7 Total_CN as
    # cyp2d6_copy_number and no Call_info, so a unique match is unproven.
    manifest = sample / "manifests" / "HG002_cyp2d6.manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    del data["metrics"]["cyp2d6_call_status"]
    data["metrics"]["cyp2d6_copy_number"] = 4
    manifest.write_text(json.dumps(data), encoding="utf-8")
    (cyp2d6,) = pr.build_report(sample)["sections"]["pharmacogenomics"]["findings"]
    assert (cyp2d6["value"], cyp2d6["confidence"]) == ("*1/*2", "moderate")
    assert cyp2d6["confidence_reasons"] == ["call_info_unknown"]
    assert "CYP2D6+CYP2D7 copy number 4" in cyp2d6["detail"]


def test_pharmcat_genes_take_their_weakest_labelled_call(sample):
    def diplotype(a: str, b: str, phenotype: str) -> dict[str, Any]:
        return {
            "recommendationDiplotypes": [
                {
                    "allele1": {"name": a},
                    "allele2": {"name": b},
                    "phenotypes": [phenotype],
                }  # fmt: skip
            ]
        }

    phenotypes = sample / "HG002.phenotype.json"
    phenotypes.write_text(
        json.dumps(
            {
                "geneReports": {
                    "CYP2C19": diplotype("*1", "*17", "Rapid Metabolizer"),
                    "SLCO1B1": diplotype("*1", "*1", "Normal Function"),
                }
            }
        ), encoding="utf-8"
    )  # fmt: skip
    table = sample / "HG002.confidence.tsv"
    table.write_text(
        "# PharmCAT calls\nchrom\tpos\tref\talt\tgenotype\tzygosity\tconfidence\t"
        "reasons\tdepth\tgenotype_quality\talt_fraction\tgene\n"
        "chr10\t1\tC\tT\t0/1\thet\thigh\t\t30\t99\t0.5\tCYP2C19\n"
        "chr10\t2\tG\tA\t0/1\thet\tmoderate\tmoderate_gq\t30\t25\t0.5\tCYP2C19\n",
        encoding="utf-8",
    )
    report = _touch(sample / "HG002.report.html")
    _manifest(
        sample,
        "HG002.report.html",
        "health pgx",
        inputs=((sample / "HG002.vcf.gz", "input"),),
        outputs=(
            (report, "pharmcat_report"),
            (phenotypes, "pharmcat_phenotypes"),
            (table, "confidence_table"),
        ),
    )
    findings = pr.build_report(sample)["sections"]["pharmacogenomics"]["findings"]
    genes = {f["gene"]: f for f in findings}
    assert genes["CYP2C19"]["value"] == "*1/*17"
    assert genes["CYP2C19"]["confidence"] == "moderate"
    assert genes["CYP2C19"]["confidence_reasons"] == ["moderate_gq"]
    assert genes["SLCO1B1"]["confidence"] == "not_assessed"
    assert genes["CYP2C19"]["evidence"]["file"] == "HG002.report.html"
    assert genes["CYP2D6"]["confidence"] == "high"  # Cyrius


@needs_htslib
def test_842_non_definition_reference_blocks_do_not_downgrade_gene_report(sample):
    from wgsextract_cli.api.health import HealthPgxParams
    from wgsextract_cli.commands.health.pharmcat import label_pgx_calls, prepare_input
    from wgsextract_cli.core.variant_confidence import write_table

    release = sample / "release"
    release.mkdir()
    (release / "pharmcat_regions.bed").write_text("chr1\t100\t200\tPX=CYP2C19\n", encoding="utf-8")  # fmt: skip
    (release / "pharmcat_positions.vcf").write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=400>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t105\t.\tAA\tA\t.\tPASS\t.\n", encoding='utf-8'
    )  # fmt: skip
    reference = write_fasta(release / "ref.fa", {"chr1": "A" * 400})
    plain = sample / "input.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##reference=GRCh38\n##contig=<ID=chr1,length=400>\n"
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
        "chr1\t101\t.\tA\t<NON_REF>\t.\tPASS\tEND=104\tGT:DP:GQ\t0/0:40:2\n"
        "chr1\t105\t.\tA\t<NON_REF>\t.\tPASS\tEND=106\tGT:DP:GQ\t0/0:40:60\n"
        "chr1\t107\t.\tA\t<NON_REF>\t.\tPASS\tEND=200\tGT:DP:GQ\t0/0:40:2\n",
        encoding="utf-8",
    )
    vcf = fast_bgzip_index(plain, sample / "HG002.vcf.gz")
    work = sample / "work"
    work.mkdir()
    prepare_input(vcf, str(release), str(reference), str(work))
    confidence = label_pgx_calls(vcf, str(work), HealthPgxParams())
    assert {(f.pos, f.ref) for f in confidence.findings} == {
        (105, "A"),
        (106, "A"),
        (105, "AA"),
    }
    table = sample / "reference-confidence.tsv"
    write_table(str(table), confidence, ("gene", "PGX_STATE"), "PharmCAT calls")
    phenotypes = sample / "reference.phenotype.json"
    phenotypes.write_text(
        json.dumps(
            {
                "geneReports": {
                    "CYP2C19": {
                        "recommendationDiplotypes": [
                            {
                                "allele1": {"name": "*1"},
                                "allele2": {"name": "*1"},
                                "phenotypes": ["Normal Metabolizer"],
                            }
                        ],
                    }
                }
            }
        ), encoding="utf-8"
    )  # fmt: skip
    _manifest(
        sample,
        "definition-reference",
        "health pgx",
        inputs=((Path(vcf), "input"),),
        outputs=((phenotypes, "pharmcat_phenotypes"), (table, "confidence_table")),
    )
    findings = pr.build_report(sample)["sections"]["pharmacogenomics"]["findings"]
    (gene,) = [f for f in findings if f["gene"] == "CYP2C19"]
    assert gene["confidence"] == "high"
    assert "low_gq" not in gene["confidence_reasons"]


@pytest.mark.parametrize(
    ("phenotypes", "status", "consistent"),
    [
        (["Normal Metabolizer", "Intermediate Metabolizer"], "ambiguous", False),
        (["Normal Metabolizer", "Normal Metabolizer"], "ambiguous", True),
        ([], "no_call", False),
    ],
)
def test_843_ambiguous_pgx_is_one_gene_without_definitive_conflicting_guidance(
    sample, phenotypes, status, consistent
):
    phenotype = sample / "ambiguous.phenotype.json"
    alternatives = [
        {"allele1": {"name": "*1"}, "allele2": {"name": allele}, "phenotypes": [name]}
        for allele, name in zip(("*1", "*2"), phenotypes, strict=False)
    ]
    if not alternatives:
        alternatives = [
            {"allele1": {"name": "Unknown"}, "allele2": {"name": "Unknown"}}
        ]
    phenotype.write_text(
        json.dumps(
            {
                "geneReports": {
                    "CYP2C19": {
                        "recommendationDiplotypes": alternatives,
                    }
                }
            }
        ), encoding="utf-8"
    )  # fmt: skip
    _manifest(
        sample,
        "ambiguous",
        "health pgx",
        inputs=((sample / "HG002.vcf.gz", "input"),),
        outputs=((phenotype, "pharmcat_phenotypes"),),
    )
    report = pr.build_report(sample)
    section = report["sections"]["pharmacogenomics"]
    (gene,) = [f for f in section["findings"] if f["gene"] == "CYP2C19"]
    assert gene["pgx"]["status"] == status
    assert gene["pgx"]["phenotype_consistent"] is consistent
    assert gene["pgx"]["source"] == "PharmCAT"
    assert gene["evidence"]["file"] == phenotype.name
    assert gene["evidence"]["manifest"]
    assert gene["confidence"] == "low"
    assert len(gene["pgx"]["alternatives"]) == len(alternatives)
    if status == "ambiguous":
        assert "*1/*1 OR *1/*2" in gene["value"]
        assert "1 ambiguous gene(s)" in section["summary"]
        assert "Ambiguous:" in pr.render_markdown(report)
        assert "Ambiguous:" in pr.render_html(report)
    if not consistent:
        assert "no definitive guidance" in gene["detail"]
    _validate_report(report)


def test_low_coverage_warning_lowers_a_haplogroup_label(sample):
    _manifest(
        sample,
        "haplogrep",
        "lineage mt",
        outputs=((sample / "haplogrep_results.txt", "haplogroup_report"),),
        metrics={"haplogroup": "H1a", "haplogroup_quality": 0.99},
        warnings=(("low_coverage", "Low coverage."),),
    )
    (mt,) = pr.build_report(sample)["sections"]["lineage"]["findings"]
    assert (mt["confidence"], mt["confidence_reasons"]) == ("low", ["low_coverage"])


def test_a_failed_run_marks_its_section_failed(sample):
    _manifest(
        sample,
        "HG002_microarray",
        "microarray make",
        inputs=((sample / "HG002.cram", "input"),),
        outputs=((sample / "HG002_CombinedKit.txt", "combined_kit"),),
        status="failed",
    )
    microarray = pr.build_report(sample)["sections"]["microarray"]
    assert microarray["status"] == "failed"
    assert "tool crashed" in microarray["error"]
    assert microarray["missing"][0]["command"].startswith("wgsextract microarray make")


def test_outside_a_workspace_the_overview_falls_back_to_info(tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    cram = _touch(folder / "s.cram")
    _manifest(
        folder,
        "s.cram_chromosomes.tsv",
        "inspect",
        inputs=((cram, "input"),),
        metrics={"sex": "Male", "ard_mapped": 39.03, "sequencer": "NovaSeq"},
    )
    report = pr.build_report(folder)
    facts = {f["name"]: f for f in report["sections"]["overview"]["facts"]}
    assert facts["sex"]["value"] == "Male"
    assert facts["sex"]["source"] == "inspect" and facts["sex"]["confidence"] is None
    assert facts["sex"]["file"] == "s.cram"
    assert facts["mean_coverage"]["text"] == "39x"
    assert "| Sex | Male |" in pr.render_markdown(report)
    assert "not recorded" in pr.render_markdown(report)
    _validate_report(report)


@needs_htslib
def test_838_cli_proband_inconclusive_warning_survives_selected_input_report(tmp_path):
    paths = {}
    for role, gt in (("child", "0/1"), ("mother", "./."), ("father", "./.")):
        path = tmp_path / f"{role}.vcf"
        path.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            f"chr1\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT\t{gt}\n",
            encoding="utf-8",
        )
        paths[role] = str(path)
    code, output = _cli(
        "vcf",
        "trio",
        "--proband",
        paths["child"],
        "--mother",
        paths["mother"],
        "--father",
        paths["father"],
        "--outdir",
        str(tmp_path),
    )
    assert code == 0, output
    reportdir = tmp_path / "report"
    code, output = _cli(
        "report", "make", "--input", paths["child"], "--outdir", str(reportdir)
    )
    assert code == 0, output
    document = json.loads((reportdir / "child_personal_report.json").read_text(encoding="utf-8"))  # fmt: skip
    overview = document["sections"]["overview"]
    assert "inconclusive_parent_genotypes" in {w["code"] for w in overview["warnings"]}
    assert "inconclusive inheritance" in (
        reportdir / "child_personal_report.md"
    ).read_text(encoding="utf-8")
    # Family members are not merged into the child's sample identity.
    for role in ("mother", "father"):
        report = pr.build_report(tmp_path, input_file=Path(paths[role]))
        assert not report["sections"]["overview"]["sources"]


def test_838_failed_trio_alone_does_not_fail_sample_overview(tmp_path):
    child = _touch(tmp_path / "child.vcf")
    _manifest(
        tmp_path, "trio", "vcf trio", inputs=((child, "proband"),), status="failed"
    )
    overview = pr.build_report(tmp_path, input_file=child)["sections"]["overview"]
    assert overview["status"] == "not_run"
    assert not overview.get("error")


def test_issue_846_failed_str_does_not_fail_sample_overview(tmp_path):
    alignment = _touch(tmp_path / "sample.bam")
    _manifest(
        tmp_path,
        "str",
        "health repeats",
        inputs=((alignment, "alignment"),),
        status="failed",
    )
    overview = pr.build_report(tmp_path, input_file=alignment)["sections"]["overview"]
    assert overview["status"] == "not_run"
    assert not overview.get("error")
    assert "section_failed" not in {w["code"] for w in overview["warnings"]}


def test_report_shows_only_the_selected_files_contamination(tmp_path):
    """PR #631 review: in a shared folder that isn't one person's genome
    folder, Bob's FREEMIX must not be reported (or warned about) for Alice."""
    folder = tmp_path / "shared"
    folder.mkdir()
    alice = _touch(folder / "Alice.bam")
    bob = _touch(folder / "Bob.bam", "y")
    workspace = SampleWorkspace(folder)
    workspace.record("contamination", bob, 0.08, method="VB2", confidence="high")

    value, codes = _overview_contamination(pr.build_report(folder, input_file=alice))
    assert value is None
    assert "sample_contamination" not in codes

    value, codes = _overview_contamination(pr.build_report(folder, input_file=bob))
    assert value == 0.08
    assert "sample_contamination" in codes


def test_report_falls_back_to_the_contamination_run_without_a_workspace(tmp_path):
    """PR #631 review: without a sample workspace FREEMIX is only in the run's
    manifest; the report shows it and doesn't ask for the check again."""
    folder = tmp_path / "loose"
    folder.mkdir()
    bam = _touch(folder / "sample.bam")
    _manifest(
        folder,
        "sample.contamination",
        "qc contamination",
        inputs=((bam, "input"),),
        metrics={"freemix": 0.05, "freemix_confidence": "high"},
        warnings=(("sample_contamination", "About 5.0% ..."),),
    )
    report = pr.build_report(folder, input_file=bam)
    value, codes = _overview_contamination(report)
    assert value == 0.05
    assert "sample_contamination" in codes
    overview = report["sections"]["overview"]
    assert "qc contamination" in {s["command"] for s in overview["sources"]}
    assert not any("qc contamination" in m["command"] for m in overview["missing"])


def test_acmg_reports_phase_sets_only_for_phased_genotypes(tmp_path: Path) -> None:
    from wgsextract_cli.core import variant_confidence
    from wgsextract_cli.core.personal_report import acmg_calls

    vcf = tmp_path / "classified.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=ACMG_CLASS,Number=A,Type=String,Description="Research only">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t100\t.\tA\tG\t50\tPASS\tACMG_CLASS=P\tGT:PS\t0/1:100\n"
        "chr1\t200\t.\tT\tC\t50\tPASS\tACMG_CLASS=LP\tGT:PS\t0|1:200\n",
        encoding="utf-8",
    )
    result = acmg_calls.scan(vcf, variant_confidence.thresholds_from())
    assert result is not None
    assert [call.phase_set for call in result.calls] == [None, "200"]


@needs_htslib
def test_629_acmg_section_lists_listed_genes_plp_calls_as_research_only(sample):
    _acmg_run(sample)
    report = pr.build_report(sample)
    _validate_report(json.loads(json.dumps(report)))

    section = report["sections"]["acmg_research"]
    assert section["disclaimer"].startswith("Research use only; not a diagnosis")
    # The P call is in a gene off the list; the BRCA2 LP isn't carried.
    assert section["counts"] == {
        "p": 1, "lp": 1, "vus": 1, "lb": 0, "b": 0,
        "in_gene_list": 1, "outside_gene_list": 1, "unplaced": 0,
    }  # fmt: skip
    (finding,) = section["findings"]
    assert (finding["gene"], finding["value"]) == (
        "MUTYH",
        "Likely pathogenic (automated)",
    )
    assert "biallelic" in finding["note"]  # the gene list's reporting rule
    assert finding["disclaimer"] == "Research use only; not a diagnosis."
    assert finding["confidence"] == "high"
    assert "PVS1" in finding["detail"]
    assert finding["evidence"]["file"] == "acmg_annotated.vcf.gz"
    assert section["criteria_not_evaluated"] == ["PS3", "BS3", "PS4", "PP1", "PP4"]

    for page in (pr.render_html(report), pr.render_markdown(report)):
        # At the top of the section, and on its finding.
        assert page.count("Research use only; not a diagnosis.") >= 2
        assert "without a clinical genetics professional" in page
        assert "fastVEP 0.5.0" in page


@needs_htslib
def test_1900_acmg_section_does_not_report_the_first_family_member(sample):
    _acmg_run(sample, samples=("MOTHER", "CHILD"), hom_ref_samples=frozenset({"CHILD"}))
    unresolved = pr.build_report(sample)["sections"]["acmg_research"]
    assert unresolved["status"] == "not_run"
    assert unresolved["findings"] == []
    report = pr.build_report(sample, sample="CHILD")
    assert report["sections"]["acmg_research"]["counts"]["lp"] == 0


@needs_htslib
def test_1023_a_damaged_acmg_vcf_leaves_the_rest_of_the_report(sample):
    """PR #1023 review: a truncated acmg_annotated.vcf.gz aborted the whole
    report."""
    vcf = _acmg_run(sample)
    vcf.write_bytes(vcf.read_bytes()[:-60])  # cut off the BGZF EOF and more
    report = pr.build_report(sample)
    _validate_report(json.loads(json.dumps(report)))
    section = report["sections"]["acmg_research"]
    assert "unreadable_evidence" in {w["code"] for w in section["warnings"]}
    assert section["findings"] == []
    assert report["sections"]["clinvar"]["findings"]


@needs_htslib
def test_1023_rare_imputed_acmg_plp_is_counted_but_not_listed(sample):
    """PR #1023 review: an imputed LP rarer than 1% in the panel was listed
    as a finding (docs/variant-confidence.md)."""
    _acmg_run(sample, mutyh_info="IMP;RAF=0.001")
    section = _acmg_section(sample)
    assert section["findings"] == []
    assert section["counts"]["lp"] == 1  # still counted among the carried
    assert "rare_imputed_not_listed" in {w["code"] for w in section["warnings"]}


@needs_htslib
def test_1023_contaminated_sample_caps_acmg_findings_at_moderate(sample):
    """PR #1023 review: recorded FREEMIX above qc_max_contamination left a
    well-supported P/LP call at high confidence."""
    _acmg_run(sample)
    SampleWorkspace(sample).record(
        "contamination", sample / "HG002.cram", 0.08, method="VB2", confidence="high"
    )
    (finding,) = _acmg_section(sample)["findings"]
    assert finding["confidence"] == "moderate"
    assert "sample_contaminated" in finding["confidence_reasons"]


@pytest.mark.parametrize(
    ("tree_id", "status"),
    [
        ("yfull", "called"),
        ("yfull", "tie"),
        ("yfull", "no_positive_evidence"),
        ("ftdna", "called"),
        ("ftdna", "tie"),
        ("isogg", "called"),
        ("isogg", "tie"),
        ("theytree", "called"),
        ("theytree", "tie"),
    ],
)
def test_clade_finder_lineage_primary_candidate_links_match_result_card(
    sample, tree_id, status
):
    from wgsextract_cli.core import result_card, results
    from wgsextract_cli.core.lineage_links import tree_links_for

    candidates = (
        []
        if status == "no_positive_evidence"
        else [{"haplogroup": "R1b1a1b", "derived_markers": ["M269", "PF6517"]}]
    )
    if status == "tie":
        candidates.append({"haplogroup": "R1b1a1b1a1", "derived_markers": ["U106"]})
    metrics = {"haplogroup": "R1b1a1b"} if status == "called" else {}
    details = {
        "algorithm": "clade-finder",
        "tree_calls": [
            {
                "id": tree_id,
                "name": tree_id,
                "status": status,
                "haplogroup": "R1b1a1b" if status == "called" else "NA",
                "score": 3 if candidates else None,
                "candidates": candidates,
            },
            {
                "id": "yfull",
                "status": "called",
                "haplogroup": "R1b1a1b1a2",
                "candidates": [
                    {"haplogroup": "R1b1a1b1a2", "derived_markers": ["P312"]}
                ],
            },
        ],
    }
    manifest = _manifest(
        sample,
        "clade-finder-links",
        "lineage y",
        inputs=((sample / "HG002.cram", "input"),),
        metrics=metrics,
    )
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["details"] = details
    manifest.write_text(json.dumps(document), encoding="utf-8")
    findings = pr.build_report(sample)["sections"]["lineage"]["findings"]
    y_findings = [f for f in findings if f["label"] == "Y-DNA haplogroup"]
    if not candidates:
        assert y_findings == []
        return
    (y,) = y_findings
    assert y["value"] == ("Tied: R1b1a1b, R1b1a1b1a1" if status == "tie" else "R1b1a1b")
    assert y["confidence"] == "not_assessed"
    assert y["confidence_reasons"] == []
    assert y["confidence_basis"] == "Clade Finder-style scoring"
    targets = [
        c["derived_markers"][0] if tree_id == "ftdna" else c["haplogroup"]
        for c in candidates
    ]
    expected_links = [
        {"label": label, "url": url}
        for target in targets
        for label, url in tree_links_for(tree_id, target)
    ]
    assert y["links"] == expected_links
    card_result = results.CommandResult(command="lineage y", status="ok")
    card_result.set_details(details)
    card = result_card.render_card(card_result)
    assert all(
        f'href="{escape(link["url"], quote=True)}"' in card for link in y["links"]
    )


def test_clade_finder_lineage_has_no_yleaf_confidence(sample):
    manifest = _manifest(
        sample,
        "clade-finder",
        "lineage y",
        inputs=((sample / "HG002.cram", "input"),),
        metrics={"haplogroup": "R1b1a1b"},
    )
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["details"] = {"algorithm": "clade-finder"}
    manifest.write_text(json.dumps(document), encoding="utf-8")
    findings = pr.build_report(sample)["sections"]["lineage"]["findings"]
    y = next(f for f in findings if f["label"] == "Y-DNA haplogroup")
    assert y["confidence"] == "not_assessed"
    assert y["confidence_reasons"] == []
    assert y["confidence_basis"] == "Clade Finder-style scoring"
