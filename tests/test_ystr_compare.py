"""Synthetic tests for ``lineage y-str --compare`` FTDNA concordance."""

from __future__ import annotations

import csv
import dataclasses
import json
import sys
from pathlib import Path

import jsonschema
import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, sam_to_bam
from wgsextract_cli import api
from wgsextract_cli.core.results import SCHEMA_RESOURCE
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.ystr_compare import (
    compare_calls,
    load_ftdna_csv,
    summarize_consistent_offsets,
    write_concordance_json,
    write_concordance_tsv,
)
from wgsextract_cli.ydna.ystr.analysis import Call
from wgsextract_cli.ydna.ystr.panel import markers, select, tracts

# Markers these tests treat as having an unverified FTDNA counting convention.
# #2221 verified them in markers.tsv, so pin the convention here instead of
# depending on the current verification state of the shared panel.
_UNVERIFIED_FOR_TESTS = frozenset({"DYS607", "DYS552"})
_PANEL_MARKERS = markers


def _test_markers():
    return tuple(
        dataclasses.replace(
            m, value_source=f"unverified: test fixture ({m.value_source})"
        )
        if m.name in _UNVERIFIED_FOR_TESTS
        else m
        for m in _PANEL_MARKERS()
    )


@pytest.fixture
def unverified_conventions(monkeypatch: pytest.MonkeyPatch) -> None:
    import wgsextract_cli.core.ystr_compare as ystr_compare

    monkeypatch.setattr(ystr_compare, "markers", _test_markers)
    monkeypatch.setattr(sys.modules[__name__], "markers", _test_markers)


def _marker(name: str):
    return next(m for m in markers() if m.name == name)


def _call(
    name: str,
    value: str = "",
    *,
    status: str = "called",
    spanning: int = 10,
    support: int = 10,
    alleles: list[dict[str, int]] | None = None,
) -> Call:
    if alleles is None and status == "called" and value:
        alleles = [{value: support}]
    return Call(
        marker=_marker(name),
        status=status,
        value=value,
        spanning=spanning,
        support=support,
        alleles=alleles or [],
    )


def _spanning_reads(marker: str, units: int, n: int, build: str = "hg38") -> list[str]:
    """Synthetic reads spanning ``marker`` with ``units`` repeats."""
    m = _marker(marker)
    (tract,) = tracts(build)[m.group]
    assert m.hg38_value is not None
    length = tract.hg38_length + (units - m.hg38_value) * m.period
    seq = "C" * 20 + tract.left + "A" * length + tract.right + "C" * 20
    pos = tract.start - 20 - len(tract.left)
    return [
        f"{marker}_{i}\t0\tchrY\t{pos}\t60\t{len(seq)}M\t*\t0\t0\t{seq}\t{'I' * len(seq)}"
        for i in range(n)
    ]


