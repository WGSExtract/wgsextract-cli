"""Adapt custom STR catalogs without changing bundled or caller-native loci."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

EHRow = dict[str, object]
_REGION = re.compile(r"([^:\s]+):([0-9]+)-([0-9]+)")
_MOTIF = re.compile(r"[ACGT]+")
_LONGTR_MOTIFS = re.compile(r"[ACGT]+(?:,[ACGT]+)*", re.IGNORECASE)
_STRKIT_MOTIF = re.compile(r"[ACGTRYSWKMBDHVN]+")
_EH_STRUCTURE = re.compile(r"\(([ACGT]+)\)\*")
_EH_FIELDS = {
    "LocusId",
    "ReferenceRegion",
    "LocusStructure",
    "VariantType",
    "VariantId",
}


def _list(value: object) -> list[object]:
    return value if isinstance(value, list) else [value]


def read_eh_catalog(path: str, *, text: str | None = None) -> list[EHRow]:
    try:
        rows = json.loads(
            Path(path).read_text(encoding="utf-8-sig") if text is None else text
        )
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("LocusId"), str)
            for row in rows
        ):
            raise ValueError(
                "expected a JSON object or array of records with a LocusId"
            )
    except (OSError, ValueError) as e:
        raise UsageError(f"Invalid repeat catalog {path}: {e}") from e
    return rows


def check_loci(requested: set[str], catalog_ids: set[str | None]) -> None:
    unknown = sorted(requested - catalog_ids)
    if unknown:
        raise UsageError(
            f"Unknown --loci ID(s) in the repeat catalog: {', '.join(unknown)}."
        )


def _check_unique(name: str, seen: set[str]) -> None:
    if name in seen:
        raise ValueError(f"duplicate locus ID {name!r}")
    seen.add(name)


def _contig(name: str, lengths: dict[str, int]) -> str:
    chrom = name if name in lengths else match_chromosome_name(name, lengths)
    if chrom is None:
        raise ValueError(f"contig {name!r} is not in the alignment header")
    return chrom


def _region(value: object) -> re.Match[str]:
    match = _REGION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f"expected a contig:start-end region, got {value!r}")
    return match


def eh_variant_ids(row: EHRow) -> list[object]:
    if "VariantId" in row:
        return _list(row["VariantId"])
    name = row["LocusId"]
    regions = _list(row.get("ReferenceRegion"))
    return [f"{name}_{region}" for region in regions] if len(regions) > 1 else [name]


def eh_has_y(rows: list[EHRow]) -> bool:
    return any(
        str(region).split(":", 1)[0] in ("Y", "chrY")
        for row in rows
        for region in _list(row.get("ReferenceRegion"))
    )


def _map_eh(row: EHRow, lengths: dict[str, int]) -> EHRow:
    mapped = dict(row)
    for key in ("ReferenceRegion", "TargetRegion", "OfftargetRegions"):
        if key not in row:
            continue
        values = []
        for value in _list(row[key]):
            match = _region(value)
            chrom = _contig(match[1], lengths)
            values.append(f"{chrom}:{match[2]}-{match[3]}")
        mapped[key] = values if isinstance(row[key], list) else values[0]
    if (
        row.get("ReferenceRegion") != mapped.get("ReferenceRegion")
        and "VariantId" not in row
        and len(ids := eh_variant_ids(row)) > 1
    ):
        mapped["VariantId"] = ids
    return mapped


@dataclass(frozen=True)
class _Locus:
    chrom: str
    start: int  # zero-based, end exclusive
    end: int
    motif: str
    name: str

    def __post_init__(self) -> None:
        if not (0 <= self.start < self.end) or not _MOTIF.fullmatch(self.motif):
            raise ValueError(
                "conversion requires a nonempty interval and one ACGT motif"
            )
        if self.name in ("", ".") or re.search(r"[\s;,=]", self.name):
            raise ValueError(
                f"locus ID {self.name!r} cannot be represented in both formats"
            )

    def eh(self) -> EHRow:
        return {
            "LocusId": self.name,
            "ReferenceRegion": f"{self.chrom}:{self.start}-{self.end}",
            "LocusStructure": f"({self.motif})*",
            "VariantType": "Repeat",
        }

    def bed(self, caller: str) -> str:
        if caller == "longtr":
            if self.end - self.start < 2:
                raise ValueError("LongTR requires an interval of at least two bases")
            return (
                f"{self.chrom}\t{self.start + 1}\t{self.end}\t{self.motif}\t{self.name}"
            )
        return (
            f"{self.chrom}\t{self.start}\t{self.end}\tID={self.name};MOTIF={self.motif}"
        )


def _eh_locus(row: EHRow, lengths: dict[str, int]) -> _Locus:
    name = str(row["LocusId"])
    regions = _list(row.get("ReferenceRegion"))
    motif = _EH_STRUCTURE.fullmatch(str(row.get("LocusStructure")))
    extras = row.keys() - _EH_FIELDS
    if row.get("OfftargetRegions") == []:
        extras -= {"OfftargetRegions"}
    if (
        len(regions) != 1
        or motif is None
        or _list(row.get("VariantType")) not in (["Repeat"], ["RareRepeat"])
        or eh_variant_ids(row) != [name]
        or extras
    ):
        raise ValueError(
            "cannot convert a complex ExpansionHunter locus; use a single region, "
            "one simple repeat, and no caller-specific settings"
        )
    match = _region(regions[0])
    return _Locus(
        _contig(match[1], lengths), int(match[2]), int(match[3]), motif[1], name
    )


def _attributes(value: str) -> dict[str, str]:
    return {
        key.strip().upper(): item.strip()
        for part in value.split(";")
        if "=" in part
        for key, item in [part.split("=", 1)]
    }


def bed_locus(row: str, caller: str) -> str | None:
    fields = row.split("\t")
    if caller == "longtr":
        name = fields[4] if len(fields) > 4 else None
    else:
        name = _attributes(fields[-1]).get("ID")
    return name if name not in ("", ".") else None


def bed_motif(row: str, caller: str) -> str:
    fields = row.split("\t")
    if caller == "longtr":
        return fields[3].split(",", 1)[0]
    return _attributes(fields[-1]).get("MOTIF", fields[-1])


def _bed_format(fields: list[str], caller: str) -> str:
    if "MOTIF" in _attributes(fields[-1]):
        return "strkit"
    if _STRKIT_MOTIF.fullmatch(fields[-1]):
        if _LONGTR_MOTIFS.fullmatch(fields[3]):
            if caller in ("longtr", "strkit"):
                return caller
            raise ValueError(
                "ambiguous BED layout; specify --catalog-format longtr or strkit"
            )
        return "strkit"
    return "longtr"


def _bed_locus(fields: list[str], source: str, name: str | None) -> _Locus:
    chrom, left, right, value, *_ = fields
    start, end = int(left) - (source == "longtr"), int(right)
    if source == "strkit":
        attrs = _attributes(value)
        if len(fields) != 4 or (
            ("=" in value or ";" in value)
            and (
                "MOTIF" not in attrs
                or attrs.keys() - {"MOTIF", "ID"}
                or len(value.split(";")) != len(attrs)
            )
        ):
            raise ValueError("cannot convert a BED row with caller-specific fields")
        value = attrs.get("MOTIF", value)
    elif len(fields) > 5:
        raise ValueError("cannot convert a BED row with caller-specific fields")
    return _Locus(chrom, start, end, value, name or f"{chrom}:{start}-{end}")


@dataclass(frozen=True)
class PreparedCatalog:
    eh: list[EHRow]
    bed: list[str]


@dataclass(frozen=True)
class CustomCatalog:
    path: str
    json_rows: list[EHRow] | None
    bed_rows: list[str]
    bed_format: str | None

    @classmethod
    def read(cls, path: str, caller: str, bed_format: str | None) -> CustomCatalog:
        if not Path(path).is_file():
            label = "Variant" if caller == "expansionhunter" else "Repeat"
            raise WGSExtractError(f"{label} catalog not found: {path}")
        try:
            text = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as e:
            raise UsageError(f"Invalid repeat catalog {path}: {e}") from e
        if Path(path).suffix.lower() == ".json" or text.lstrip().startswith(("[", "{")):
            if bed_format is not None:
                raise UsageError("--catalog-format is only for BED catalogs.")
            return cls(path, read_eh_catalog(path, text=text), [], None)
        rows = [
            line
            for line in text.splitlines()
            if line.strip()
            and not line.lstrip().startswith(("#", "track ", "browser "))
        ]
        return cls(path, None, rows, bed_format)

    def _json(
        self, lengths: dict[str, int], caller: str, requested: set[str]
    ) -> PreparedCatalog:
        rows = self.json_rows or []
        check_loci(requested, {str(row["LocusId"]) for row in rows})
        native: list[EHRow] = []
        bed: list[str] = []
        seen: set[str] = set()
        for row in rows:
            if requested and row["LocusId"] not in requested:
                continue
            try:
                if caller == "expansionhunter":
                    native.append(_map_eh(row, lengths))
                else:
                    locus = _eh_locus(row, lengths)
                    _check_unique(locus.name, seen)
                    bed.append(locus.bed(caller))
            except ValueError as e:
                raise UsageError(
                    f"Invalid repeat catalog {self.path}, locus {row['LocusId']!r}: {e}."
                ) from e
        return PreparedCatalog(native, bed)

    def _bed(
        self, lengths: dict[str, int], caller: str, requested: set[str]
    ) -> PreparedCatalog:
        native: list[str] = []
        eh: list[EHRow] = []
        ids: set[str | None] = set()
        seen: set[str] = set()
        for row in self.bed_rows:
            fields = row.split("\t")
            try:
                if len(fields) < 4:
                    raise ValueError(
                        "expected tab-separated contig, start, end and motif"
                    )
                source = self.bed_format or _bed_format(fields, caller)
                name = bed_locus(row, source)
                ids.add(name)
                if requested and name not in requested:
                    continue
                fields[0] = _contig(fields[0], lengths)
                if source == caller:
                    start, end = int(fields[1]) - (source == "longtr"), int(fields[2])
                    if not 0 <= start < end:
                        raise ValueError("invalid repeat interval")
                    _check_unique(name or f"{fields[0]}:{start}-{end}", seen)
                    native.append("\t".join(fields))
                else:
                    locus = _bed_locus(fields, source, name)
                    _check_unique(locus.name, seen)
                    if caller == "expansionhunter":
                        eh.append(locus.eh())
                    else:
                        native.append(locus.bed(caller))
            except ValueError as e:
                raise UsageError(
                    f"Invalid repeat catalog {self.path}, row {row!r}: {e}."
                ) from e
        check_loci(requested, ids)
        return PreparedCatalog(eh, native)

    def prepare(
        self, lengths: dict[str, int], caller: str, requested: set[str]
    ) -> PreparedCatalog:
        convert = self._bed if self.json_rows is None else self._json
        catalog = convert(lengths, caller, requested)
        if caller == "strkit":
            grouped: dict[str, list[tuple[int, str]]] = {}
            for row in catalog.bed:
                chrom, start, _ = row.split("\t", 2)
                grouped.setdefault(chrom, []).append((int(start), row))
            return PreparedCatalog(
                [],
                [
                    row
                    for entries in grouped.values()
                    for _, row in sorted(entries, key=lambda entry: entry[0])
                ],
            )
        return catalog
