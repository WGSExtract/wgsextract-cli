import gzip
import re
from pathlib import Path

from scripts.build_23andme_b36_template import consensus
from wgsextract_cli.commands.microarray.make import (
    PACKAGED_ASSETS,
    _template_search_roots,
)
from wgsextract_cli.core.microarray.formats import resolve_format_key
from wgsextract_cli.core.microarray.templates import (
    convert_to_vendor_format,
    get_template_format,
)

TEMPLATES = PACKAGED_ASSETS / "microarray" / "raw_file_templates"


def test_consensus_counts_each_source_once_per_marker(tmp_path: Path) -> None:
    files = [tmp_path / f"{i}.23andme.txt" for i in range(3)]
    files[0].write_text(
        ("novel\t1\t20\nknown\t1\t30\n" * 5) + "shared\t1\t40\n", encoding="ascii"
    )
    for path in files[1:]:
        path.write_text("known\t1\t31\nshared\t1\t40\n", encoding="ascii")
    assert consensus([*files, files[0]], {"known"}, 3) == {
        "known": ("1", 31),
        "shared": ("1", 40),
    }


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
    raw = gzip.decompress((TEMPLATES / "body" / "23andMe_V2.txt.gz").read_bytes())
    assert raw.endswith(b"\n") and b"\r" not in raw
    assert raw.count(b"\n") == 579070
    assert raw[: raw.index(b"\n")] == b"rs3094315\t1\t742429"
    chroms = re.findall(rb"^[^\t\n]*\t([^\t\n]*)\t[^\t\n]*$", raw, re.MULTILINE)
    assert len(chroms) == 579070
    assert {c.decode("ascii") for c in set(chroms)} == {
        *map(str, range(1, 23)),
        "X",
        "Y",
        "MT",
    }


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
    text = out.read_text(encoding="utf-8")
    head = (TEMPLATES / "head" / "23andMe_V2.txt").read_text(encoding="utf-8")
    assert text.startswith(head)
    body_text = text[len(head) :]
    assert body_text.endswith("\n") and body_text.count("\n") == 579070
    with out.open(encoding="utf-8") as stream:
        rows = (
            line.rstrip("\r\n").split("\t")
            for line in stream
            if not line.startswith("#")
        )
        assert tally.sites == sum(
            1 for row in rows if len(row) == 4 and row[1].isdigit()
        )

    first5 = [line.rstrip("\r") for line in body_text.split("\n", 5)[:5]]
    assert first5[0] == "rs3094315\t1\t742429\tAG"
    assert "rs3934834\t1\t995669\tCC" in first5
    assert first5[1] == "rs12562034\t1\t758311\t--"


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
