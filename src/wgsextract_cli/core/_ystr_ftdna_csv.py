"""Parse local FamilyTreeDNA Y-STR CSV exports (Y-12 through Y-111)."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.ydna.ystr.analysis import family
from wgsextract_cli.ydna.ystr.panel import FTDNA_PANELS, Marker, markers

_BLANK_CELLS = frozenset({"", "-", "--", "n/a", "na", ".", "?", "none"})
_METADATA_HEADERS = frozenset(
    {
        "",
        "KITNUMBER",
        "KIT",
        "KITNO",
        "KITID",
        "NAME",
        "FULLNAME",
        "SURNAME",
        "LASTNAME",
        "FIRSTNAME",
        "SAMPLE",
        "SAMPLEID",
        "SAMPLENAME",
        "PATERNALANCESTOR",
        "PATERNALANCESTORNAME",
        "MOSTDISTANTANCESTOR",
        "ANCESTOR",
        "COUNTRY",
        "ORIGIN",
        "HAPLOGROUP",
        "TERMINALSNP",
        "SUBCLADE",
        "GROUP",
        "SUBGROUP",
        "PROJECT",
        "PANEL",
        "MARKER",
        "LOCUS",
        "STR",
        "NOTES",
        "COMMENTS",
        "DATE",
        "EMAIL",
        "ID",
    }
)
_VERTICAL_EXPLICIT_MARKER_HEADERS = frozenset({"MARKER", "LOCUS", "STR", "YSTR"})
_VERTICAL_MARKER_HEADERS = _VERTICAL_EXPLICIT_MARKER_HEADERS | {"NAME"}
_VERTICAL_VALUE_HEADERS = frozenset(
    {"VALUE", "ALLELE", "ALLELES", "RESULT", "RESULTS", "REPEATS", "COUNT", "CALL"}
)
_VERTICAL_KIT_HEADERS = frozenset(
    {
        "KITNUMBER",
        "KIT",
        "KITNO",
        "KITID",
        "SAMPLE",
        "SAMPLEID",
        "SAMPLENAME",
        "ID",
    }
)

_ALLELE_RE = re.compile(r"^(\d+)(?:\.(\d+))?$")
_DECIMAL_COMMA_RE = re.compile(r"^(\d+),(\d+)$")
_MULTICOPY_SPLIT_RE = re.compile(r"[\s,;/\-]+")
_MULTICOPY_DECIMAL_COMMA_SPLIT_RE = re.compile(r"[\s;/\-]+|(?<!\d),|,(?!\d)")
_NORM_STRIP_RE = re.compile(r"[\s_\-/,&]+")


@dataclass(frozen=True)
class FtdnaProfile:
    """Parsed markers from a single-kit FamilyTreeDNA Y-STR export."""

    source: Path
    layout: Literal["horizontal", "vertical"]
    markers: dict[str, str]
    multicopy_mismatches: dict[str, str]
    inferred_panel: str | None
    unrecognized_columns: tuple[str, ...]


@dataclass(frozen=True)
class _MarkerLookup:
    single: dict[str, str]
    family_members: dict[str, tuple[str, ...]]
    family_aliases: dict[str, str]
    extra_family_copies: dict[str, str]
    by_name: dict[str, Marker]


def _norm_token(text: str) -> str:
    return _NORM_STRIP_RE.sub("", text.strip().rstrip("*†‡").upper())


@cache
def _lookup() -> _MarkerLookup:
    by_name: dict[str, Marker] = {}
    families_raw: dict[str, list[str]] = defaultdict(list)
    for m in markers():
        by_name[m.name] = m
        families_raw[family(m)].append(m.name)

    single: dict[str, str] = {}
    family_members: dict[str, tuple[str, ...]] = {}
    family_aliases: dict[str, str] = {}
    extra_family_copies: dict[str, str] = {}

    for fam, names in families_raw.items():
        if len(names) > 1:
            ordered = tuple(names)
            family_members[fam] = ordered
            fam_norm = _norm_token(fam)
            family_aliases[fam_norm] = fam
            letters = "".join(n[-1].upper() for n in ordered)
            family_aliases[f"{fam_norm}{letters}"] = fam
            if len(ordered) > 2:
                family_aliases[f"{fam_norm}{letters[0]}{letters[-1]}"] = fam
            for idx, name in enumerate(ordered, start=1):
                single[_norm_token(name)] = name
                single[f"{fam_norm}{idx}"] = name
            for suffix in "CDEFGH":
                candidate = f"{fam_norm}{suffix}"
                if candidate not in single:
                    extra_family_copies[candidate] = fam
        else:
            single[_norm_token(names[0])] = names[0]

    extra_single = {
        "DYS394": "DYS19",
        "DYS3891": "DYS389I",
        "DYS3892": "DYS389II",
        "GATAH4": "Y-GATA-H4",
        "YGATAH4": "Y-GATA-H4",
        "GATAA10": "Y-GATA-A10",
        "YGATAA10": "Y-GATA-A10",
        "GGAAT1B07": "Y-GGAAT-1B07",
        "YGGAAT1B07": "Y-GGAAT-1B07",
        "1B07": "Y-GGAAT-1B07",
        "GATAC4": "DYS635",
        "YGATAC4": "DYS635",
        "DYS406S1": "DYF406S1",
        "DYF387S1AB": "DYF387S1",
        "DYS387S1": "DYF387S1",
        "YCA2A": "YCAIIa",
        "YCA2B": "YCAIIb",
        "DYS395S1A": "DYF395S1a",
        "DYS395S1B": "DYF395S1b",
    }
    for alias, canonical in extra_single.items():
        if canonical in by_name:
            single[alias] = canonical

    extra_families = {
        "YCA2": "YCAII",
        "YCA2AB": "YCAII",
        "DYS395S1": "DYF395S1",
        "DYS395S1AB": "DYF395S1",
    }
    for alias, fam in extra_families.items():
        if fam in family_members:
            family_aliases[alias] = fam

    return _MarkerLookup(
        single=single,
        family_members=family_members,
        family_aliases=family_aliases,
        extra_family_copies=extra_family_copies,
        by_name=by_name,
    )


def family_copy_count(marker: Marker) -> int:
    """Expected copy count for ``marker``'s multicopy family."""
    return len(_lookup().family_members.get(family(marker), ()))


