import gzip
from pathlib import Path

from wgsextract_cli.commands.microarray import (
    PACKAGED_ASSETS,
    _template_search_roots,
)
from wgsextract_cli.core.microarray.formats import resolve_format_key
from wgsextract_cli.core.microarray.templates import (
    convert_to_vendor_format,
    get_template_format,
)

TEMPLATES = PACKAGED_ASSETS / "microarray" / "raw_file_templates"


def test_v1_and_v2_resolve_to_the_shipped_template():
    assert resolve_format_key("23andme_v1") == "23andMe_V2"
    assert resolve_format_key("23andMe-V2") == "23andMe_V2"
    assert get_template_format("23andMe_V2") == {
        "suffix": ".txt",
        "parts": 1,
        "build": "NCBI36",
    }


def test_2609_shipped_template_is_the_build36_marker_list():
    # 23andMe v1/v2 exports were Build 36; the template keeps that build.
    head = (TEMPLATES / "head" / "23andMe_V2.txt").read_text(encoding="utf-8")
    assert "build 36" in head and head.endswith(
        "# rsid\tchromosome\tposition\tgenotype\n"
    )
    with gzip.open(
        TEMPLATES / "body" / "23andMe_V2.txt.gz", "rt", encoding="utf-8"
    ) as f:
        rows = [line.rstrip("\n").split("\t") for line in f]
    assert len(rows) == 579070
    assert rows[0] == ["rs3094315", "1", "742429"]
    assert all(len(row) == 3 for row in rows)
    assert {row[1] for row in rows} == {*map(str, range(1, 23)), "X", "Y", "MT"}


def test_packaged_templates_are_searched_last(tmp_path):
    class Lib:
        root = None

    roots = _template_search_roots(str(tmp_path / "ref.fa"), Lib())  # type: ignore[arg-type]
    assert roots[-1] == str(PACKAGED_ASSETS)


def test_conversion_reads_the_gzipped_body(tmp_path):
    kit = tmp_path / "kit_hg19.txt"
    kit.write_text(
        "rs3094315\t1\t752566\tAG\nrs3934834\t1\t1005806\tCC\n", encoding="utf-8"
    )
    out = tmp_path / "out.txt"
    roots = [str(tmp_path), str(PACKAGED_ASSETS)]
    tally = convert_to_vendor_format("23andMe_V2", str(kit), str(out), roots)
    # No chain is given, so the GRCh37 kit's calls are matched by marker ID
    # and written at the template's Build 36 positions.
    # Every template site is tallied: two called (one het), the rest "--".
    assert tally.called == 2 and tally.het == 1
    rows = [
        row.split("\t")
        for row in out.read_text(encoding="utf-8").splitlines()
        if row[0] != "#"
    ]
    assert tally.sites == sum(1 for row in rows if row[1].isdigit())

    text = out.read_text(encoding="utf-8")
    head = (TEMPLATES / "head" / "23andMe_V2.txt").read_text(encoding="utf-8")
    assert text.startswith(head)
    body = text[len(head) :].splitlines()
    assert len(body) == 579070
    assert body[0] == "rs3094315\t1\t742429\tAG"
    assert "rs3934834\t1\t995669\tCC" in body[:5]
    assert body[1] == "rs12562034\t1\t758311\t--"


def test_a_library_template_wins_over_the_shipped_one(tmp_path):
    root = Path(tmp_path, "raw_file_templates")
    (root / "head").mkdir(parents=True)
    (root / "body").mkdir()
    (root / "head" / "23andMe_V2.txt").write_text("# library head\n", encoding="utf-8")
    (root / "body" / "23andMe_V2.txt").write_text("rs1\t1\t100\n", encoding="utf-8")
    kit = tmp_path / "kit.txt"
    kit.write_text("rs1\t1\t100\tAA\n", encoding="utf-8")
    out = tmp_path / "out.txt"
    convert_to_vendor_format(
        "23andMe_V2", str(kit), str(out), [str(tmp_path), str(PACKAGED_ASSETS)]
    )
    assert out.read_text(encoding="utf-8") == "# library head\nrs1\t1\t100\tAA\n"
