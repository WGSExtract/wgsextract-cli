"""MultiQC custom content from result manifests (#354)."""

import json
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools
from wgsextract_cli.core import multiqc
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import WGSExtractError


def _manifest(
    path: Path,
    command: str,
    input_path: str,
    finished: str = "2025-01-01T00:00:00Z",
    status: str = "ok",
    role: str = "input",
    outputs: list[tuple[str, str, dict]] | None = None,
    warnings: tuple[str, ...] = (),
    **metrics,
) -> Path:
    result = CommandResult(command=command, status=status)  # type: ignore[arg-type]
    result.add_input(input_path, role)
    for output, output_role, output_metrics in outputs or []:
        result.add_output(output, output_role, metrics=output_metrics)
    result.add_metrics(**metrics)
    for code in warnings:
        result.warn(code, code)
    document = result.to_dict()
    document["provenance"]["finished"] = finished
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _rows(files: dict, section: str) -> dict:
    return files[f"wgsextract_{section}_mqc.json"]["data"]


def test_sections_rows_and_general_stats(tmp_path):
    _manifest(
        tmp_path / "a.info.json",
        "inspect",
        "/data/NA12878.cram",
        sex="Female",
        ard_mapped=31.2,
        reads_mapped_pct=99.1,
        warnings=("low_coverage",),
    )
    _manifest(
        tmp_path / "haplogrep_results.txt.manifest.json",
        "lineage mt",
        "/data/NA12878.cram",
        haplogroup="H2a2a1",
        haplogroup_quality=0.93,
    )
    _manifest(
        tmp_path / "snps.vcf.manifest.json",
        "call small",
        "/data/NA12878.cram",
        variants=4_100_000,
    )
    _manifest(
        tmp_path / "k.manifest.json",
        "microarray make",
        "/data/joint.vcf.gz",
        outputs=[
            ("k1.txt", "vendor_kit", {"no_call_rate": 0.01}),
            ("k2.txt", "vendor_kit", {"no_call_rate": 0.02}),
        ],
        sample="NA12878",
        autosomal_called=600_000,
        autosomal_homozygosity=0.65,
    )
    files = multiqc.custom_content(d for _p, d in multiqc.find_documents(tmp_path))

    assert set(files) == {
        f"wgsextract_{s}_mqc.json"
        for s in (
            "alignment",
            "lineage",
            "microarray",
            "variants",
            "warnings",
            "general_stats",
        )
    }
    assert _rows(files, "alignment") == {
        "NA12878": {"sex": "Female", "ard_mapped": 31.2, "reads_mapped_pct": 99.1}
    }
    # The microarray of a joint VCF is named after the sample it selected.
    assert _rows(files, "microarray") == {
        "NA12878": {
            "autosomal_called": 600_000,
            "autosomal_homozygosity": 65.0,
            "kits": 2,
            "max_no_call_pct": 2.0,
        }
    }
    assert _rows(files, "lineage")["NA12878"]["mt_haplogroup"] == "H2a2a1"
    assert _rows(files, "variants") == {"NA12878": {"vcf_snp": 4_100_000}}
    assert _rows(files, "warnings") == {
        "NA12878": {"warnings": 1, "codes": "low_coverage"}
    }
    general = files["wgsextract_general_stats_mqc.json"]
    assert general["plot_type"] == "generalstats"
    assert general["data"]["NA12878"]["wgsextract_mt_haplogroup"] == "H2a2a1"
    table = files["wgsextract_alignment_mqc.json"]
    assert table["parent_id"] == "wgsextract" and table["plot_type"] == "table"
    assert set(table["headers"]) == {"sex", "ard_mapped", "reads_mapped_pct"}


