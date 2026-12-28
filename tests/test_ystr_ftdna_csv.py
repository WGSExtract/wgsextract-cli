"""Synthetic input-robustness tests for FTDNA Y-STR CSV loading and comparison."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, sam_to_bam
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.ystr_compare import compare_calls, load_ftdna_csv
from wgsextract_cli.ydna.ystr.analysis import Call
from wgsextract_cli.ydna.ystr.panel import markers, tracts


def _marker(name: str):
    return next(m for m in markers() if m.name == name)


def _call(name: str, value: str, *, spanning: int = 10, support: int = 10) -> Call:
    return Call(
        marker=_marker(name),
        status="called",
        value=value,
        spanning=spanning,
        support=support,
        alleles=[{value: support}],
    )


def _spanning_reads(marker: str, units: int, n: int, build: str = "hg38") -> list[str]:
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


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        (
            "cp1252_umlaut.csv",
            "Kit Number,Ancestor,DYS393,DYS390\nSYN001,M\u00fcller,13,24\n".encode(
                "cp1252"
            ),
        ),
        (
            "utf16_excel.csv",
            "Kit Number\tDYS393\tDYS390\nSYN001\t13\t24\n".encode("utf-16"),
        ),
        (
            "workbook.xlsx",
            b"PK\x03\x04\x14\x00\x06\x00\x80\xffnot-a-csv",
        ),
    ],
)
def test_load_rejects_non_utf8_exports_with_clear_error(
    tmp_path: Path, filename: str, payload: bytes
) -> None:
    path = tmp_path / filename
    path.write_bytes(payload)
    with pytest.raises(WGSExtractError, match="not valid UTF-8"):
        load_ftdna_csv(path)


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("with_nul.csv", b"DYS393,DYS390\n13\x00,24\n"),
        ("utf16le_no_bom.csv", "DYS393\tDYS390\n13\t24\n".encode("utf-16-le")),
    ],
)
def test_load_rejects_nul_bytes_with_clear_error(
    tmp_path: Path, filename: str, payload: bytes
) -> None:
    path = tmp_path / filename
    path.write_bytes(payload)
    with pytest.raises(WGSExtractError, match="NUL bytes"):
        load_ftdna_csv(path)


def test_load_rejects_oversized_csv_field_with_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "oversized_field.csv"
    oversized_metadata = "x" * (csv.field_size_limit() + 1)
    path.write_text(
        f"Kit Number,Ancestor,DYS393,DYS390\nSYN001,{oversized_metadata},13,24\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(
        WGSExtractError, match="Pass a plain UTF-8 CSV/TSV export"
    ) as exc_info:
        load_ftdna_csv(path)
    assert path.name in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, csv.Error)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_load_accepts_utf8_exports_with_non_ascii_metadata(
    tmp_path: Path, encoding: str
) -> None:
    path = tmp_path / f"utf8_{encoding}.csv"
    path.write_text(
        "Kit Number,Ancestor,DYS393,DYS390\nSYN001,M\u00fcller,13,24\n",
        encoding=encoding,
        newline="\n",
    )
    profile = load_ftdna_csv(path)
    assert profile.markers == {"DYS393": "13", "DYS390": "24"}


@pytest.mark.parametrize(
    ("cell", "bad_token"),
    [
        ("14-Nov", "Nov"),
        ("11-Apr", "Apr"),
        ("Nov-14", "Nov"),
        ("11-14-Nov", "Nov"),
        ("11-foo", "foo"),
        ("abc", "abc"),
        ("11-?", "?"),
        ("11-N/A", "N/A"),
        ("04.11.2026", "04.11.2026"),
        ("11.2.3", "11.2.3"),
    ],
)
def test_load_rejects_excel_mangled_and_non_numeric_multicopy_cells(
    tmp_path: Path, cell: str, bad_token: str
) -> None:
    path = tmp_path / "mangled.csv"
    path.write_text(
        f'DYS393,DYS385\n13,"{cell}"\n',
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="DYS385") as exc_info:
        load_ftdna_csv(path)
    message = str(exc_info.value)
    assert cell in message
    assert bad_token in message
    assert "not a numeric repeat count" in message


@pytest.mark.parametrize(
    ("name", "body", "expected_marker"),
    [
        (
            "vertical_date.csv",
            "Marker,Value\nDYS393,13\nDYS385,11-Apr\n",
            "DYS385",
        ),
        (
            "repeated_family_non_numeric.csv",
            "DYS393,DYS385,DYS385\n13,14,Nov\n",
            "DYS385",
        ),
        (
            "separate_copy_non_numeric.csv",
            "DYS393,DYS385a,DYS385b\n13,14,Nov\n",
            "DYS385b",
        ),
        (
            "separate_copy_excel_date.csv",
            "DYS393,DYS385a,DYS385b\n13,11-Apr,14\n",
            "DYS385a",
        ),
        (
            "extra_copy_non_numeric.csv",
            "DYS393,DYS385a,DYS385b,DYS385c\n13,11,14,Nov\n",
            "DYS385c",
        ),
        (
            "semicolon_mangled_date.csv",
            "DYS393;DYS385\n13;14-Nov\n",
            "DYS385",
        ),
        (
            "semicolon_malformed_decimal.csv",
            "DYS393;DYS385\n13;11-14,2,3\n",
            "DYS385",
        ),
    ],
)
def test_load_rejects_non_numeric_multicopy_across_layouts(
    tmp_path: Path, name: str, body: str, expected_marker: str
) -> None:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8", newline="\n")
    with pytest.raises(WGSExtractError, match=expected_marker) as exc_info:
        load_ftdna_csv(path)
    assert "not a numeric repeat count" in str(exc_info.value)


def test_load_ignores_whole_cell_blanks_on_multicopy_markers(tmp_path: Path) -> None:
    path = tmp_path / "blank_multicopy.csv"
    path.write_text(
        "DYS393,DYS385,DYS459,YCAII,CDY\n13,-,N/A,?,---\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(path)
    assert profile.markers == {"DYS393": "13"}


def test_extra_copy_without_expected_family_members_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "extra.csv"
    path.write_text("DYS393,DYS385c\n13,15\n", encoding="utf-8")
    profile = load_ftdna_csv(path)
    assert profile.multicopy_mismatches == {"DYS385a": "15", "DYS385b": "15"}


def test_semicolon_csv_normalizes_european_decimal_commas(tmp_path: Path) -> None:
    horizontal = tmp_path / "eu_horizontal.csv"
    horizontal.write_text(
        "DYS393;DYS458;DYS385;DYS459;YCAII\n13,0;17,2;11-14,2;9, 10;19,23\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(horizontal)
    assert profile.markers["DYS393"] == "13"
    assert profile.markers["DYS458"] == "17.2"
    assert (profile.markers["DYS385a"], profile.markers["DYS385b"]) == ("11", "14.2")
    assert (profile.markers["DYS459a"], profile.markers["DYS459b"]) == ("9", "10")
    assert (profile.markers["YCAIIa"], profile.markers["YCAIIb"]) == ("19", "23")

    report = compare_calls(
        [
            _call("DYS393", "13"),
            _call("DYS458", "17.2"),
            _call("DYS385a", "11"),
            _call("DYS385b", "14.2"),
        ],
        profile,
    )
    by_marker = {row.marker: row for row in report.rows}
    assert by_marker["DYS393"].concordance == "match"
    assert by_marker["DYS458"].concordance == "match"
    assert by_marker["DYS385a"].concordance == "match"
    assert by_marker["DYS385b"].concordance == "match"

    vertical = tmp_path / "eu_vertical.csv"
    vertical.write_text(
        "Marker;Value\nDYS393;13,0\nDYS458;17,2\nDYS385;11-14,2\n",
        encoding="utf-8",
        newline="\n",
    )
    v_profile = load_ftdna_csv(vertical)
    assert v_profile.layout == "vertical"
    assert v_profile.markers["DYS393"] == "13"
    assert v_profile.markers["DYS458"] == "17.2"
    assert (v_profile.markers["DYS385a"], v_profile.markers["DYS385b"]) == (
        "11",
        "14.2",
    )


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("11 ,14", ("11", "14")),
        ("11 , 14", ("11", "14")),
        ("11, 14", ("11", "14")),
        ("11,2 ,14,2", ("11.2", "14.2")),
        ("11,2 , 14,2", ("11.2", "14.2")),
        ("11,2, 14,2", ("11.2", "14.2")),
    ],
)
def test_semicolon_csv_treats_non_digit_flanked_commas_as_copy_separators(
    tmp_path: Path, cell: str, expected: tuple[str, str]
) -> None:
    path = tmp_path / "eu_spaced_comma.csv"
    path.write_text(f"DYS393;DYS385\n13;{cell}\n", encoding="utf-8", newline="\n")
    profile = load_ftdna_csv(path)
    assert (profile.markers["DYS385a"], profile.markers["DYS385b"]) == expected
    assert not profile.multicopy_mismatches


def test_semicolon_csv_parses_decimal_commas_in_repeated_and_extra_copy_columns(
    tmp_path: Path,
) -> None:
    repeated = tmp_path / "eu_repeated.csv"
    repeated.write_text(
        "DYS393;DYS385;DYS385\n13;11,2;14,2\n",
        encoding="utf-8",
        newline="\n",
    )
    rep_profile = load_ftdna_csv(repeated)
    assert (rep_profile.markers["DYS385a"], rep_profile.markers["DYS385b"]) == (
        "11.2",
        "14.2",
    )
    assert not rep_profile.multicopy_mismatches

    vertical_repeated = tmp_path / "eu_vertical_repeated.csv"
    vertical_repeated.write_text(
        "Marker;Value\nDYS393;13\nDYS385;11,2\nDYS385;14,2\n",
        encoding="utf-8",
        newline="\n",
    )
    v_rep = load_ftdna_csv(vertical_repeated)
    assert (v_rep.markers["DYS385a"], v_rep.markers["DYS385b"]) == ("11.2", "14.2")
    assert not v_rep.multicopy_mismatches

    homozygous = tmp_path / "eu_repeated_equal.csv"
    homozygous.write_text(
        "DYS393;DYS385;DYS385\n13;14,2;14,2\n",
        encoding="utf-8",
        newline="\n",
    )
    hom_profile = load_ftdna_csv(homozygous)
    assert (hom_profile.markers["DYS385a"], hom_profile.markers["DYS385b"]) == (
        "14.2",
        "14.2",
    )
    assert not hom_profile.multicopy_mismatches

    partial_repeated = tmp_path / "eu_repeated_partial.csv"
    partial_repeated.write_text(
        "DYS393;DYS385;DYS385\n13;11,2;-\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(partial_repeated).multicopy_mismatches == {
        "DYS385a": "11.2",
        "DYS385b": "11.2",
    }

    duplicate_combined = tmp_path / "eu_dup_combined.csv"
    duplicate_combined.write_text(
        "DYS393;DYS385;DYS385\n13;11-14,2;11-14,2\n",
        encoding="utf-8",
        newline="\n",
    )
    dup_profile = load_ftdna_csv(duplicate_combined)
    assert (dup_profile.markers["DYS385a"], dup_profile.markers["DYS385b"]) == (
        "11",
        "14.2",
    )

    conflict_combined = tmp_path / "eu_conflict_combined.csv"
    conflict_combined.write_text(
        "DYS393;DYS385;DYS385\n13;11-14,2;12-15,2\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="Conflicting duplicate values"):
        load_ftdna_csv(conflict_combined)

    extra_copy = tmp_path / "eu_extra_copy.csv"
    extra_copy.write_text(
        "DYS393;DYS385a;DYS385b;DYS385c\n13;11,2;14,2;15,2\n",
        encoding="utf-8",
        newline="\n",
    )
    extra_profile = load_ftdna_csv(extra_copy)
    assert extra_profile.multicopy_mismatches == {
        "DYS385a": "11.2-14.2-15.2",
        "DYS385b": "11.2-14.2-15.2",
    }
    report = compare_calls(
        [_call("DYS385a", "11.2"), _call("DYS385b", "14.2")],
        extra_profile,
    )
    by_marker = {row.marker: row for row in report.rows}
    assert (
        "copy count mismatch (lab has 3 copies, panel has 2)"
        in by_marker["DYS385a"].note
    )

    combined_plus_extra = tmp_path / "eu_combined_plus_extra.csv"
    combined_plus_extra.write_text(
        "DYS393;DYS385;DYS385c\n13;11,14;15,2\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(combined_plus_extra).multicopy_mismatches == {
        "DYS385a": "11-14-15.2",
        "DYS385b": "11-14-15.2",
    }


def test_comma_csv_does_not_treat_commas_as_decimals_in_repeated_or_extra_columns(
    tmp_path: Path,
) -> None:
    extra_copy = tmp_path / "comma_extra_copy.csv"
    extra_copy.write_text(
        'DYS393,DYS385a,DYS385b,DYS385c\n13,11,14,"15,2"\n',
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="DYS385c"):
        load_ftdna_csv(extra_copy)

    repeated = tmp_path / "comma_repeated.csv"
    repeated.write_text(
        'DYS393,DYS385,DYS385\n13,"11,2","14,2"\n',
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="Conflicting duplicate values"):
        load_ftdna_csv(repeated)


def test_semicolon_csv_disambiguates_commas_for_repeated_headers_and_mixed_spacing(
    tmp_path: Path,
) -> None:
    repeated_pairs = tmp_path / "eu_repeated_pairs.csv"
    repeated_pairs.write_text(
        "DYS393;DYS385;DYS385\n13;11,14;11,14\n",
        encoding="utf-8",
        newline="\n",
    )
    rep_profile = load_ftdna_csv(repeated_pairs)
    assert (rep_profile.markers["DYS385a"], rep_profile.markers["DYS385b"]) == (
        "11",
        "14",
    )
    assert not rep_profile.multicopy_mismatches

    repeated_conflict = tmp_path / "eu_repeated_pairs_conflict.csv"
    repeated_conflict.write_text(
        "DYS393;DYS385;DYS385\n13;11,14;12,15\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="Conflicting duplicate values"):
        load_ftdna_csv(repeated_conflict)

    for cell in (
        "15,15, 17,17",
        "15,15,17, 17",
        "15,15,17,17",
        "15-15, 17/17",
    ):
        dys464 = tmp_path / "eu_dys464_mixed.csv"
        dys464.write_text(
            f"DYS393;DYS464\n13;{cell}\n",
            encoding="utf-8",
            newline="\n",
        )
        p464 = load_ftdna_csv(dys464)
        assert (
            p464.markers["DYS464a"],
            p464.markers["DYS464b"],
            p464.markers["DYS464c"],
            p464.markers["DYS464d"],
        ) == ("15", "15", "17", "17")
        assert not p464.multicopy_mismatches

    dys464_micro = tmp_path / "eu_dys464_micro.csv"
    dys464_micro.write_text(
        "DYS393;DYS464\n13;15,2, 15, 17, 17\n",
        encoding="utf-8",
        newline="\n",
    )
    p464_micro = load_ftdna_csv(dys464_micro)
    assert (
        p464_micro.markers["DYS464a"],
        p464_micro.markers["DYS464b"],
        p464_micro.markers["DYS464c"],
        p464_micro.markers["DYS464d"],
    ) == ("15", "15.2", "17", "17")

    for cell, expected in (
        ("8,9", ("8", "9")),
        ("8, 9", ("8", "9")),
        ("9,9", ("9", "9")),
        ("9, 9", ("9", "9")),
    ):
        dys459 = tmp_path / "eu_dys459_period.csv"
        dys459.write_text(
            f"DYS393;DYS459\n13;{cell}\n",
            encoding="utf-8",
            newline="\n",
        )
        p459 = load_ftdna_csv(dys459)
        assert (p459.markers["DYS459a"], p459.markers["DYS459b"]) == expected
        assert not p459.multicopy_mismatches


@pytest.mark.parametrize(
    ("header", "cell", "expected_marker"),
    [
        ("DYS385", "11, 2", "DYS385"),
        ("DYS385", "11 ,2", "DYS385"),
        ("DYS385", "11 , 2", "DYS385"),
        ("DYS385", "11, 0", "DYS385"),
        ("DYS385", "11, 2, 14", "DYS385"),
        ("DYS385", "11,14, 2", "DYS385"),
        ("DYS385", "11,2, 3", "DYS385"),
        ("DYS385", "11-14, 2", "DYS385"),
        ("DYS464", "15,15,17, 2", "DYS464"),
    ],
)
def test_semicolon_csv_rejects_spacing_dependent_ambiguous_commas(
    tmp_path: Path, header: str, cell: str, expected_marker: str
) -> None:
    path = tmp_path / "eu_ambiguous.csv"
    path.write_text(
        f"DYS393;{header}\n13;{cell}\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="ambiguous value") as exc_info:
        load_ftdna_csv(path)
    assert expected_marker in str(exc_info.value)


@pytest.mark.parametrize(
    ("body", "expected_marker"),
    [
        ("DYS393;DYS385a;DYS385b\n13;11,14;14\n", "DYS385a"),
        ("DYS393;DYS385a;DYS385b\n13;11,5;14\n", "DYS385a"),
        ("DYS393;DYS385a;DYS385b;DYS385c\n13;11;14;15,14\n", "DYS385c"),
    ],
)
def test_semicolon_csv_rejects_invalid_decimal_comma_in_scalar_copy_columns(
    tmp_path: Path, body: str, expected_marker: str
) -> None:
    path = tmp_path / "eu_bad_scalar.csv"
    path.write_text(body, encoding="utf-8", newline="\n")
    with pytest.raises(WGSExtractError, match=expected_marker) as exc_info:
        load_ftdna_csv(path)
    assert "not a numeric repeat count" in str(exc_info.value)


def test_extra_copy_columns_dedupe_identical_and_reject_conflicts_by_copy_letter(
    tmp_path: Path,
) -> None:
    repeated_same = tmp_path / "dup_extra_same.csv"
    repeated_same.write_text(
        "DYS393;DYS385a;DYS385b;DYS385c;DYS385c\n13;11;14;15;15\n",
        encoding="utf-8",
        newline="\n",
    )
    same_profile = load_ftdna_csv(repeated_same)
    assert same_profile.multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }
    report = compare_calls(
        [_call("DYS385a", "11"), _call("DYS385b", "14")],
        same_profile,
    )
    by_marker = {row.marker: row for row in report.rows}
    assert (
        "copy count mismatch (lab has 3 copies, panel has 2)"
        in by_marker["DYS385a"].note
    )

    repeated_alias = tmp_path / "dup_extra_alias.csv"
    repeated_alias.write_text(
        "DYS393;DYS385a;DYS385b;DYS385c;DYS385-C\n13;11;14;15,0;15\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(repeated_alias).multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }

    vertical_same = tmp_path / "dup_extra_vertical.csv"
    vertical_same.write_text(
        "Marker;Value\nDYS385a;11\nDYS385b;14\nDYS385c;15\nDYS385c;15\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(vertical_same).multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }

    distinct_equal = tmp_path / "distinct_extra_equal.csv"
    distinct_equal.write_text(
        "DYS393;DYS385a;DYS385b;DYS385c;DYS385d\n13;11;14;15;15\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(distinct_equal).multicopy_mismatches == {
        "DYS385a": "11-14-15-15",
        "DYS385b": "11-14-15-15",
    }

    repeated_conflict = tmp_path / "dup_extra_conflict.csv"
    repeated_conflict.write_text(
        "DYS393;DYS385a;DYS385b;DYS385c;DYS385c\n13;11;14;15;16\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="Conflicting duplicate values") as exc:
        load_ftdna_csv(repeated_conflict)
    assert "DYS385c" in str(exc.value)

    vertical_conflict = tmp_path / "dup_extra_vertical_conflict.csv"
    vertical_conflict.write_text(
        "Marker;Value\nDYS385a;11\nDYS385b;14\nDYS385c;15\nDYS385c;16\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(WGSExtractError, match="Conflicting duplicate values") as v_exc:
        load_ftdna_csv(vertical_conflict)
    assert "DYS385c" in str(v_exc.value)


def test_combined_family_and_per_copy_conflict_check_runs_before_extra_copies(
    tmp_path: Path,
) -> None:
    agreeing = tmp_path / "combined_per_copy_extra.csv"
    agreeing.write_text(
        "DYS393,DYS385,DYS385a,DYS385b,DYS385c\n13,11-14,11,14,15\n",
        encoding="utf-8",
        newline="\n",
    )
    profile = load_ftdna_csv(agreeing)
    assert profile.multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }
    report = compare_calls(
        [_call("DYS385a", "11"), _call("DYS385b", "14")],
        profile,
    )
    by_marker = {row.marker: row for row in report.rows}
    assert (
        "copy count mismatch (lab has 3 copies, panel has 2)"
        in by_marker["DYS385a"].note
    )

    semicolon_micro = tmp_path / "eu_combined_per_copy_extra.csv"
    semicolon_micro.write_text(
        "DYS393;DYS385;DYS385a;DYS385b;DYS385c\n13;11,2-14,2;11,2;14,2;15,2\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(semicolon_micro).multicopy_mismatches == {
        "DYS385a": "11.2-14.2-15.2",
        "DYS385b": "11.2-14.2-15.2",
    }

    partial_agreeing = tmp_path / "partial_combined_extra.csv"
    partial_agreeing.write_text(
        "DYS393,DYS385,DYS385a,DYS385c\n13,11-14,11,15\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(partial_agreeing).multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }

    combined_includes_extra = tmp_path / "combined_three_plus_extra.csv"
    combined_includes_extra.write_text(
        "DYS393,DYS385,DYS385a,DYS385b,DYS385c\n13,11-14-15,11,14,15\n",
        encoding="utf-8",
        newline="\n",
    )
    assert load_ftdna_csv(combined_includes_extra).multicopy_mismatches == {
        "DYS385a": "11-14-15",
        "DYS385b": "11-14-15",
    }

    for name, body, expected_marker in (
        (
            "conflict_full_plus_extra.csv",
            "DYS393,DYS385,DYS385a,DYS385b,DYS385c\n13,11-14,12,14,15\n",
            "DYS385",
        ),
        (
            "conflict_partial_plus_extra.csv",
            "DYS393,DYS385,DYS385a,DYS385c\n13,11-14,12,15\n",
            "DYS385a",
        ),
        (
            "conflict_three_plus_extra.csv",
            "DYS393,DYS385,DYS385a,DYS385b,DYS385c\n13,11-14-16,11,14,15\n",
            "DYS385",
        ),
    ):
        conflict_path = tmp_path / name
        conflict_path.write_text(body, encoding="utf-8", newline="\n")
        with pytest.raises(
            WGSExtractError, match="Conflicting duplicate values"
        ) as exc:
            load_ftdna_csv(conflict_path)
        assert expected_marker in str(exc.value)


def test_single_copy_non_numeric_lab_allele_reports_mismatch_without_offset(
    tmp_path: Path,
) -> None:
    path = tmp_path / "single_null.csv"
    path.write_text("DYS393,DYS425\n13,null\n", encoding="utf-8", newline="\n")
    profile = load_ftdna_csv(path)
    report = compare_calls(
        [_call("DYS393", "13"), _call("DYS425", "12")],
        profile,
    )
    by_marker = {row.marker: row for row in report.rows}
    assert by_marker["DYS425"].concordance == "mismatch"
    assert by_marker["DYS425"].offset is None
    assert by_marker["DYS425"].consistent_offset is False
    assert "unparseable lab allele" in by_marker["DYS425"].note


@needs_htslib
def test_cli_compare_rejects_non_utf8_and_excel_date_without_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from wgsextract_cli.main import main

    reads = _spanning_reads("DYS393", 13, 3) + _spanning_reads("DYS390", 24, 3)
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:248956422", "@SQ\tSN:chrY\tLN:57227415", *reads],
        tmp_path / "kit.bam",
    )
    outdir = tmp_path / "out"

    cp1252_csv = tmp_path / "cp1252.csv"
    cp1252_csv.write_bytes(
        "Kit Number,Ancestor,DYS393,DYS390\nSYN001,M\u00fcller,13,24\n".encode("cp1252")
    )
    with pytest.raises(WGSExtractError, match="not valid UTF-8"):
        run_wgsextract(
            "lineage",
            "y-str",
            "--input",
            str(bam),
            "--outdir",
            str(outdir),
            "--panel",
            "Y-12",
            "--compare",
            str(cp1252_csv),
        )
    with pytest.raises(SystemExit) as exc_utf8:
        main(
            [
                "lineage",
                "y-str",
                "--input",
                str(bam),
                "--outdir",
                str(outdir),
                "--panel",
                "Y-12",
                "--compare",
                str(cp1252_csv),
            ]
        )
    assert exc_utf8.value.code == 1
    captured_utf8 = capsys.readouterr()
    combined_utf8 = captured_utf8.out + captured_utf8.err
    assert "not valid UTF-8" in combined_utf8
    assert "Traceback" not in combined_utf8

    mangled_csv = tmp_path / "excel_date.csv"
    mangled_csv.write_text(
        "DYS393,DYS385\n13,11-Apr\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(SystemExit) as exc_date:
        main(
            [
                "lineage",
                "y-str",
                "--input",
                str(bam),
                "--outdir",
                str(outdir),
                "--panel",
                "Y-12",
                "--compare",
                str(mangled_csv),
            ]
        )
    assert exc_date.value.code == 1
    captured_date = capsys.readouterr()
    combined_date = captured_date.out + captured_date.err
    assert "11-Apr" in combined_date
    assert "DYS385" in combined_date
    assert "Traceback" not in combined_date
    assert not (outdir / "ystr" / "kit.ystr.tsv").exists()
