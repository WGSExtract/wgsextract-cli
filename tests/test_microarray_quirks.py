"""Vendor strand quirks: --quirks vendor writes the markers a template's vendor
revision reported on the reverse strand that way; corrected (the default) never
changes a call."""

import os

import pytest

from tests.microarray_helpers import microarray_params
from wgsextract_cli.core.microarray import quirks, templates
from wgsextract_cli.core.microarray.templates import convert_to_vendor_format
from wgsextract_cli.core.utils import WGSExtractError

HEADER = (
    "#revision\tid\tchrom\tposition\treported\tforward\tfixed_in\ttemplates"
    "\texports\tconfirmed_by\n"
)
# 23andMe's 2012-2014 V3 revision reported rsQ's C/T on the reverse strand (G/A
# forward); the 2014-2016 revision fixed it. Only the 23andMe_V3 template stands
# for the reverse-strand revision.
FIXED_LATER = (
    "23andme_v3_960613_a600774c\trsQ\t1\t1000\tAG\tCT\t23andme_v3_991791_caa65ff7"
    "\t23andMe_V3\t100\t23andme_v3_991791_caa65ff7\n"
)


@pytest.fixture
def table(tmp_path, monkeypatch):
    def write(*rows: str):
        path = tmp_path / "strand.tsv"
        path.write_text(HEADER + "".join(rows), encoding="utf-8")
        monkeypatch.setattr(quirks, "STRAND_TABLE", path)
        return path

    return write


def _export(tmp_path, template: str, **kwargs) -> list[str]:
    root = tmp_path / "lib" / "raw_file_templates"
    (root / "head").mkdir(parents=True, exist_ok=True)
    (root / "body").mkdir(exist_ok=True)
    (root / "head" / f"{template}.txt").write_text("# h\n", encoding="utf-8")
    bodies = ["rsQ\t1\t1000\nrsP\t1\t2000\n"]
    for part, body in enumerate(bodies, 1):
        suffix = f"_{part}" if len(bodies) > 1 else ""
        (root / "body" / f"{template}{suffix}.txt").write_text(body, encoding="utf-8")
    kit = tmp_path / "kit.txt"
    kit.write_text(
        "# RSID\tCHROM\tPOS\tRESULT\nx\t1\t1000\tCT\ny\t1\t2000\tAC\n", encoding="utf-8"
    )
    out = tmp_path / f"{template}.txt"
    convert_to_vendor_format(template, str(kit), str(out), str(root.parent), **kwargs)
    return out.read_text(encoding="utf-8").splitlines()[1:]


def test_each_template_gets_its_revisions_treatment_in_both_modes(tmp_path, table):
    table(FIXED_LATER)

    assert _export(tmp_path, "23andMe_V3", quirks="vendor") == [
        "rsQ\t1\t1000\tAG",
        "rsP\t1\t2000\tAC",
    ]
    # The 23andMe_V4 template stands for revisions that report rsQ forward.
    assert _export(tmp_path, "23andMe_V4", quirks="vendor") == [
        "rsQ\t1\t1000\tCT",
        "rsP\t1\t2000\tAC",
    ]
    for template in ("23andMe_V3", "23andMe_V4"):
        assert _export(tmp_path, template, quirks="corrected") == [
            "rsQ\t1\t1000\tCT",
            "rsP\t1\t2000\tAC",
        ]


def test_default_output_is_unchanged_by_the_table(tmp_path, table):
    table()
    before = _export(tmp_path, "23andMe_V3")
    table(FIXED_LATER)

    assert (
        _export(tmp_path, "23andMe_V3")
        == before
        == [
            "rsQ\t1\t1000\tCT",
            "rsP\t1\t2000\tAC",
        ]
    )
    assert quirks.quirks_mode(microarray_params(quirks=None)) == "corrected"


def test_vendor_flips_recheck_same_size_corrections_edit(tmp_path, table, monkeypatch):
    table(FIXED_LATER)
    corrections = tmp_path / "corrections.tsv"
    monkeypatch.setattr(templates, "CORRECTIONS_TABLE", corrections)
    corrections.write_bytes(b"23andMe_V3\trsP\t1\t1000\t1001\n")
    assert quirks.vendor_strand_flips("23andMe_V3") == {("rsQ", "1", "1000")}

    before = corrections.stat()
    corrections.write_bytes(b"23andMe_V3\trsQ\t1\t1000\t1001\n")
    os.utime(corrections, ns=(before.st_atime_ns, before.st_mtime_ns))

    with pytest.raises(WGSExtractError, match="rsQ is already relocated"):
        quirks.vendor_strand_flips("23andMe_V3")


@pytest.mark.parametrize(
    "row",
    [
        # 23andMe_V4's rs397507452 is relocated by corrections.tsv.
        "23andme_v4_598897_705f7288\trs397507452\tMT\t7443\tAG\tCT\t.\t23andMe_V4"
        "\t10\t23andme_v4_610544_681e6673\n",
        # NCBI36 templates already complement calls in inverted regions.
        "23andme_v3_960613_a600774c\trsQ\t1\t1000\tAG\tCT\t.\tFTDNA_V1_Affy\t10"
        "\t23andme_v4_610544_681e6673\n",
        # An A/T pair cannot show its strand.
        "23andme_v3_960613_a600774c\trsQ\t1\t1000\tAT\tAT\t.\t23andMe_V3\t10"
        "\t23andme_v4_610544_681e6673\n",
        # Every entry needs a confirming forward-strand revision.
        "23andme_v3_960613_a600774c\trsQ\t1\t1000\tAG\tCT\t.\t23andMe_V3\t10\t.\n",
        # ...from another revision: a second probe in the same one doesn't count.
        "23andme_v3_960613_a600774c\trsQ\t1\t1000\tAG\tCT\t.\t23andMe_V3\t10"
        "\t23andme_v3_960613_a600774c\n",
        "23andme_v3_960613_a600774c\trsQ\t1\t1000\tAG\tCT\tunknown_rev\t23andMe_V3"
        "\t10\t23andme_v4_610544_681e6673\n",
    ],
)
def test_table_rejects_entries_that_could_misapply(table, row):
    table(row)

    with pytest.raises(WGSExtractError):
        quirks.load_strand_quirks()


def test_mode_comes_from_config_unless_given(monkeypatch):
    monkeypatch.setitem(quirks.settings, "microarray_quirks", "vendor")

    assert quirks.quirks_mode(microarray_params(quirks=None)) == "vendor"
    assert quirks.quirks_mode(microarray_params(quirks="corrected")) == "corrected"
    monkeypatch.setitem(quirks.settings, "microarray_quirks", "raw")
    with pytest.raises(WGSExtractError):
        quirks.quirks_mode(microarray_params(quirks=None))


def test_packaged_table_loads():
    assert quirks.load_strand_quirks()