def test_latest_successful_run_wins_and_failures_are_skipped(tmp_path):
    for name, finished, status, metrics, warnings in (
        ("new", "2025-02-01T00:00:00Z", "ok", {"sex": "Male"}, ()),
        ("old", "2025-01-01T00:00:00Z", "ok", {"ard_mapped": 10.0}, ("old",)),
        ("failed", "2025-03-01T00:00:00Z", "failed", {"ard_mapped": 1.0}, ()),
    ):
        _manifest(
            tmp_path / f"{name}.json",
            "inspect",
            "s1.bam",
            finished=finished,
            status=status,
            warnings=warnings,
            **metrics,
        )
    files = multiqc.custom_content(d for _p, d in multiqc.find_documents(tmp_path))
    # The old run's depth doesn't fill the gap in the newest run's metrics ...
    assert _rows(files, "alignment") == {"s1": {"sex": "Male"}}
    # ... but its warnings still count.
    assert _rows(files, "warnings") == {"s1": {"warnings": 1, "codes": "old"}}


@pytest.mark.parametrize(
    ("path", "role", "sample"),
    [
        ("/x/HG002.cram", "input", "HG002"),
        ("/x/P1_N.deepvariant.g.vcf.gz", "vcf_input", "P1_N.deepvariant"),
        ("/x/P1_R1.fastq.gz", "fastq_r1", "P1_R1"),
    ],
)
def test_sample_name_strips_type_extensions(path, role, sample):
    document = {"inputs": [{"path": path, "role": role}]}
    assert multiqc.sample_name(document) == sample


def test_discovery_skips_other_json_hidden_dirs_and_own_files(tmp_path):
    _manifest(tmp_path / "info.json", "inspect", "s.bam", ard_mapped=1.0)
    (tmp_path / "other.json").write_text('{"schema": "something/1"}', encoding="utf-8")
    (tmp_path / "broken.manifest.json").write_text("{", encoding="utf-8")
    hidden = tmp_path / ".cache"
    hidden.mkdir()
    _manifest(hidden / "x.manifest.json", "inspect", "h.bam", ard_mapped=1.0)
    (tmp_path / "wgsextract_alignment_mqc.json").write_text("{}", encoding="utf-8")
    assert [p.name for p, _d in multiqc.find_documents(tmp_path)] == ["info.json"]


def test_write_removes_stale_section_files(tmp_path):
    (tmp_path / "wgsextract_lineage_mqc.json").write_text("{}", encoding="utf-8")
    (tmp_path / "unrelated_mqc.json").write_text("{}", encoding="utf-8")
    files = {"wgsextract_alignment_mqc.json": {"id": "x"}}
    written = multiqc.write_custom_content(files, tmp_path)
    assert written == [tmp_path / "wgsextract_alignment_mqc.json"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "unrelated_mqc.json",
        "wgsextract_alignment_mqc.json",
    ]


