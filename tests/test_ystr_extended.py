"""Issue 2186: opt-in, rights-cleared HipSTR subset and unchanged Y-111 output."""

import csv
import json
from pathlib import Path

import pytest

from scripts.build_ystr_extended_panel import INTERRUPTED_MOTIFS, SUBSET, build_panel
from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.test_resource_licences import load_register
from tests.test_ystr import _issue_1155_reads, _spanning_reads
from wgsextract_cli.api._specs.lineage import YStrParams
from wgsextract_cli.ydna.ystr.analysis import (
    call_markers,
    write_ftdna_csv,
    write_tsv,
)
from wgsextract_cli.ydna.ystr.panel import (
    BUILDS,
    DATA,
    markers,
    provenance,
    select,
    tracts,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture_reads(build):
    return [
        (f[2], int(f[3]), f[9], int(f[4]))
        for row in _issue_1155_reads(build)
        if (f := row.split("\t"))
    ]


def test_ystr_extended_preserves_default_y111_bytes(tmp_path):
    assert YStrParams(input=Path("unused.bam")).panel == "Y-111"
    calls = call_markers(
        _fixture_reads("hg38"),
        "chrY",
        "hg38",
        select("Y-111"),
        min_reads=2,
        min_fraction=0.6,
        min_mapq=20,
    )
    table, export = tmp_path / "default.tsv", tmp_path / "default.csv"
    write_tsv(calls, table)
    write_ftdna_csv(calls, export)
    baseline = json.loads((FIXTURES / "ystr_y111_issue1155.json").read_text())
    assert table.read_bytes() == baseline["tsv"].encode()
    assert export.read_bytes() == baseline["csv"].encode()
    assert len(calls) == 111
    assert not ({m.name for m in select("Y-111")} & set(SUBSET))


@pytest.mark.parametrize("build", ["hg38", "hg19", "t2t"])
def test_ystr_extended_keeps_existing_chry_fixture_calls(build):
    reads = _fixture_reads(build)
    options = {"min_reads": 2, "min_fraction": 0.6, "min_mapq": 20}
    legacy = call_markers(reads, "chrY", build, markers(), **options)
    extended = call_markers(reads, "chrY", build, select("extended"), **options)
    assert extended[: len(legacy)] == legacy
    assert all(c.status == "no_reads" for c in extended[len(legacy) :])
    assert len(extended) == 156


@pytest.mark.parametrize(
    "build,y_length", [("hg38", 57227415), ("hg19", 59373566), ("t2t", 62460029)]
)
@needs_htslib
def test_ystr_extended_cli_calls_new_loci_and_keeps_csv_columns(
    tmp_path, build, y_length
):
    selected = select("extended")
    # The existing chrY fixture supplies legacy calls; add spanning reads at
    # each new locus, one repeat above its reference core count.
    reads = _issue_1155_reads(build)
    for marker in selected[len(markers()) :]:
        (tract,) = tracts(build, True)[marker.group]
        sequence = tract.left + "A" * (tract.hg38_length + marker.period) + tract.right
        for i in range(4):
            reads.append(
                f"{marker.name}_{i}\t0\tchrY\t{tract.start - len(tract.left)}\t60\t{len(sequence)}M\t*\t0\t0\t{sequence}\t{'I' * len(sequence)}"
            )
    # Keep the no-Y gate satisfied even if the historical fixture changes.
    reads += _spanning_reads("DYS393", 13, 4, build)
    bam = sam_to_bam(
        [f"@SQ\tSN:chrY\tLN:{y_length}", *reads], tmp_path / "extended.bam"
    )
    run_wgsextract(
        "lineage", "y-str", "--input", bam, "--build", build, "--panel", "extended"
    )
    output = tmp_path / "WGSEv6/ystr"
    with (output / "extended.ystr.tsv").open(encoding="utf-8") as handle:
        table = {row["marker"]: row for row in csv.DictReader(handle, delimiter="\t")}
    for marker in selected[len(markers()) :]:
        row = table[marker.name]
        assert (row["status"], row["value"]) == ("called", str(marker.hg38_value + 1))
        assert row["value_convention"].startswith("unverified: HipSTR")
        if marker.name in INTERRUPTED_MOTIFS:
            assert "interrupted core" in row["value_convention"]
        else:
            assert "interrupted" not in row["value_convention"]
        assert row["nist_value"] == ""
    with (output / "extended.ftdna.csv").open(encoding="utf-8") as handle:
        header = next(csv.reader(handle))
    assert header[:4] == ["DYS393", "DYS390", "DYS19", "DYS391"]
    assert header[-1] == "DYS435"
    assert not set(header) & set(SUBSET)
    meta = json.loads((output / "run.json").read_text(encoding="utf-8"))
    assert set(meta["extended_panel"]["loci"]) == set(SUBSET)


def test_ystr_extended_has_per_locus_rights_and_source_pins():
    meta = provenance(True)["extended"]
    assert select("all") == select("extended")
    assert all(not m.value_verified for m in markers(True)[len(markers()) :])
    assert len(meta["sources"]["hipstr_hg38"]["sha256"]) == 64
    for name in SUBSET:
        locus = meta["loci"][name]
        assert locus["license"] == "MIT"
        assert locus["source_locus"] == name
        assert locus["source"] in meta["sources"]
        assert locus["convention_status"] == "unverified"
        assert locus["minimum_reference_span_bp"] <= 123
    assert (
        "Copyright (c) 2017 HipSTR-Tool" in (DATA / "extended/LICENSE.txt").read_text()
    )
    rights = json.loads(
        (DATA.parents[1] / "assets/resource_terms/rights.json").read_text()
    )
    record = next(
        r for r in rights["records"] if "wheel/y-str-extended-panel" in r["entries"]
    )
    assert record["license"] == "MIT"
    assert load_register()["bundled:ystr-extended-panel"].allowed_use == {
        "personal",
        "academic",
        "commercial",
    }
    assert "extended" not in provenance()


@pytest.mark.parametrize("build", BUILDS)
def test_ystr_extended_second_batch_loads_with_single_placements(build):
    second_batch = {
        "DYS530",
        "DYS581",
        "DYS621",
        "DYS559",
        "DYS583",
        "DYS567",
        "DYS595",
        "DYS574",
        "DYS491",
        "DYS499",
        "DYS508",
        "DYS476",
        "DYS620",
        "DYS539",
        "DYS577",
        "DYS538",
        "DYS642",
        "DYS489",
        "DYS584",
        "DYS573",
        "DYS618",
        "DYS477",
        "DYS580",
    }
    loaded = {m.name: m for m in select("extended") if m.is_extended}
    assert second_batch <= loaded.keys()
    assert len(loaded) == 42
    placements = tracts(build, True)
    for name in second_batch:
        marker = loaded[name]
        assert marker.kind == "single"
        assert not marker.value_verified
        (tract,) = placements[marker.group]
        assert tract.start <= tract.end
        assert len(tract.left) == len(tract.right) == 14
        assert 24 <= tract.hg38_length <= 44
        assert not tract.trim_boundary


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize(
    "name,motif,units,interruptions,prefix",
    [
        ("DYS613", "ATG", 17, {9: "ATA"}, ""),
        ("DYS616", "TAT", 18, {15: "CAT"}, ""),
        ("DYS615", "TTG", 10, {2: "TTT"}, ""),
        ("DYS631", "AATA", 15, {5: "CATA"}, ""),
        ("DYS473", "AAT", 22, {9: "AGT", 12: "AGT"}, ""),
        ("DYS512", "AGAT", 14, {12: "AGAC"}, ""),
        ("DYS475", "TAA", 12, {9: "CAA"}, ""),
        ("DYS588", "GCATT", 15, {13: "GTATT", 14: "GTATT"}, "CATT"),
        ("DYS585", "TTATG", 13, {3: "ATATA"}, ""),
    ],
)
def test_ystr_extended_interrupted_core_counts_include_substituted_units(
    name, motif, units, interruptions, prefix, delta
):
    # Retain each hg38 substitution while varying a terminal canonical unit.
    core = "".join(interruptions.get(i, motif) for i in range(1, units + delta + 1))
    marker = next(m for m in select("extended") if m.name == name)
    (tract,) = tracts("hg38", True)[name]
    sequence = tract.left + prefix + core + tract.right
    calls = call_markers(
        [("chrY", tract.start - 14, sequence, 60) for _ in range(4)],
        "chrY",
        "hg38",
        (marker,),
        min_reads=2,
        min_fraction=0.6,
        min_mapq=20,
    )
    (call,) = calls
    assert call.status == "called"
    assert call.value == str(units + delta)
    assert marker.hg38_value == units
    assert not marker.value_verified
    assert "interrupted core" in marker.value_source
    definition = provenance(True)["extended"]["loci"][name]["interruption"]
    assert definition["motif"] == motif
    assert definition["core_units"] == units
    assert definition["interrupted_units"] == [
        {"unit_index": i, "sequence": sequence} for i, sequence in interruptions.items()
    ]
    assert tract.hg38_length == len(prefix) + units * len(motif)


def test_ystr_extended_builder_rejects_unpinned_table(tmp_path):
    table = tmp_path / "wrong.bed"
    table.write_text("chrY\t1\t4\t4\t1\tDYS453\n")
    with pytest.raises(ValueError, match="pinned SHA-256"):
        build_panel(table, {}, tmp_path / "panel")


def test_ystr_extended_builder_defaults_offline(tmp_path):
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.build_ystr_extended_panel",
            "--hg38",
            "unused.fa",
            "--hg19",
            "unused.fa",
            "--t2t",
            "unused.fa",
            "--cache",
            str(tmp_path / "empty-cache"),
            "--out",
            str(tmp_path / "panel"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Missing public Y-STR source" in result.stderr
    assert "--download" in result.stderr
    assert not (tmp_path / "panel").exists()