def test_parse_horizontal_ftdna_csv_with_metadata_bom_and_banner(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "synthetic_y37.csv"
    csv_path.write_text(
        "\ufeff"
        ",Panel 1 (1-12),,,,,,,,Panel 2 (13-25),,\n"
        "Kit Number,Name,Haplogroup,DYS393,DYS390,DYS394,DYS391,DYS385,DYS389-1,DYS389-2,"
        "DYS458*,YGATAH4,YCA II,DYS442,DYS508\n"
        "SYN001,Synthetic,R-M269,13.0,24,14,11,14-11,13,29,17.2,11,19 / 23,12,15\n",
        encoding="utf-8",
        newline="\n",
    )

    profile = load_ftdna_csv(csv_path)
    assert profile.layout == "horizontal"
    assert profile.inferred_panel == "Y-37"
    assert profile.markers["DYS393"] == "13"
    assert profile.markers["DYS19"] == "14"
    assert profile.markers["DYS385a"] == "11"
    assert profile.markers["DYS385b"] == "14"
    assert profile.markers["DYS389I"] == "13"
    assert profile.markers["DYS389II"] == "29"
    assert profile.markers["DYS458"] == "17.2"
    assert profile.markers["Y-GATA-H4"] == "11"
    assert profile.markers["YCAIIa"] == "19"
    assert profile.markers["YCAIIb"] == "23"
    assert profile.markers["DYS442"] == "12"
    assert profile.unrecognized_columns == ("DYS508",)


@pytest.mark.parametrize(
    "cell",
    [
        "11-14",
        "11 - 14",
        "11/14",
        "11 / 14",
        "11,14",
        "11, 14",
        "11 14",
        "11;14",
        "14-11",
    ],
)
def test_parse_multicopy_separators_and_sorting(tmp_path: Path, cell: str) -> None:
    csv_path = tmp_path / "sep.csv"
    csv_path.write_text(
        f'DYS393,DYS385\n13,"{cell}"\n',
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(csv_path)
    assert (profile.markers["DYS385a"], profile.markers["DYS385b"]) == ("11", "14")
    assert not profile.multicopy_mismatches


def test_parse_repeated_and_suffixed_multicopy_headers_and_blanks(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "repeated.csv"
    csv_path.write_text(
        "DYS393,DYS385,DYS385,DYS459a,DYS459b,DYS426,DYS388,DYS439,DYS425\n"
        "13,14,11,10,9,-,N/A,?,0\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(csv_path)
    assert (profile.markers["DYS385a"], profile.markers["DYS385b"]) == ("11", "14")
    assert (profile.markers["DYS459a"], profile.markers["DYS459b"]) == ("9", "10")
    assert "DYS426" not in profile.markers
    assert "DYS388" not in profile.markers
    assert "DYS439" not in profile.markers
    assert profile.markers["DYS425"] == "0"


def test_parse_vertical_and_delimited_exports(tmp_path: Path) -> None:
    tsv_path = tmp_path / "vertical.tsv"
    tsv_path.write_text(
        "Panel\tMarker\tAllele\n"
        "Y-12\tDYS393\t13\n"
        "Y-12\tDYS385a-b\t11-14\n"
        "Y-12\tDYS389i\t13\n"
        "Y-12\tDYS389ii\t29\n"
        "Y-111\tYGATAA10\t13\n"
        "Y-111\tGGAAT-1B07\t10\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(tsv_path)
    assert profile.layout == "vertical"
    assert profile.inferred_panel == "Y-111"
    assert profile.markers["DYS393"] == "13"
    assert (profile.markers["DYS385a"], profile.markers["DYS385b"]) == ("11", "14")
    assert profile.markers["Y-GATA-A10"] == "13"
    assert profile.markers["Y-GGAAT-1B07"] == "10"

    semi_path = tmp_path / "semi.csv"
    semi_path.write_text(
        "DYS393;DYS390;DYS391\n13;24;11\n",
        encoding="utf-8",
        newline="\n",
    )
    semi = load_ftdna_csv(semi_path)
    assert semi.layout == "horizontal"
    assert (semi.markers["DYS393"], semi.markers["DYS390"], semi.markers["DYS391"]) == (
        "13",
        "24",
        "11",
    )


def test_parse_errors_for_missing_empty_multikit_and_unrecognized(
    tmp_path: Path,
) -> None:
    with pytest.raises(WGSExtractError, match="not found"):
        load_ftdna_csv(tmp_path / "missing.csv")

    empty = tmp_path / "empty.csv"
    empty.write_text("\n  \n", encoding="utf-8", newline="\n")
    with pytest.raises(WGSExtractError, match="empty"):
        load_ftdna_csv(empty)

    header_only = tmp_path / "header_only.csv"
    header_only.write_text("DYS393,DYS390\n", encoding="utf-8", newline="\n")
    with pytest.raises(WGSExtractError, match="no allele data row"):
        load_ftdna_csv(header_only)

    multi_kit = tmp_path / "multi_kit.csv"
    multi_kit.write_text(
        "Kit Number,DYS393,DYS390\nSYN1,13,24\nSYN2,12,23\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="2 data rows"):
        load_ftdna_csv(multi_kit)

    unknown = tmp_path / "unknown.csv"
    unknown.write_text("Foo,Bar\n1,2\n", encoding="utf-8", newline="\n")
    with pytest.raises(WGSExtractError, match="No recognized FTDNA Y-STR"):
        load_ftdna_csv(unknown)


def test_concordance_classification_summary_and_consistent_offsets(
    tmp_path: Path, unverified_conventions: None
) -> None:
    csv_path = tmp_path / "synthetic_kit.csv"
    # Synthetic profile covering match, off_by_N, NIST convention offset,
    # unverified convention offset, noisy stutter offset, microvariant mismatch,
    # large integer mismatch, copy-count mismatch, not_called and not_selected.
    csv_path.write_text(
        "DYS393,DYS390,DYS19,DYS391,DYS385,DYS426,DYS458,Y-GATA-H4,DYS607,DYS442,DYS531\n"
        "13,24,15,11,11-14-15,12,17,12,14,17,11\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(csv_path)

    calls = [
        _call("DYS393", "13", spanning=12, support=12),  # match
        # Noisy stutter: 3 reads at 25 and 2 reads at lab value 24 -> off_by_1, NOT consistent offset
        _call(
            "DYS390",
            "25",
            spanning=5,
            support=3,
            alleles=[{"25": 3, "24": 2}],
        ),
        _call(
            "DYS19", "22", spanning=10, support=10
        ),  # +7 -> mismatch (consistent_reads)
        _call("DYS391", status="low_support", spanning=1, support=1),  # not_called
        # DYS385 lab has 3 copies (11-14-15) -> copy-count mismatch
        _call("DYS385a", "11", spanning=16, support=8, alleles=[{"11": 8, "14": 8}]),
        _call("DYS385b", "14", spanning=16, support=8, alleles=[{"11": 8, "14": 8}]),
        _call("DYS426", "12", spanning=9, support=9),  # match
        _call("DYS388", "12", spanning=8, support=8),  # not_in_lab_panel
        _call("DYS458", "17.2", spanning=10, support=10),  # microvariant mismatch
        # Y-GATA-H4: ftdna_minus_nist=-1, ours=11 => nist=12 == lab -> nist_convention
        _call("Y-GATA-H4", "11", spanning=10, support=10),
        # DYS607: unverified convention, lab=14, ours=15, 12/12 reads -> unverified_convention
        _call("DYS607", "15", spanning=12, support=12),
        # DYS442: ftdna_minus_nist=-5, ours=12 => nist=17 == lab -> off_by_5 + nist_convention
        _call("DYS442", "12", spanning=11, support=11),
        # Note: DYS531 is in lab CSV but intentionally omitted from calls -> not_selected / not_called
    ]

    report = compare_calls(calls, profile)
    by_marker = {row.marker: row for row in report.rows}

    # FTDNA order preserved
    orders = [r.ftdna_order for r in report.rows if r.ftdna_order is not None]
    assert orders == sorted(orders)

    assert by_marker["DYS393"].concordance == "match"
    assert by_marker["DYS393"].offset == 0

    assert by_marker["DYS390"].concordance == "off_by_1"
    assert by_marker["DYS390"].offset == 1
    assert by_marker["DYS390"].consistent_offset is False

    assert by_marker["DYS19"].concordance == "mismatch"
    assert by_marker["DYS19"].offset == 7
    assert by_marker["DYS19"].consistent_offset is True

    assert by_marker["DYS391"].concordance == "not_called"
    assert by_marker["DYS391"].call_status == "low_support"

    assert by_marker["DYS385a"].concordance == "mismatch"
    assert "copy count mismatch" in by_marker["DYS385a"].note
    assert by_marker["DYS385b"].concordance == "mismatch"

    assert by_marker["DYS388"].concordance == "not_in_lab_panel"
    assert by_marker["DYS388"].lab_value is None

    assert by_marker["DYS458"].concordance == "mismatch"
    assert by_marker["DYS458"].offset is None
    assert "microvariant" in by_marker["DYS458"].note

    assert by_marker["Y-GATA-H4"].concordance == "off_by_1"
    assert by_marker["Y-GATA-H4"].offset == -1
    assert by_marker["Y-GATA-H4"].matches_nist is True
    assert by_marker["Y-GATA-H4"].consistent_offset is True

    assert by_marker["DYS607"].concordance == "off_by_1"
    assert by_marker["DYS607"].offset == 1
    assert by_marker["DYS607"].value_verified is False
    assert by_marker["DYS607"].consistent_offset is True

    assert by_marker["DYS442"].concordance == "off_by_5"
    assert by_marker["DYS442"].offset == -5
    assert by_marker["DYS442"].matches_nist is True
    assert by_marker["DYS442"].consistent_offset is True

    assert by_marker["DYS531"].concordance == "not_called"
    assert by_marker["DYS531"].call_status == "not_selected"

    s = report.summary
    assert s.lab_markers == 12  # 11 columns with DYS385 counting as 2 copies
    assert s.called_in_lab == 10
    assert s.matched == 2  # DYS393, DYS426
    assert s.off_by == 4  # DYS390, Y-GATA-H4, DYS607, DYS442
    assert s.off_by_1 == 3  # DYS390, Y-GATA-H4, DYS607
    assert s.mismatched == 4  # DYS19, DYS385a, DYS385b, DYS458
    assert s.not_called == 2  # DYS391, DYS531
    assert s.not_in_lab_panel == 1  # DYS388
    assert s.agreement_called == pytest.approx(2 / 10)
    assert s.agreement_all_lab == pytest.approx(2 / 12, abs=1e-4)

    reasons = {entry.marker: entry.reason for entry in s.consistent_offset_markers}
    assert reasons == {
        "DYS19": "consistent_reads",
        "Y-GATA-H4": "nist_convention",
        "DYS607": "unverified_convention",
        "DYS442": "nist_convention",
    }

    tsv_path = tmp_path / "out.concordance.tsv"
    json_path = tmp_path / "out.concordance.json"
    write_concordance_tsv(report, tsv_path)
    write_concordance_json(report, json_path)

    tsv_rows = list(csv.DictReader(tsv_path.open(encoding="utf-8"), delimiter="\t"))
    assert len(tsv_rows) == len(report.rows)
    dys607_tsv = next(r for r in tsv_rows if r["marker"] == "DYS607")
    assert dys607_tsv["concordance"] == "off_by_1"
    assert dys607_tsv["offset"] == "1"
    assert dys607_tsv["value_verified"] == "false"
    assert dys607_tsv["consistent_offset"] == "true"

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["summary"]["matched"] == 2
    assert payload["summary"]["called_in_lab"] == 10
    assert payload["source"] == "synthetic_kit.csv"


def test_multicopy_clean_consistent_offset_and_cohort_summary(
    tmp_path: Path, unverified_conventions: None
) -> None:
    kit1 = tmp_path / "kit1.csv"
    kit1.write_text(
        "DYS393,DYS385,DYS607\n13,11-14,14\n", encoding="utf-8", newline="\n"
    )
    kit2 = tmp_path / "kit2.csv"
    kit2.write_text(
        "DYS393,DYS385,DYS607\n14,12-15,15\n", encoding="utf-8", newline="\n"
    )

    r1 = compare_calls(
        [
            _call("DYS393", "13"),
            _call(
                "DYS385a", "12", spanning=20, support=10, alleles=[{"12": 10, "14": 10}]
            ),
            _call(
                "DYS385b", "14", spanning=20, support=10, alleles=[{"12": 10, "14": 10}]
            ),
            _call("DYS607", "15"),
        ],
        load_ftdna_csv(kit1),
    )
    r2 = compare_calls(
        [
            _call("DYS393", "14"),
            _call(
                "DYS385a", "12", spanning=20, support=10, alleles=[{"12": 10, "15": 10}]
            ),
            _call(
                "DYS385b", "15", spanning=20, support=10, alleles=[{"12": 10, "15": 10}]
            ),
            _call("DYS607", "16"),
        ],
        load_ftdna_csv(kit2),
    )

    by_m1 = {row.marker: row for row in r1.rows}
    assert by_m1["DYS385a"].concordance == "off_by_1"
    assert by_m1["DYS385a"].consistent_offset is True

    cohort = summarize_consistent_offsets([r1, r2], min_samples=2)
    assert list(cohort) == ["DYS607"]
    assert cohort["DYS607"]["offset"] == 1
    assert cohort["DYS607"]["samples"] == 2
    assert cohort["DYS607"]["value_verified"] is False


@needs_htslib
def test_y_str_cli_compare_writes_concordance_and_manifest_fields(
    tmp_path: Path,
) -> None:
    reads = (
        _spanning_reads("DYS393", 13, 4)
        + _spanning_reads("DYS390", 24, 4)
        + _spanning_reads("DYS391", 11, 3)
        + _spanning_reads("DYS19", 15, 1)  # low_support -> not_called
    )
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:248956422", "@SQ\tSN:chrY\tLN:57227415", *reads],
        tmp_path / "synthetic_sample.bam",
    )
    lab_csv = tmp_path / "synthetic_ftdna.csv"
    # DYS393 matches (13), DYS390 is off_by_1 (lab 23 vs our 24),
    # DYS19 is not_called (lab 15), DYS391 is blank -> not_in_lab_panel.
    lab_csv.write_text(
        "Kit Number,DYS393,DYS390,DYS19,DYS391\nSYN999,13,23,15,\n",
        encoding="utf-8",
        newline="\n",
    )

    cmd_result = api.lineage.y_str(
        api.YStrParams(
            input=Path(bam),
            panel="Y-12",
            build="hg38",
            compare=lab_csv,
        )
    )
    manifest = cmd_result.to_dict()
    schema = json.loads(
        (
            Path(__file__).resolve().parents[1] / "src/wgsextract_cli" / SCHEMA_RESOURCE
        ).read_text(encoding="utf-8")
    )
    jsonschema.validate(manifest, schema)

    ystr_dir = tmp_path / "WGSEv6" / "ystr"
    tsv_path = ystr_dir / "synthetic_sample.ystr.concordance.tsv"
    json_path = ystr_dir / "synthetic_sample.ystr.concordance.json"
    assert tsv_path.is_file()
    assert json_path.is_file()
    assert cmd_result.manifest is not None
    assert Path(cmd_result.manifest).is_file()

    input_roles = {item["role"] for item in manifest["inputs"]}
    output_roles = {item["role"] for item in manifest["outputs"]}
    assert "ystr_compare_csv" in input_roles
    assert {
        "ystr_table",
        "ystr_ftdna_csv",
        "ystr_concordance_tsv",
        "ystr_concordance_json",
    } <= output_roles

    metrics = manifest["metrics"]
    assert metrics["compare_lab_markers"] == 3
    assert metrics["compare_called"] == 2
    assert metrics["compare_matched"] == 1
    assert metrics["compare_off_by"] == 1
    assert metrics["compare_mismatched"] == 0
    assert metrics["compare_not_called"] == 1
    assert metrics["compare_agreement_called"] == pytest.approx(0.5)
    assert metrics["compare_agreement_all_lab"] == pytest.approx(1 / 3, abs=1e-4)
    assert metrics["compare_consistent_offsets"] == 1

    details = manifest["details"]
    assert len(details["calls"]) == len(select("Y-12"))
    comparison = details["comparison"]
    assert comparison["source"] == "synthetic_ftdna.csv"
    assert comparison["lab_panel"] == "Y-12"
    rows_by_marker = {r["marker"]: r for r in comparison["markers"]}
    assert rows_by_marker["DYS393"]["concordance"] == "match"
    assert rows_by_marker["DYS390"]["concordance"] == "off_by_1"
    assert rows_by_marker["DYS390"]["offset"] == 1
    assert rows_by_marker["DYS19"]["concordance"] == "not_called"
    assert rows_by_marker["DYS391"]["concordance"] == "not_in_lab_panel"

    # Also exercise the CLI flag directly through argparse -> handler.
    cli_out = tmp_path / "cli_out"
    run_wgsextract(
        "lineage",
        "y-str",
        "--input",
        str(bam),
        "--outdir",
        str(cli_out),
        "--panel",
        "Y-12",
        "--build",
        "hg38",
        "--compare",
        str(lab_csv),
    )
    assert (cli_out / "ystr" / "synthetic_sample.ystr.concordance.tsv").is_file()
    assert (cli_out / "ystr" / "synthetic_sample.ystr.concordance.json").is_file()


@needs_htslib
def test_y_str_cli_compare_fails_fast_on_missing_csv(tmp_path: Path) -> None:
    reads = _spanning_reads("DYS393", 13, 3) + _spanning_reads("DYS390", 24, 3)
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:248956422", "@SQ\tSN:chrY\tLN:57227415", *reads],
        tmp_path / "kit.bam",
    )
    with pytest.raises(WGSExtractError, match="not found"):
        run_wgsextract(
            "lineage",
            "y-str",
            "--input",
            str(bam),
            "--panel",
            "Y-12",
            "--compare",
            str(tmp_path / "does_not_exist.csv"),
        )
    assert not (tmp_path / "WGSEv6" / "ystr" / "kit.ystr.tsv").exists()


@needs_htslib
def test_y_str_cli_compare_rejects_output_alias_before_writing(
    tmp_path: Path,
) -> None:
    reads = _spanning_reads("DYS393", 13, 4) + _spanning_reads("DYS390", 24, 4)
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:248956422", "@SQ\tSN:chrY\tLN:57227415", *reads],
        tmp_path / "kit.bam",
    )
    outdir = tmp_path / "out"
    ystr_dir = outdir / "ystr"
    ystr_dir.mkdir(parents=True)
    ftdna_out = ystr_dir / "kit.ftdna.csv"
    original_csv = "DYS393,DYS390\n13,23\n"
    ftdna_out.write_text(original_csv, encoding="utf-8", newline="\n")
    concordance_out = ystr_dir / "kit.ystr.concordance.tsv"
    original_tsv = "Marker\tValue\nDYS393\t13\n"
    concordance_out.write_text(original_tsv, encoding="utf-8", newline="\n")

    aliases: list[Path] = [
        ftdna_out,
        ystr_dir / ".." / "ystr" / "kit.ftdna.csv",
        concordance_out,
    ]
    symlink_alias = tmp_path / "lab_link.csv"
    try:
        symlink_alias.symlink_to(ftdna_out)
    except OSError:
        pass
    else:
        aliases.append(symlink_alias)

    for alias in aliases:
        with pytest.raises(WGSExtractError, match="aliases generated output"):
            run_wgsextract(
                "lineage",
                "y-str",
                "--input",
                str(bam),
                "--outdir",
                str(outdir),
                "--panel",
                "Y-12",
                "--build",
                "hg38",
                "--compare",
                str(alias),
            )
    assert ftdna_out.read_text(encoding="utf-8") == original_csv
    assert concordance_out.read_text(encoding="utf-8") == original_tsv
    assert not (ystr_dir / "kit.ystr.tsv").exists()


def test_parse_extra_copies_c_and_d_for_two_copy_families(tmp_path: Path) -> None:
    three_copy = tmp_path / "dys385_abc.csv"
    three_copy.write_text("DYS385a,DYS385b,DYS385c\n11,14,15\n", encoding="utf-8")
    profile_3 = load_ftdna_csv(three_copy)
    assert profile_3.multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }
    report = compare_calls(
        [
            _call(
                "DYS385a", "11", spanning=16, support=8, alleles=[{"11": 8, "14": 8}]
            ),
            _call(
                "DYS385b", "14", spanning=16, support=8, alleles=[{"11": 8, "14": 8}]
            ),
        ],
        profile_3,
    )
    by_marker = {row.marker: row for row in report.rows}
    assert by_marker["DYS385a"].concordance == "mismatch"
    assert (
        "copy count mismatch (lab has 3 copies, panel has 2)"
        in by_marker["DYS385a"].note
    )
    assert by_marker["DYS385b"].concordance == "mismatch"

    four_copy = tmp_path / "dys385_abcd.csv"
    four_copy.write_text(
        "DYS385a,DYS385b,DYS385c,DYS385d\n11,14,15,16\n", encoding="utf-8"
    )
    assert load_ftdna_csv(four_copy).multicopy_mismatches == {
        "DYS385a": "11-14-15-16",
        "DYS385b": "11-14-15-16",
    }

    # Legitimate C/D copies of four-copy DYS464 remain normal; E triggers mismatch.
    dys464_ok = tmp_path / "dys464_abcd.csv"
    dys464_ok.write_text(
        "DYS464a,DYS464b,DYS464c,DYS464d\n15,15,17,17\n", encoding="utf-8"
    )
    p464 = load_ftdna_csv(dys464_ok)
    assert not p464.multicopy_mismatches
    assert [p464.markers[f"DYS464{c}"] for c in "abcd"] == ["15", "15", "17", "17"]

    dys464_extra = tmp_path / "dys464_abcde.csv"
    dys464_extra.write_text(
        "DYS464a,DYS464b,DYS464c,DYS464d,DYS464e\n15,15,17,17,18\n", encoding="utf-8"
    )
    assert load_ftdna_csv(dys464_extra).multicopy_mismatches == {
        f"DYS464{c}": "15-15-17-17-18" for c in "abcd"
    }


def test_parse_rejects_conflicting_duplicate_markers_and_aliases(
    tmp_path: Path,
) -> None:
    cases = [
        (
            "vertical_dup.csv",
            "Marker,Value\nDYS393,13\nDYS390,24\nDYS393,12\n",
            "DYS393",
        ),
        ("alias_conflict.csv", "DYS19,DYS394\n14,15\n", "DYS19"),
        ("family_conflict.csv", "DYS385,DYS385a\n11-14,12\n", "DYS385a"),
        ("vertical_fam.csv", "Marker,Value\nDYS385,11-14\nDYS385,12-15\n", "DYS385"),
    ]
    for name, body, marker in cases:
        path = tmp_path / name
        path.write_text(body, encoding="utf-8", newline="\n")
        with pytest.raises(
            WGSExtractError, match=f"Conflicting duplicate values for marker {marker}"
        ):
            load_ftdna_csv(path)

    # Identical normalized duplicates (e.g. DYS19 and alias DYS394 agreeing) are allowed.
    same = tmp_path / "alias_same.csv"
    same.write_text("DYS19,DYS394\n14,14.0\n", encoding="utf-8", newline="\n")
    assert load_ftdna_csv(same).markers["DYS19"] == "14"


def test_parse_vertical_rejects_multiple_kit_ids_and_allows_single_kit(
    tmp_path: Path,
) -> None:
    for name, body in [
        (
            "vertical_multikit.csv",
            "Kit Number,Marker,Value\nSYN1,DYS393,13\nSYN2,DYS390,24\n",
        ),
        (
            "vertical_multisample.csv",
            "Sample ID,Locus,Result\nKIT-A,DYS393,13\nKIT-B,DYS390,24\n",
        ),
    ]:
        path = tmp_path / name
        path.write_text(body, encoding="utf-8", newline="\n")
        with pytest.raises(WGSExtractError, match="2 kits"):
            load_ftdna_csv(path)

    single_kit = tmp_path / "vertical_singlekit.csv"
    single_kit.write_text(
        "Kit Number,Marker,Value\nSYN1,DYS393,13\nSYN1,DYS390,24\n,DYS391,11\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(single_kit)
    assert profile.layout == "vertical"
    assert profile.markers == {"DYS393": "13", "DYS390": "24", "DYS391": "11"}


def test_consistent_offset_requires_80pct_per_part_without_unverified_bypass(
    tmp_path: Path, unverified_conventions: None
) -> None:
    csv_path = tmp_path / "offset_thresholds.csv"
    csv_path.write_text(
        "DYS607,DYS389II,DYS552,DYS385,Y-GATA-H4\n14,28,23,11-14,12\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(csv_path)

    # Noisy unverified marker (6/10 = 60%, 0 reads at lab=14) and noisy summed markers
    # (part 1: 10/10, part 2: 60/100 -> Call.fraction == 1.0 despite part 2 at 60%).
    noisy_report = compare_calls(
        [
            _call("DYS607", "15", spanning=10, support=6, alleles=[{"15": 6, "16": 4}]),
            _call(
                "DYS389II",
                "29",
                spanning=10,
                support=10,
                alleles=[{"29": 10}, {"29": 60, "30": 40}],
            ),
            _call(
                "DYS552",
                "24",
                spanning=10,
                support=10,
                alleles=[{"24": 10}, {"24": 60, "25": 40}],
            ),
            # Multicopy exception preserved (10/20 pooled reads for each copy).
            _call(
                "DYS385a", "12", spanning=20, support=10, alleles=[{"12": 10, "14": 10}]
            ),
            _call(
                "DYS385b", "14", spanning=20, support=10, alleles=[{"12": 10, "14": 10}]
            ),
            # Separate NIST-match rule preserved even with noisy reads.
            _call(
                "Y-GATA-H4", "11", spanning=10, support=6, alleles=[{"11": 6, "12": 4}]
            ),
        ],
        profile,
    )
    noisy_by_marker = {row.marker: row for row in noisy_report.rows}
    assert noisy_by_marker["DYS607"].consistent_offset is False
    assert noisy_by_marker["DYS389II"].consistent_offset is False
    assert noisy_by_marker["DYS552"].consistent_offset is False
    assert noisy_by_marker["DYS385a"].consistent_offset is True
    assert noisy_by_marker["Y-GATA-H4"].matches_nist is True
    assert noisy_by_marker["Y-GATA-H4"].consistent_offset is True
    assert {
        entry.marker: entry.reason
        for entry in noisy_report.summary.consistent_offset_markers
    } == {"DYS385a": "consistent_reads", "Y-GATA-H4": "nist_convention"}

    # Once every part meets 80%, both verified and unverified markers qualify.
    clean_report = compare_calls(
        [
            _call("DYS607", "15", spanning=10, support=8, alleles=[{"15": 8, "16": 2}]),
            _call(
                "DYS389II",
                "29",
                spanning=10,
                support=10,
                alleles=[{"29": 10}, {"29": 80, "30": 20}],
            ),
            _call(
                "DYS552",
                "24",
                spanning=10,
                support=10,
                alleles=[{"24": 10}, {"24": 80, "25": 20}],
            ),
        ],
        profile,
    )
    assert {
        entry.marker: entry.reason
        for entry in clean_report.summary.consistent_offset_markers
    } == {
        "DYS607": "unverified_convention",
        "DYS389II": "consistent_reads",
        "DYS552": "unverified_convention",
    }
