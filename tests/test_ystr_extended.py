"""Issue 2186: opt-in, rights-cleared HipSTR subset and unchanged Y-111 output."""

import csv
import hashlib
import json
import random
from pathlib import Path

import pytest

import scripts.build_ystr_extended_panel as extended_builder
from scripts.build_ystr_extended_panel import (
    INTERRUPTED_MOTIFS,
    SUBSET,
    LocusDropped,
    build_panel,
    qualify_parts,
)
from scripts.build_ystr_panel import Core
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
    assert len(extended) == 161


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
    assert len(loaded) == 47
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
        # Tranche C1: motif blocks counted like substitutions, unit by unit.
        ("DYS502", "CAT", 13, {1: "AAT", 2: "AAT", 3: "AAT", 4: "AAT", 5: "TGC"}, ""),
        ("DYS558", "TTTA", 12, {1: "TTTG", 2: "TTTG", 3: "TTTG"}, ""),
        ("DYS633", "AAAT", 17, {6: "AGAT", 8: "AGAT", 9: "AGAT"}, ""),
        ("DYS637", "ACAT", 15, {1: "AAAT", 2: "AAAT", 3: "AAAT", 4: "AAAT"}, ""),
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


C1_CORES = {
    "DYS502": "AAT" * 4 + "TGC" + "CAT" * 8,
    "DYS558": "TTTG" * 3 + "TTTA" * 9,
    "DYS633": "AAAT" * 5 + "AGAT" + "AAAT" + "AGAT" * 2 + "AAAT" * 8,
    "DYS637": "AAAT" * 4 + "ACAT" * 11,
    "DYS526a": "CCTT" * 14,
}


@pytest.mark.parametrize(
    ("name", "build", "delta"),
    [
        (name, build, delta)
        for name in sorted(C1_CORES)
        for build in BUILDS
        for delta in (-1, 0, 1)
        if not (
            build == "hg38"
            and delta != 0
            and name in {"DYS502", "DYS558", "DYS633", "DYS637"}
        )
    ],
)
def test_ystr_extended_c1_cores_call_hg38_anchor_on_every_build(name, build, delta):
    marker = next(m for m in select("extended") if m.name == name)
    core = C1_CORES[name]
    assert len(core) == marker.hg38_value * marker.period
    unit = core[-marker.period :]
    core = core + unit * delta if delta >= 0 else core[: delta * marker.period]
    (tract,) = tracts(build, True)[name]
    assert tract.hg38_length == len(C1_CORES[name])
    sequence = tract.left + core + tract.right
    (call,) = call_markers(
        [("chrY", tract.start - 14, sequence, 60) for _ in range(4)],
        "chrY",
        build,
        (marker,),
        min_reads=2,
        min_fraction=0.6,
        min_mapq=20,
    )
    assert (call.status, call.value) == ("called", str(marker.hg38_value + delta))
    locus = provenance(True)["extended"]["loci"][name]
    if build == "hg38":
        assert (locus["core_start"], locus["core_end"]) == (tract.start, tract.end)
    assert locus["convention_status"] == "unverified"
    assert locus["read_requirement"] == "short_read"
    assert ("interruption" in locus) == (name != "DYS526a")
    assert ("interrupted core" in marker.value_source) == (name != "DYS526a")


# T2T CHM13v2.0 chrY reference tracts at the generated t2t placements.
C1_T2T_REFERENCE_ALLELES = {
    "DYS502": ("AAT" * 4 + "TGC" + "CAT" * 8, 13),
    "DYS558": ("TTTG" * 3 + "TTTA" * 9, 12),
    "DYS633": ("AAAT" * 5 + "AGAT" + "AAAT" + "AGAT" * 2 + "AAAT" * 8, 17),
    "DYS637": ("AAAT" * 4 + "ACAT" * 13, 17),
    "DYS526a": ("CCTT" * 12, 12),
}


@pytest.mark.parametrize("name", sorted(C1_T2T_REFERENCE_ALLELES))
def test_ystr_extended_c1_calls_t2t_reference_allele(name):
    marker = next(m for m in select("extended") if m.name == name)
    reference, expected = C1_T2T_REFERENCE_ALLELES[name]
    (tract,) = tracts("t2t", True)[name]
    assert tract.end - tract.start + 1 == len(reference)
    (call,) = call_markers(
        [("chrY", tract.start - 14, tract.left + reference + tract.right, 60)] * 4,
        "chrY",
        "t2t",
        (marker,),
        min_reads=2,
        min_fraction=0.6,
        min_mapq=20,
    )
    assert (call.status, call.value) == ("called", str(expected))


def test_ystr_extended_c1_records_no_dropped_loci():
    meta = provenance(True)["extended"]
    assert meta["dropped_loci"] == {}
    assert set(C1_CORES) <= set(meta["loci"])
    assert meta["sources"]["hipstr_hg38"]["sha256"] == (
        "d5b91757c7de756ada8a940cb5588e6f51aa79513ae6ce8cb4f1b9df63df9e61"
    )


def _random_chry(seed: int, length: int = 3000) -> str:
    rng = random.Random(seed)
    return "".join(rng.choice("ACGT") for _ in range(length))


def _with_repeat(ref: str, start: int, repeat: str) -> str:
    """Overwrite ref at 1-based start with repeat."""
    return ref[: start - 1] + repeat + ref[start - 1 + len(repeat) :]


