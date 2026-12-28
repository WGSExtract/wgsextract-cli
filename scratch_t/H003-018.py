# tests/test_ancestry_reference_build.py
def test_aadr_eligible_skips_a_row_missing_only_the_last_column(tmp_path: Path) -> None:
    from scripts.ancestry_reference import aadr

    header = [
        "Genetic ID", "Individual ID", "Publication abbreviation", "Group ID",
        "Family relations", "Data type", "Date mean in BP",
    ]  # fmt: skip
    study = aadr.REICH_CC0[0]
    whole = ["S1", "I1", study, "Somali", "n/a", aadr.DATA_TYPE, "0"]
    truncated = ["S2", "I2", study, "Somali", "n/a", aadr.DATA_TYPE]
    anno = tmp_path / "panel.anno"
    anno.write_text(
        "".join("\t".join(row) + "\n" for row in (header, whole, truncated)),
        encoding="utf-8",
    )
    sgdp = tmp_path / "sgdp.tsv"
    sgdp.write_text("header\n", encoding="latin-1")

    kept, _ = aadr.eligible(anno, sgdp)

    assert kept == {"Somali": ["S1"]}
