"""Pinned mitoLEAF Table S4, installed separately from haplogroup trees.

The table is retained unchanged. ``read_records`` turns its SAM2 haplotypes
into normalized rCRS events for closest-mitogenome ranking.
"""

import logging
import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.mt_closest import MtPublishedMitogenome
from wgsextract_cli.core.mt_variant_normalization import normalize_notation
from wgsextract_cli.core.network_policy import require_download
from wgsextract_cli.core.online_only import reference_sha256
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.ref_library.assets import resolve_status_library
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.utils import WGSExtractError

VERSION = "19845072"
FILENAME = "Supplementary_Table_S4_v3_2026-04-28.xlsx"
URL = f"https://zenodo.org/records/{VERSION}/files/{FILENAME}"
SIZE = 3768796
# Independently checked against Zenodo's MD5 0fdc3ce7fbed4bb4a967c5c17eff37bd.
SHA256 = "1dac5a585d3b8acf0fb57d7895a9390b728d10a36de467c59f4a5bbfa2b44b3d"
CREDIT = (
    "Huber, Hurmer, Dür and Parson (2025), mitoLEAF Table S4, corrected "
    "2026-04-28; CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). "
    "https://doi.org/10.5281/zenodo.19845072; "
    "concept DOI: https://doi.org/10.5281/zenodo.15124030"
)


def table_path(library: Path | None = None) -> Path:
    """The versioned, unmodified upstream spreadsheet in the reference library."""
    return Path(resolve_status_library(library)) / "mitoleaf" / VERSION / FILENAME


def verified(path: Path) -> bool:
    """Check the exact published bytes without downloading or repairing them."""
    try:
        return (
            not path.is_symlink()
            and path.is_file()
            and path.stat().st_size == SIZE
            and reference_sha256(path) == SHA256
        )
    except FileNotFoundError:
        return False


def ensure_table(library: Path | None = None) -> Path:
    """Install the public table only with permission; never send sample data."""
    path = table_path(library)
    if not verified(path):
        require_download("mitoLEAF Table S4", "wgsextract data get mitoleaf")
    root = path.parent.parent
    root.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(root.with_name(".mitoleaf.lock"))):
        if verified(path):
            return path
        require_download("mitoLEAF Table S4", "wgsextract data get mitoleaf")
        path.parent.mkdir(parents=True, exist_ok=True)
        logging.info("Downloading mitoLEAF Table S4. %s", CREDIT)
        if not download_file(
            URL,
            str(path),
            expected_sha256=SHA256,
            resolve_release_digest=False,
        ):
            raise WGSExtractError("Cannot download the verified mitoLEAF Table S4.")
        if not verified(path):
            raise WGSExtractError("mitoLEAF Table S4 failed verification.")
    return path


def remove_table(library: Path | None = None) -> bool:
    """Unpublish the whole resource atomically, then remove its detached bytes.

    The shared lock and its persistent guard must live outside the resource so
    removal cannot delete an installer's lock or staging files.
    """
    root = table_path(library).parent.parent
    if not root.parent.is_dir():
        return False
    with build_lock(str(root.with_name(".mitoleaf.lock"))):
        if not root.exists() and not root.is_symlink():
            return False
        detached = root.with_name(f".mitoleaf-removed-{uuid.uuid4().hex}")
        try:
            root.rename(detached)
        except OSError as error:
            raise WGSExtractError(
                f"Could not remove mitoLEAF Table S4: {error}"
            ) from error
        library_removal.remove([detached])
    return True


@dataclass(frozen=True)
class SkippedRecord:
    """A published record left out of ranking, with the normalization reason."""

    accession: str
    reason: str


@dataclass(frozen=True)
class MitoleafRecords:
    records: tuple[MtPublishedMitogenome, ...]
    skipped_records: tuple[SkippedRecord, ...]


_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_HEADER = ("NCBI Accesion Nr.", "Haplogroup", "Haplotype")
# ``16519N`` or an IUPAC code such as ``16189Y``: the record has no single
# base at that rCRS position. ``309.2N`` or ``3105.1M``: unknown inserted
# bases, so the anchor position is uncalled and the insertion is dropped.
# A bare D is left out: ``5747d`` is deletion notation.
_UNCALLED_TOKEN = re.compile(
    r"[ACGT]?([1-9][0-9]*)(?:\.[1-9][0-9]*(?=[A-Z]*[NRYKMSWBDHV])[A-Z]+|[NRYKMSWBHV])",
    re.IGNORECASE,
)
_INSERTION_TOKEN = re.compile(r"[ACGT]?([1-9][0-9]*)\.[1-9][0-9]*[A-Z]+", re.IGNORECASE)


def _sheet_rows(path: Path) -> list[dict[str, str]]:
    """Cell text by column letter for each row of the single-sheet table."""
    with zipfile.ZipFile(path) as archive:
        shared = [
            "".join(text.text or "" for text in item.iter(_SHEET_NS + "t"))
            for item in ElementTree.fromstring(
                archive.read("xl/sharedStrings.xml")
            ).iter(_SHEET_NS + "si")
        ]
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    rows = []
    for row in sheet.iter(_SHEET_NS + "row"):
        cells = {}
        for cell in row.iter(_SHEET_NS + "c"):
            value = cell.find(_SHEET_NS + "v")
            if value is None or value.text is None:
                continue
            text = shared[int(value.text)] if cell.get("t") == "s" else value.text
            cells[(cell.get("r") or "").rstrip("0123456789")] = text.strip()
        rows.append(cells)
    return rows


def parse_record(
    accession: str, haplogroup: str, haplotype: str
) -> MtPublishedMitogenome:
    """One SAM2 haplotype; ValueError when normalization rejects it.

    ``N`` and IUPAC tokens make their position uncalled for this record;
    unknown inserted bases make their anchor uncalled, and every insertion
    token at an uncalled anchor is dropped, so the remaining insertion
    indexes have no gaps. The 3107 placeholder is excluded on both sides,
    so its tokens are not events.
    """
    uncalled = set()
    tokens = []
    for token in haplotype.split():
        if match := _UNCALLED_TOKEN.fullmatch(token):
            uncalled.add(int(match[1]))
        elif re.fullmatch(r"[ACGT]?3107(?:del|d|-|[ACGT])", token, re.IGNORECASE):
            continue
        else:
            tokens.append(token)
    tokens = [
        token
        for token in tokens
        if not (
            (insertion := _INSERTION_TOKEN.fullmatch(token))
            and int(insertion[1]) in uncalled
        )
    ]
    return MtPublishedMitogenome(
        accession, haplogroup, normalize_notation(tokens), frozenset(uncalled)
    )


def read_records(path: Path) -> MitoleafRecords:
    """Every Table S4 record; rejected records are reported, never guessed."""
    rows = _sheet_rows(path)
    if len(rows) < 2 or tuple(rows[1].get(c, "") for c in "ABC") != _HEADER:
        raise WGSExtractError("mitoLEAF Table S4 does not have the expected columns.")
    records = []
    skipped = []
    for row in rows[2:]:
        accession = row.get("A", "")
        if not accession:
            continue
        try:
            records.append(parse_record(accession, row.get("B", ""), row.get("C", "")))
        except ValueError as error:
            skipped.append(SkippedRecord(accession, str(error)))
    return MitoleafRecords(tuple(records), tuple(skipped))