@pytest.mark.parametrize(
    "parts,message",
    [
        # DYS571: a 5-bp part next to a 4-bp part.
        (
            [
                (Core(1001, 1020, "HipSTR-references", 4.0), 5),
                (Core(1032, 1071, "HipSTR-references", 10.0), 4),
            ],
            "mixed periods",
        ),
        # DYS624.2: HipSTR count 8.5.
        ([(Core(1001, 1034, "HipSTR-references", 8.5), 4)], "DYS624: non-integer"),
    ],
)
def test_ystr_extended_builder_rejects_period_and_count_rule(parts, message):
    with pytest.raises(ValueError, match=message):
        qualify_parts(message.split(":")[0], parts, {})


def test_ystr_extended_builder_rejects_tract_over_ceiling():
    # DYS469.2-like: a 102-bp CTT core widens past the 95-bp ceiling.
    ref = _with_repeat(_random_chry(1), 1001, "CTT" * 34)
    core = Core(1001, 1102, "HipSTR-references", 34.0)
    with pytest.raises(ValueError, match="DYS469: widened tract of .* exceeds 95"):
        qualify_parts("DYS469", [(core, 3)], {"hg38": ref})


def test_ystr_extended_builder_rejects_overlapping_widened_parts():
    # DYS546 .1/.2-like: two TTCC parts whose widened tracts share bases.
    ref = _with_repeat(_random_chry(2), 1001, "TTCC" * 5)
    parts = [
        (Core(1001, 1012, "HipSTR-references", 3.0), 4),
        (Core(1009, 1020, "HipSTR-references", 3.0), 4),
    ]
    with pytest.raises(ValueError, match="DYS546: widened parts overlap"):
        qualify_parts("DYS546", parts, {"hg38": ref})


def test_ystr_extended_builder_drops_locus_without_unique_placement(
    tmp_path, monkeypatch
):
    ref38 = _with_repeat(
        _with_repeat(_random_chry(3, 4000), 1001, "AGAT" * 10), 2501, "CAT" * 12
    )
    # hg19 carries a second copy of the CAT locus, so it has two placements.
    hg19 = ref38 + _random_chry(4, 200) + ref38[2300:2750] + _random_chry(5, 200)
    with pytest.raises(LocusDropped, match="DYS502: part 1 .* in hg19"):
        qualify_parts(
            "DYS502",
            [(Core(2501, 2536, "HipSTR-references", 12.0), 3)],
            {"hg38": ref38, "hg19": hg19},
        )
    table = tmp_path / "hipstr.bed"
    table.write_text(
        "chrY\t1001\t1040\t4\t10\tDYS453\nchrY\t2501\t2536\t3\t12\tDYS502\n"
    )
    digest = hashlib.sha256(table.read_bytes()).hexdigest()
    monkeypatch.setitem(extended_builder.SOURCES["hipstr_hg38"], "sha256", digest)
    monkeypatch.setattr(extended_builder, "SUBSET", ("DYS453", "DYS502"))
    build_panel(table, {"hg38": ref38, "hg19": hg19}, tmp_path / "panel")
    meta = json.loads((tmp_path / "panel/provenance.json").read_text())
    assert list(meta["loci"]) == ["DYS453"]
    assert meta["dropped_loci"] == {
        "DYS502": "DYS502: part 1 has 2 homologous placements in hg19,"
        " not one unique placement"
    }
    rows = (tmp_path / "panel/markers.tsv").read_text().splitlines()
    assert [row.split("\t")[0] for row in rows[1:]] == ["DYS453"]


def test_ystr_extended_builder_counts_every_homologous_placement():
    ref38 = _with_repeat(_random_chry(6, 4000), 2501, "CAT" * 12)
    # hg19 adds a partial copy sharing only the shortest 36-bp anchors, which the
    # strongest unique 54-bp anchor pair alone would not see.
    partial = _random_chry(7, 30) + ref38[2464:2572] + _random_chry(8, 30)
    hg19 = ref38 + _random_chry(9, 200) + partial + _random_chry(10, 200)
    with pytest.raises(LocusDropped, match="DYS502: part 1 has 2 homologous"):
        qualify_parts(
            "DYS502",
            [(Core(2501, 2536, "HipSTR-references", 12.0), 3)],
            {"hg38": ref38, "hg19": hg19},
        )


def test_ystr_extended_builder_keeps_existing_panel_when_all_dropped(
    tmp_path, monkeypatch
):
    ref38 = _with_repeat(_random_chry(3, 4000), 2501, "CAT" * 12)
    hg19 = ref38 + _random_chry(4, 200) + ref38[2300:2750] + _random_chry(5, 200)
    table = tmp_path / "hipstr.bed"
    table.write_text("chrY\t2501\t2536\t3\t12\tDYS502\n")
    digest = hashlib.sha256(table.read_bytes()).hexdigest()
    monkeypatch.setitem(extended_builder.SOURCES["hipstr_hg38"], "sha256", digest)
    monkeypatch.setattr(extended_builder, "SUBSET", ("DYS502",))
    panel = tmp_path / "panel"
    panel.mkdir()
    existing = {
        name: (DATA / "extended" / name).read_bytes()
        for name in ("markers.tsv", "loci.tsv", "provenance.json")
    }
    for name, content in existing.items():
        (panel / name).write_bytes(content)
    with pytest.raises(ValueError, match="every candidate locus was dropped: DYS502"):
        build_panel(table, {"hg38": ref38, "hg19": hg19}, panel)
    assert {name: (panel / name).read_bytes() for name in existing} == existing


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