def _is_blank(raw: str) -> bool:
    return raw.strip().lower() in _BLANK_CELLS


def normalize_allele(raw: str, *, decimal_comma: bool = False) -> str:
    """Normalize an allele token (e.g. Excel ``13.0`` -> ``13``; keep ``17.2``).

    When ``decimal_comma`` is true (for ``;``-delimited European CSV exports),
    comma decimals such as ``17,2`` or ``13,0`` are normalized to ISFG dot
    notation.
    """
    token = raw.strip()
    if decimal_comma and _DECIMAL_COMMA_RE.match(token):
        token = token.replace(",", ".", 1)
    match = _ALLELE_RE.match(token)
    if not match:
        return token
    units_str = str(int(match.group(1)))
    frac = match.group(2)
    return units_str if frac is None or int(frac) == 0 else f"{units_str}.{int(frac)}"


def parse_allele(value: str) -> tuple[int, int] | None:
    """Parse an ISFG repeat count into ``(units, remainder_bp)``."""
    match = _ALLELE_RE.match(value.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def _allele_sort_key(value: str) -> tuple[int, int, int, str]:
    parsed = parse_allele(value)
    return (0, parsed[0], parsed[1], value) if parsed is not None else (1, 0, 0, value)


def _invalid_multicopy_error(
    marker: str, raw: str, token: str, source: Path
) -> WGSExtractError:
    return WGSExtractError(
        f"Invalid multi-copy allele {raw!r} for marker {marker} in "
        f"{source.name}: {token!r} is not a numeric repeat count "
        "(spreadsheets such as Excel can turn repeat pairs like '11-14' or "
        "'4-11' into dates like '14-Nov' or '11-Apr'). Export a fresh CSV "
        "without saving it in a spreadsheet, or fix the cell."
    )


def _parse_scalar_multicopy_allele(
    raw: str,
    *,
    marker: str,
    source: Path,
    decimal_comma: bool = False,
) -> str:
    normalized = normalize_allele(raw, decimal_comma=decimal_comma)
    if parse_allele(normalized) is None:
        text = raw.strip()
        raise _invalid_multicopy_error(marker, text, text, source)
    return normalized


def _split_multicopy_alleles(
    raw: str,
    *,
    marker: str,
    source: Path,
    decimal_comma: bool = False,
    allow_bare_comma_split: bool = True,
) -> list[str]:
    text = raw.strip()
    if decimal_comma and (
        not allow_bare_comma_split or _MULTICOPY_DECIMAL_COMMA_SPLIT_RE.search(text)
    ):
        raw_tokens = [
            part for part in _MULTICOPY_DECIMAL_COMMA_SPLIT_RE.split(text) if part
        ]
    else:
        raw_tokens = [part for part in _MULTICOPY_SPLIT_RE.split(text) if part]
    alleles: list[str] = []
    for token in raw_tokens:
        normalized = normalize_allele(token, decimal_comma=decimal_comma)
        if parse_allele(normalized) is None:
            raise _invalid_multicopy_error(marker, text, token, source)
        alleles.append(normalized)
    return alleles


def _classify_header(header: str) -> tuple[str, str] | None:
    lut = _lookup()
    norm = _norm_token(header)
    if not norm:
        return None
    if norm in lut.single:
        return ("single", lut.single[norm])
    if norm in lut.family_aliases:
        return ("family", lut.family_aliases[norm])
    if norm in lut.extra_family_copies:
        return ("extra_copy", lut.extra_family_copies[norm])
    return None


def _read_rows(text: str) -> tuple[list[list[str]], str]:
    """Parse CSV/TSV/semicolon text by choosing the delimiter with the most markers."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return [], ","
    sample = lines[:20]
    best_delim, best_score = ",", (-1, -1)
    for delim in (",", "\t", ";"):
        parsed = list(csv.reader(sample, delimiter=delim))
        recognized = sum(
            1
            for row in parsed[:5]
            for cell in row
            if _classify_header(cell) is not None
        )
        score = (recognized, max((len(row) for row in parsed), default=0))
        if score > best_score:
            best_score, best_delim = score, delim
    rows = [
        [cell.strip() for cell in row]
        for row in csv.reader(text.splitlines(), delimiter=best_delim)
    ]
    return [row for row in rows if any(cell != "" for cell in row)], best_delim


def _infer_lab_panel(marker_names: Sequence[str]) -> str | None:
    by_name = _lookup().by_name
    rank = {panel: i for i, panel in enumerate(FTDNA_PANELS)}
    highest = max(
        (
            rank[m.ftdna_panel]
            for name in marker_names
            if (m := by_name.get(name)) and m.ftdna_panel in rank
        ),
        default=-1,
    )
    return FTDNA_PANELS[highest] if highest >= 0 else None


def _merge_family_cells(
    fam: str, cells: Sequence[list[str]], source: Path
) -> list[str]:
    if all(len(group) == 1 for group in cells):
        return [allele for group in cells for allele in group]
    canonical = sorted(cells[0], key=_allele_sort_key)
    canonical_key = [allele.lower() for allele in canonical]
    for group in cells[1:]:
        candidate = sorted(group, key=_allele_sort_key)
        if [allele.lower() for allele in candidate] != canonical_key:
            raise WGSExtractError(
                f"Conflicting duplicate values for marker {fam} in "
                f"{source.name}: {'-'.join(canonical)!r} vs {'-'.join(candidate)!r}."
            )
    return canonical


def _finalize_pairs(
    pairs: Sequence[tuple[str, str]],
    *,
    source: Path,
    layout: Literal["horizontal", "vertical"],
    decimal_comma: bool = False,
) -> FtdnaProfile:
    lut = _lookup()
    family_member_names = {
        n for members in lut.family_members.values() for n in members
    }
    single_values: dict[str, str] = {}
    family_entry_counts: dict[str, int] = defaultdict(int)
    raw_family_cells: dict[str, list[str]] = defaultdict(list)
    family_cells: dict[str, list[list[str]]] = defaultdict(list)
    extra_copy_cells: dict[str, list[str]] = defaultdict(list)
    unrecognized: list[str] = []
    seen_unrecognized: set[str] = set()

    for header, raw_value in pairs:
        kind_target = _classify_header(header)
        if kind_target is None:
            key = header.strip()
            if (
                _norm_token(key) not in _METADATA_HEADERS
                and key
                and key not in seen_unrecognized
            ):
                seen_unrecognized.add(key)
                unrecognized.append(key)
            continue
        kind, target = kind_target
        if kind == "family":
            family_entry_counts[target] += 1
        if _is_blank(raw_value):
            continue
        if kind == "single":
            if target in family_member_names:
                normalized = _parse_scalar_multicopy_allele(
                    raw_value,
                    marker=target,
                    source=source,
                    decimal_comma=decimal_comma,
                )
            else:
                normalized = normalize_allele(raw_value, decimal_comma=decimal_comma)
            existing = single_values.get(target)
            if existing is not None and existing.lower() != normalized.lower():
                raise WGSExtractError(
                    f"Conflicting duplicate values for marker {target} in "
                    f"{source.name}: {existing!r} vs {normalized!r}."
                )
            single_values[target] = normalized
        elif kind == "family":
            raw_family_cells[target].append(raw_value)
        else:
            extra_copy_cells[target].append(
                _parse_scalar_multicopy_allele(
                    raw_value,
                    marker=header.strip() or target,
                    source=source,
                    decimal_comma=decimal_comma,
                )
            )

    for fam, raw_cells in raw_family_cells.items():
        allow_bare_comma_split = family_entry_counts[fam] == 1
        for raw_value in raw_cells:
            parts = _split_multicopy_alleles(
                raw_value,
                marker=fam,
                source=source,
                decimal_comma=decimal_comma,
                allow_bare_comma_split=allow_bare_comma_split,
            )
            if parts:
                family_cells[fam].append(parts)

    resolved: dict[str, str] = {}
    mismatches: dict[str, str] = {}

    for fam, members in lut.family_members.items():
        present = [
            (name, single_values[name]) for name in members if name in single_values
        ]
        if fam in family_cells:
            alleles = sorted(
                _merge_family_cells(fam, family_cells[fam], source)
                + extra_copy_cells.get(fam, []),
                key=_allele_sort_key,
            )
            if len(alleles) == len(members):
                for name, allele in zip(members, alleles, strict=True):
                    resolved[name] = allele
                if present:
                    if len(present) == len(members):
                        single_sorted = sorted(
                            (v for _, v in present), key=_allele_sort_key
                        )
                        if [v.lower() for v in single_sorted] != [
                            v.lower() for v in alleles
                        ]:
                            raise WGSExtractError(
                                f"Conflicting duplicate values for marker {fam} in "
                                f"{source.name}: {'-'.join(alleles)!r} vs "
                                f"{'-'.join(single_sorted)!r}."
                            )
                    else:
                        for name, value in present:
                            if value.lower() != resolved[name].lower():
                                raise WGSExtractError(
                                    f"Conflicting duplicate values for marker {name} "
                                    f"in {source.name}: {resolved[name]!r} vs {value!r}."
                                )
            elif alleles:
                joined = "-".join(alleles)
                if present:
                    single_joined = "-".join(
                        sorted((v for _, v in present), key=_allele_sort_key)
                    )
                    if single_joined.lower() != joined.lower():
                        raise WGSExtractError(
                            f"Conflicting duplicate values for marker {fam} in "
                            f"{source.name}: {joined!r} vs {single_joined!r}."
                        )
                for name in members:
                    resolved[name] = mismatches[name] = joined
            continue

        extras = extra_copy_cells.get(fam, [])
        if present and extras:
            joined = "-".join(
                sorted([v for _, v in present] + extras, key=_allele_sort_key)
            )
            for name in members:
                resolved[name] = mismatches[name] = joined
        elif len(present) == len(members):
            for name, allele in zip(
                members,
                sorted((v for _, v in present), key=_allele_sort_key),
                strict=True,
            ):
                resolved[name] = allele
        else:
            resolved.update(present)

    for name, value in single_values.items():
        if name not in family_member_names:
            resolved[name] = value

    if not resolved:
        raise WGSExtractError(f"No FTDNA Y-STR marker values found in {source.name}.")

    return FtdnaProfile(
        source=source,
        layout=layout,
        markers=resolved,
        multicopy_mismatches=mismatches,
        inferred_panel=_infer_lab_panel(list(resolved)),
        unrecognized_columns=tuple(unrecognized),
    )


def _vertical_header_columns(
    row: Sequence[str],
) -> tuple[int, int, tuple[int, ...]] | None:
    tokens = [_norm_token(c) for c in row]
    marker_col = next(
        (
            idx
            for idx, tok in enumerate(tokens)
            if tok in _VERTICAL_EXPLICIT_MARKER_HEADERS
        ),
        None,
    )
    if marker_col is None:
        marker_col = next(
            (idx for idx, tok in enumerate(tokens) if tok in _VERTICAL_MARKER_HEADERS),
            None,
        )
    value_col = next(
        (
            idx
            for idx, tok in enumerate(tokens)
            if tok in _VERTICAL_VALUE_HEADERS and idx != marker_col
        ),
        None,
    )
    if marker_col is None or value_col is None:
        return None
    kit_cols = tuple(
        idx
        for idx, tok in enumerate(tokens)
        if tok in _VERTICAL_KIT_HEADERS and idx not in (marker_col, value_col)
    )
    return marker_col, value_col, kit_cols


def _find_horizontal_header(rows: Sequence[Sequence[str]]) -> int | None:
    if rows and _vertical_header_columns(rows[0]) is not None:
        row0_hits = sum(1 for cell in rows[0] if _classify_header(cell) is not None)
        if row0_hits == 0:
            return None
    best_idx: int | None = None
    best_hits = 0
    for idx, row in enumerate(rows[:5]):
        hits = sum(1 for cell in row if _classify_header(cell) is not None)
        if hits > best_hits:
            best_hits, best_idx = hits, idx
    if best_hits >= 2:
        return best_idx
    if best_hits == 1 and best_idx is not None and len(rows) - best_idx == 2:
        header_row, data_row = rows[best_idx], rows[best_idx + 1]
        for col, cell in enumerate(header_row):
            if (
                _classify_header(cell) is not None
                and col < len(data_row)
                and _classify_header(data_row[col]) is None
            ):
                return best_idx
    return None


def _parse_vertical(
    rows: Sequence[Sequence[str]],
    source: Path,
    *,
    decimal_comma: bool = False,
) -> FtdnaProfile | None:
    if not rows:
        return None
    header_cols = _vertical_header_columns(rows[0])
    kit_cols: tuple[int, ...] = ()
    if header_cols is not None:
        marker_col, value_col, kit_cols = header_cols
        start = 1
    else:
        start = 0
        best_col, best_hits = None, 0
        for col in range(min(max(len(r) for r in rows), 3)):
            hits = sum(
                1 for r in rows if col < len(r) and _classify_header(r[col]) is not None
            )
            if hits > best_hits:
                best_hits, best_col = hits, col
        if best_col is None or best_hits == 0:
            return None
        marker_col, value_col = best_col, best_col + 1

    for kit_col in kit_cols:
        kit_ids = {
            row[kit_col].strip()
            for row in rows[start:]
            if kit_col < len(row) and not _is_blank(row[kit_col])
        }
        if len(kit_ids) > 1:
            raise WGSExtractError(
                f"FTDNA Y-STR CSV {source.name} contains {len(kit_ids)} kits "
                f"({', '.join(sorted(kit_ids)[:3])}); pass a single-kit export."
            )

    pairs = [
        (row[marker_col], row[value_col] if value_col < len(row) else "")
        for row in rows[start:]
        if marker_col < len(row) and row[marker_col]
    ]
    if not any(_classify_header(h) is not None for h, _ in pairs):
        return None
    return _finalize_pairs(
        pairs, source=source, layout="vertical", decimal_comma=decimal_comma
    )


def load_ftdna_csv(path: PathInput) -> FtdnaProfile:
    """Read and parse a local FamilyTreeDNA Y-STR CSV export."""
    csv_path = Path(path).expanduser()
    if not csv_path.is_file():
        raise WGSExtractError(f"FTDNA Y-STR file not found: {csv_path}")
    try:
        text = csv_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise WGSExtractError(
            f"FTDNA Y-STR file {csv_path.name} is not valid UTF-8 text "
            "(for example, a Windows-1252/Latin-1 CSV saved from Excel or a "
            "binary workbook): export or save it as UTF-8 CSV and retry."
        ) from exc
    except OSError as exc:
        raise WGSExtractError(
            f"Could not read FTDNA Y-STR file {csv_path}: {exc}"
        ) from exc

    if "\x00" in text:
        raise WGSExtractError(
            f"FTDNA Y-STR file {csv_path.name} contains binary NUL bytes "
            "(for example, a UTF-16 export or binary workbook): "
            "export or save it as UTF-8 CSV and retry."
        )

    try:
        rows, delimiter = _read_rows(text)
    except csv.Error as exc:
        raise WGSExtractError(
            f"Could not parse FTDNA Y-STR CSV {csv_path.name}: {exc}. "
            "Pass a plain UTF-8 CSV/TSV export."
        ) from exc
    if not rows:
        raise WGSExtractError(f"FTDNA Y-STR file is empty: {csv_path.name}")

    decimal_comma = delimiter == ";"
    header_idx = _find_horizontal_header(rows)
    if header_idx is not None:
        header, data_rows = rows[header_idx], rows[header_idx + 1 :]
        if not data_rows:
            raise WGSExtractError(
                f"FTDNA Y-STR CSV {csv_path.name} has a header row but no allele data row."
            )
        if len(data_rows) > 1:
            raise WGSExtractError(
                f"FTDNA Y-STR CSV {csv_path.name} contains {len(data_rows)} data rows; "
                "pass a single-kit export."
            )
        values = data_rows[0]
        pairs = [
            (col_name, values[i] if i < len(values) else "")
            for i, col_name in enumerate(header)
        ]
        return _finalize_pairs(
            pairs,
            source=csv_path,
            layout="horizontal",
            decimal_comma=decimal_comma,
        )

    vertical = _parse_vertical(rows, csv_path, decimal_comma=decimal_comma)
    if vertical is not None:
        return vertical

    raise WGSExtractError(
        f"No recognized FTDNA Y-STR marker columns found in {csv_path.name}."
    )
