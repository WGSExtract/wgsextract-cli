"""Unit and personal-report tests for YFull and HRAS lineage links (#2171)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_personal_report import _manifest, _touch
from wgsextract_cli.core import personal_report as pr
from wgsextract_cli.core.lineage_links import tree_links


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


def test_2171_personal_report_html_includes_yfull_and_hras_links(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "sample"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y-haplogroup",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "y_hg.txt"), "haplogroup_report"),),
        metrics={"haplogroup": "J-ZS241", "qc_score": 0.99},
    )
    _manifest(
        folder,
        "mt_run",
        "lineage mt-haplogroup",
        inputs=((cram, "input"),),
        outputs=((_touch(folder / "mt_hg.txt"), "haplogroup_report"),),
        metrics={"haplogroup": "H1a+152", "haplogroup_quality": 0.98},
    )

    report = pr.build_report(folder)
    findings = {f["label"]: f for f in report["sections"]["lineage"]["findings"]}
    y_urls = {
        link["label"]: link["url"] for link in findings["Y-DNA haplogroup"]["links"]
    }
    mt_urls = {
        link["label"]: link["url"] for link in findings["mtDNA haplogroup"]["links"]
    }

    assert y_urls["YFull"] == "https://www.yfull.com/tree/J-ZS241/"
    assert y_urls["HRAS"] == "https://hras.yseq.net/?dna_type=y&hg=J-ZS241"
    assert mt_urls["YFull mtDNA"] == "https://www.yfull.com/mtree/H1a%2B152/"
    assert mt_urls["HRAS mtDNA"] == "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152"

    html_text = pr.render_html(report)
    assert '<meta name="referrer" content="no-referrer">' in html_text
    assert (
        '<a href="https://www.yfull.com/tree/J-ZS241/" target="_blank" '
        'rel="noopener noreferrer">YFull</a>'
    ) in html_text
    assert (
        '<a href="https://hras.yseq.net/?dna_type=y&amp;hg=J-ZS241" target="_blank" '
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


def test_2171_personal_report_omits_links_for_unknown_haplogroup(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "sample_unknown"
    folder.mkdir()
    cram = _touch(folder / "sample.cram")
    _manifest(
        folder,
        "y_run",
        "lineage y-haplogroup",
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
