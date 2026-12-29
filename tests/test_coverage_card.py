"""Tests for the per-chromosome depth SVG card rendered by `qc coverage` / `inspect --detailed`."""

from __future__ import annotations

from wgsextract_cli.commands.inspect._coverage_card import render_coverage_card_html


def test_coverage_card_renders_nuclear_svg_and_separate_mt_note() -> None:
    csv_text = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "chr1,248956422,0,1000,7.5,30.2x,99.10%\n"
        "chr2,242193529,0,900,7.2,29.8x,99.05%\n"
        "chrX,156040895,0,300,2.3,15.1x,98.50%\n"
        "chrY,57227415,0,80,0.4,14.8x,45.20%\n"
        "chrM,16569,0,5000,0.01,1850.0x,100.00%\n"
        "Autosomes,2875001522,0,10000,86.0,30.0x,99.00%\n"
        "Total,3088269832,0,15000,89.0,29.5x,98.00%\n"
    )
    html = render_coverage_card_html(
        {
            "chrom_table_csv": csv_text,
            "gender": "Male",
            "metrics": {"ard_mapped": 30.0},
        }
    )
    assert "Per-chromosome read depth" in html
    assert 'role="img"' in html
    assert "<svg " in html
    assert "chr1: 30.2× (99.10%)" in html
    assert "chrX: 15.1× (98.50%)" in html
    assert "chrY: 14.8× (45.20%)" in html
    assert "<strong>MT:</strong> 1850.0×" in html
    assert "Autosomes" not in html
    assert "Total" not in html


def test_coverage_card_clips_extreme_nuclear_outlier_and_handles_empty() -> None:
    assert render_coverage_card_html({}) == ""
    csv_text = (
        "Seq Name,Model Len,Model N Len,# Segs Map,Map Gbases,Map ARD,Breadth Coverage\n"
        "1,100,0,10,1,30.0x,99%\n"
        "2,100,0,10,1,30.0x,99%\n"
        "3,100,0,10,1,30.0x,99%\n"
        "4,100,0,10,1,30.0x,99%\n"
        "5,100,0,10,1,200.0x,99%\n"
    )
    html = render_coverage_card_html({"chrom_table_csv": csv_text})
    assert "▲" in html
    assert "chr5: 200.0×" in html