def test_multiqc_metrics_command(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    with pytest.raises(WGSExtractError, match="No WGS Extract result manifests"):
        run_wgsextract("qc", "multiqc", "--metrics-only", "--input", str(runs))
    _manifest(runs / "x.manifest.json", "extract mito-bam", "s.bam")
    with pytest.raises(WGSExtractError, match="has metrics MultiQC can show"):
        run_wgsextract("qc", "multiqc", "--metrics-only", "--input", str(runs))
    _manifest(runs / "info.json", "inspect", "s.bam", ard_mapped=12.5)
    out = tmp_path / "mqc"
    run_wgsextract(
        "qc", "multiqc", "--metrics-only", "--input", str(runs), "--outdir", str(out)
    )
    alignment = json.loads(
        (out / "wgsextract_alignment_mqc.json").read_text(encoding="utf-8")
    )
    assert alignment["data"] == {"s": {"ard_mapped": 12.5}}


def test_inspect_vcf_does_not_displace_alignment_metrics_in_multiqc_or_report(tmp_path):
    """P1 (#2181 review): inspecting sample.vcf.gz after sample.bam must not
    displace the BAM's alignment metrics in MultiQC or personal report overview."""
    from wgsextract_cli.core import personal_report

    bam_path = _manifest(
        tmp_path / "bam.manifest.json",
        "inspect",
        "HG002.bam",
        finished="2026-12-01T00:00:00+00:00",
        ard_mapped=31.4,
        reads_mapped_pct=99.2,
    )
    vcf_path = _manifest(
        tmp_path / "vcf.manifest.json",
        "inspect",
        "HG002.vcf.gz",
        finished="2026-12-02T00:00:00+00:00",
        records=5000,
    )
    docs = [doc for _p, doc in multiqc.find_documents(tmp_path)]
    sections = {s.id: s for s in multiqc.build_sections(docs)}
    assert sections["alignment"].rows["HG002"]["ard_mapped"] == 31.4
    assert sections["alignment"].rows["HG002"]["reads_mapped_pct"] == 99.2

    sources = [
        personal_report.Source(p, json.loads(p.read_text(encoding="utf-8")))
        for p in (bam_path, vcf_path)
    ]
    report = personal_report.build_report(tmp_path, sources=sources)
    qc = {row["name"]: row["value"] for row in report["sections"]["overview"]["qc"]}
    assert qc["ard_mapped"] == 31.4
    assert qc["reads_mapped_pct"] == 99.2

    # Extensionless alignment and .fa.gz cFASTA carrying inspect_kind are classified accurately.
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    ext_bam = _manifest(
        ext_dir / "ext_bam.manifest.json",
        "inspect",
        "HG003_blob",
        finished="2026-12-01T00:00:00+00:00",
        inspect_kind="alignment",
        ard_mapped=29.5,
    )
    ext_docs = [doc for _p, doc in multiqc.find_documents(ext_dir)]
    ext_sections = {s.id: s for s in multiqc.build_sections(ext_docs)}
    assert ext_sections["alignment"].rows["HG003_blob"]["ard_mapped"] == 29.5
    ext_src = [
        personal_report.Source(ext_bam, json.loads(ext_bam.read_text(encoding="utf-8")))
    ]
    ext_report = personal_report.build_report(ext_dir, sources=ext_src)
    ext_qc = {
        row["name"]: row["value"] for row in ext_report["sections"]["overview"]["qc"]
    }
    assert ext_qc["ard_mapped"] == 29.5

    df_dir = tmp_path / "df"
    df_dir.mkdir()
    df_fa = _manifest(
        df_dir / "df.manifest.json",
        "inspect",
        "HG004.fa.gz",
        finished="2026-12-01T00:00:00+00:00",
        inspect_kind="cfasta",
        sex="Female",
    )
    df_src = [
        personal_report.Source(df_fa, json.loads(df_fa.read_text(encoding="utf-8")))
    ]
    df_report = personal_report.build_report(df_dir, sources=df_src)
    df_facts = {
        f["name"]: f["value"] for f in df_report["sections"]["overview"]["facts"]
    }
    assert df_facts["sex"] == "Female"


@needs_tools("multiqc")
def test_multiqc_report_shows_wgsextract_sections(tmp_path):
    _manifest(tmp_path / "info.json", "inspect", "HG002.cram", ard_mapped=33.3)
    _manifest(
        tmp_path / "mt.manifest.json",
        "lineage mt",
        "HG002.cram",
        haplogroup="U5a1a1",
    )
    out = tmp_path / "report"
    run_wgsextract("qc", "multiqc", "--input", str(tmp_path), "--outdir", str(out))
    html = (out / "multiqc_report.html").read_text(encoding="utf-8")
    assert "WGS Extract" in html and "Haplogroups" in html and "U5a1a1" in html
    assert [p.name for p in out.iterdir() if not p.match(".wgse_publish-*.guard")] == [
        "multiqc_report.html"
    ]


@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
def test_3157_multiqc_omits_infinite_metrics(value):
    section = multiqc.Section("alignment", "Alignment", "Reads")
    section.add("sample", {"ard_mapped": value, "reads": 2})
    assert section.rows == {"sample": {"reads": 2}}
