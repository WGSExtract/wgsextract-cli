"""Unit and personal-report tests for YFull and HRAS lineage links (#2171)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core.lineage_links import (
    link_target,
    normalize_haplogroup,
    sanitize_haplogroup_text,
    tree_links,
)


def _touch(path: Path, text: str = "x") -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _manifest(
    folder: Path,
    name: str,
    command: str,
    *,
    inputs: tuple[tuple[Path, str], ...] = (),
    outputs: tuple[tuple[Path, str], ...] = (),
    metrics: dict[str, Any] | None = None,
    warnings: tuple[tuple[str, str], ...] = (),
    status: str = "ok",
    finished: str = "2025-01-01T00:00:00+00:00",
    error: str = "tool crashed",
) -> Path:
    from wgsextract_cli.core.results import manifest_path_for

    path = manifest_path_for(folder / name)
    path.parent.mkdir(exist_ok=True)
    document = {
        "schema": "wgsextract.result/1",
        "command": command,
        "status": status,
        "exit_code": 0 if status == "ok" else 1,
        "error": None
        if status == "ok"
        else {"type": "WGSExtractError", "message": error},
        "inputs": [{"path": str(p), "role": r} for p, r in inputs],
        "outputs": [{"path": str(p), "role": r, "metrics": {}} for p, r in outputs],
        "metrics": metrics or {},
        "warnings": [{"code": c, "message": m, "details": {}} for c, m in warnings],
        "details": None,
        "manifest": str(path),
        "provenance": {"started": finished, "finished": finished},
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_2171_tree_links_builds_yfull_and_hras_urls_with_encoding() -> None:
    y_links = dict(tree_links("J-ZS241"))
    assert y_links["YFull"] == "https://www.yfull.com/tree/J-ZS241/"
    assert y_links["HRAS"] == "https://hras.yseq.net/?dna_type=y&hg=J-ZS241"

    mt_links = dict(tree_links(" K1a1b1a ", mitochondrial=True))
    assert mt_links["YFull mtDNA"] == "https://www.yfull.com/mtree/K1a1b1a/"
    assert mt_links["HRAS mtDNA"] == "https://hras.yseq.net/?dna_type=mt&hg=K1a1b1a"

    encoded_mt = dict(tree_links("H1a+152", mitochondrial=True))
    assert encoded_mt["YFull mtDNA"] == "https://www.yfull.com/mtree/H1a%2B152/"
    assert encoded_mt["HRAS mtDNA"] == "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152"

    apostrophe_mt = dict(tree_links("L3b'f", mitochondrial=True))
    assert apostrophe_mt["YFull mtDNA"] == "https://www.yfull.com/mtree/L3b%27f/"
    assert (
        apostrophe_mt["HRAS mtDNA"] == "https://hras.yseq.net/?dna_type=mt&hg=L3b%27f"
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "NA",
        "na",
        "N/A",
        "Unknown",
        "none",
        "unclassified",
        "-",
        ".",
        "..",
        "?",
    ],
)
def test_2171_tree_links_omits_unknown_or_empty_haplogroups(value: str) -> None:
    assert tree_links(value) == []
    assert tree_links(value, mitochondrial=True) == []


def test_2171_link_target_prefers_valid_y_marker_and_keeps_mt_unchanged() -> None:
    assert link_target("R1b1", marker=" M-leaf ") == "M-leaf"
    for invalid in (None, "", "   ", "NA", "Unknown", "-", "M-leaf\n", 42):
        assert link_target("R1b1", marker=invalid) == "R1b1"
    assert link_target("Unknown", marker="NA") == ""
    assert link_target(" H1a+152 ", marker="M-leaf", mitochondrial=True) == "H1a+152"


def test_2171_personal_report_html_includes_yfull_and_hras_links(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import personal_report as pr

    folder = tmp_path / "sample"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "y_hg.txt"), "haplogroup_report"),),
        metrics={
            "haplogroup": "R1b1",
            "haplogroup_marker": "M-leaf",
            "qc_score": 0.99,
        },
    )
    _manifest(
        folder,
        "mt_run",
        "lineage mt",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "mt_hg.txt"), "haplogroup_report"),),
        metrics={
            "haplogroup": "H1a+152",
            "haplogroup_marker": "M-leaf",
            "haplogroup_quality": 0.98,
        },
    )

    report = pr.build_report(folder)
    findings = {f["label"]: f for f in report["sections"]["lineage"]["findings"]}
    # Personal report still displays the long-form Y haplogroup while linking to its terminal marker.
    assert findings["Y-DNA haplogroup"]["value"] == "R1b1"
    assert findings["mtDNA haplogroup"]["value"] == "H1a+152"
    y_urls = {
        link["label"]: link["url"] for link in findings["Y-DNA haplogroup"]["links"]
    }
    mt_urls = {
        link["label"]: link["url"] for link in findings["mtDNA haplogroup"]["links"]
    }

    assert y_urls["YFull"] == "https://www.yfull.com/tree/M-leaf/"
    assert y_urls["HRAS"] == "https://hras.yseq.net/?dna_type=y&hg=M-leaf"
    assert y_urls["FTDNA"] == "https://discover.familytreedna.com/y-dna/M-leaf/tree"
    assert mt_urls["YFull mtDNA"] == "https://www.yfull.com/mtree/H1a%2B152/"
    assert mt_urls["HRAS mtDNA"] == "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152"

    html_text = pr.render_html(report)
    assert '<meta name="referrer" content="no-referrer">' in html_text
    assert "<td>R1b1<br>" in html_text
    assert (
        '<a href="https://www.yfull.com/tree/M-leaf/" target="_blank" '
        'rel="noopener noreferrer">YFull</a>'
    ) in html_text
    assert (
        '<a href="https://hras.yseq.net/?dna_type=y&amp;hg=M-leaf" target="_blank" '
        'rel="noopener noreferrer">HRAS</a>'
    ) in html_text
    assert (
        '<a href="https://www.yfull.com/mtree/H1a%2B152/" target="_blank" '
        'rel="noopener noreferrer">YFull mtDNA</a>'
    ) in html_text
    assert (
        '<a href="https://hras.yseq.net/?dna_type=mt&amp;hg=H1a%2B152" target="_blank" '
        'rel="noopener noreferrer">HRAS mtDNA</a>'
    ) in html_text


def test_2171_personal_report_y_links_fallback_when_marker_missing_or_invalid(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import personal_report as pr

    folder = tmp_path / "sample_fallback"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "y_hg.txt"), "haplogroup_report"),),
        metrics={"haplogroup": "J-ZS241", "haplogroup_marker": "NA", "qc_score": 0.99},
    )

    report = pr.build_report(folder)
    (finding,) = report["sections"]["lineage"]["findings"]
    assert finding["value"] == "J-ZS241"
    assert finding["detail"] == "quality 0.99"
    y_urls = {link["label"]: link["url"] for link in finding["links"]}
    assert y_urls["YFull"] == "https://www.yfull.com/tree/J-ZS241/"
    assert y_urls["HRAS"] == "https://hras.yseq.net/?dna_type=y&hg=J-ZS241"


def test_2171_personal_report_omits_links_for_unknown_haplogroup(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import personal_report as pr

    folder = tmp_path / "sample_unknown"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "y_hg.txt"), "haplogroup_report"),),
        metrics={"haplogroup": "Unknown", "qc_score": 0.99},
    )

    report = pr.build_report(folder)
    (finding,) = report["sections"]["lineage"]["findings"]
    assert finding["links"] == []
    html_text = pr.render_html(report)
    assert "yfull.com" not in html_text
    assert "hras.yseq.net" not in html_text


@pytest.mark.parametrize(
    "value",
    [
        "R-\ud800",
        "R-\ud800a",
        "R-\udc00",
        "\udc00\ud800",
        "\ud83d\ude00",
    ],
)
def test_2314_rejects_surrogate_code_points(value: str) -> None:
    assert sanitize_haplogroup_text(value) == ""
    assert normalize_haplogroup(value) == ""
    assert tree_links(value) == []
    assert tree_links(value, mitochondrial=True) == []
    assert link_target("R1b1", marker=value) == "R1b1"


def test_2314_valid_supplementary_unicode_still_encodes() -> None:
    assert normalize_haplogroup("R-\U0001f600") == "R-\U0001f600"
    links = dict(tree_links("R-\U0001f600"))
    assert links["YFull"] == "https://www.yfull.com/tree/R-%F0%9F%98%80/"
    assert links["HRAS"] == "https://hras.yseq.net/?dna_type=y&hg=R-%F0%9F%98%80"


@pytest.mark.parametrize("malformed_marker", ["R-\ud800", "R-\udc00", "M-leaf\n"])
def test_2314_personal_report_falls_back_when_marker_has_lone_surrogate(
    tmp_path: Path, malformed_marker: str
) -> None:
    from wgsextract_cli import api
    from wgsextract_cli.core import personal_report as pr

    folder = tmp_path / "sample_surrogate_marker"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "y_hg.txt"), "haplogroup_report"),),
        metrics={
            "haplogroup": "J-ZS241",
            "haplogroup_marker": malformed_marker,
            "qc_score": 0.99,
        },
    )

    report = pr.build_report(folder)
    (finding,) = report["sections"]["lineage"]["findings"]
    assert finding["value"] == "J-ZS241"
    assert finding["detail"] == "quality 0.99"
    y_urls = {link["label"]: link["url"] for link in finding["links"]}
    assert y_urls["YFull"] == "https://www.yfull.com/tree/J-ZS241/"
    assert y_urls["HRAS"] == "https://hras.yseq.net/?dna_type=y&hg=J-ZS241"
    assert y_urls["FTDNA"] == "https://discover.familytreedna.com/y-dna/J-ZS241/tree"

    outdir = tmp_path / "out"
    result = api.report.build(api.ReportParams(workspace=folder, outdir=outdir))
    assert result.status == "ok"
    html_text = (outdir / "sample_personal_report.html").read_text(encoding="utf-8")
    md_text = (outdir / "sample_personal_report.md").read_text(encoding="utf-8")
    json_text = (outdir / "sample_personal_report.json").read_text(encoding="utf-8")
    tsv_text = (outdir / "sample_personal_report_findings.tsv").read_text(
        encoding="utf-8"
    )
    for rendered in (html_text, md_text, json_text, tsv_text):
        assert "J-ZS241" in rendered
        assert "marker " not in rendered
    written_doc = json.loads(json_text)
    (written_finding,) = written_doc["sections"]["lineage"]["findings"]
    assert written_finding["detail"] == "quality 0.99"


@pytest.mark.parametrize("malformed_hg", ["R-\ud800", "R-\udc00", "R1b1\n"])
def test_2314_personal_report_drops_malformed_haplogroup_and_writes_outputs(
    tmp_path: Path, malformed_hg: str
) -> None:
    from wgsextract_cli import api
    from wgsextract_cli.core import personal_report as pr

    folder = tmp_path / "sample_surrogate_hg"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "y_hg.txt"), "haplogroup_report"),),
        metrics={
            "haplogroup": malformed_hg,
            "haplogroup_marker": "M-leaf",
            "qc_score": 0.99,
        },
    )
    _manifest(
        folder,
        "mt_run",
        "lineage mt",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "mt_hg.txt"), "haplogroup_report"),),
        metrics={
            "haplogroup": "H1a+152",
            "haplogroup_marker": malformed_hg,
            "haplogroup_quality": 0.98,
        },
    )

    report = pr.build_report(folder)
    (finding,) = report["sections"]["lineage"]["findings"]
    assert finding["label"] == "mtDNA haplogroup"
    assert finding["value"] == "H1a+152"
    assert finding["detail"] == "quality 0.98"
    assert report["sections"]["lineage"]["summary"] == "mtDNA haplogroup H1a+152"

    outdir = tmp_path / "out"
    result = api.report.build(api.ReportParams(workspace=folder, outdir=outdir))
    assert result.status == "ok"
    for filename in (
        "sample_personal_report.html",
        "sample_personal_report.md",
        "sample_personal_report.json",
        "sample_personal_report_findings.tsv",
    ):
        text = (outdir / filename).read_text(encoding="utf-8")
        assert "H1a+152" in text
        assert "marker " not in text
