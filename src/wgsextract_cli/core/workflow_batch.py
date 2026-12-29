"""Batch CSV parsing shared by workflow execution and issue-report redaction."""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.errors import UsageError

MAX_BATCH_BYTES = 16_000_000


@dataclass(frozen=True)
class BatchCSV:
    headers: list[str]
    rows: list[list[str]]
    confident: bool


def _valid_header(headers: list[str]) -> bool:
    names = [name.strip().lower() for name in headers]
    if len(names) == 1:
        return names[0] in {
            "name",
            "sample",
            "id",
            "input",
            "bam",
            "cram",
            "vcf",
            "vcfs",
            "vcf(s)",
        }
    if any(any(char in name for char in ",\t;|") for name in names):
        return False
    roles = [
        "name"
        if name in {"name", "sample", "id"}
        else "input"
        if name in {"input", "bam", "cram"}
        else "vcf"
        for name in names
        if name in {"name", "sample", "id", "input", "bam", "cram"} or "vcf" in name
    ]
    # Extra columns (including blank or repeated labels) aren't interpreted.
    return bool(roles) and len(set(roles)) == len(roles)


def read_batch_csv(path: Path, *, errors: str = "strict") -> BatchCSV:
    """Read comma/tab batches with fixed quoting and a validated header.

    Short rows are padded for execution but remain uncertain for redaction.
    Other uncertain input has no usable headers and retains all candidate
    fields, including physical lines when quoting is broken.
    """
    with path.open("rb") as source:
        data = source.read(MAX_BATCH_BYTES + 1)
    if len(data) > MAX_BATCH_BYTES:
        raise UsageError(
            "--batch exceeds the 16 MB limit; split it into smaller batch files."
        )
    stream = io.StringIO(data.decode("utf-8-sig", errors=errors), newline="")
    preview = stream.read(1024)
    stream.seek(0)
    header_line = stream.readline()
    if not header_line:
        return BatchCSV([], [], True)
    candidates = [",", "\t"]
    try:
        sniffed = csv.Sniffer().sniff(preview, delimiters=",\t").delimiter
        candidates = [sniffed, *(d for d in candidates if d != sniffed)]
    except csv.Error:
        pass
    # Preserve the existing single-column sample-list format.
    if _valid_header([header_line.strip()]):
        candidates = ["\t"]
    for delimiter in candidates:
        try:
            headers = next(
                csv.reader(
                    [header_line],
                    delimiter=delimiter,
                    skipinitialspace=True,
                    strict=True,
                )
            )
            if not _valid_header(headers):
                continue
            stream.seek(0)
            reader = csv.reader(
                stream,
                delimiter=delimiter,
                quotechar='"',
                doublequote=True,
                skipinitialspace=True,
                strict=True,
            )
            next(reader)
            rows = [row for row in reader if row]
            if len(headers) == 1 and "vcf" not in headers[0].lower():
                # Reject extra CSV fields, not punctuation in decoded values.
                # Quoted commas/tabs and literal semicolons remain cell data.
                stream.seek(0)
                comma_rows = csv.reader(
                    stream, delimiter=",", skipinitialspace=True, strict=True
                )
                if any(len(row) > 1 for row in comma_rows):
                    continue
            if all(len(row) <= len(headers) for row in rows):
                confident = all(len(row) == len(headers) for row in rows)
                padded = [row + [""] * (len(headers) - len(row)) for row in rows]
                return BatchCSV([name.strip() for name in headers], padded, confident)
        except csv.Error:
            continue
    rows = []
    for delimiter in (",", "\t"):
        stream.seek(0)
        reader = csv.reader(
            stream, delimiter=delimiter, quotechar='"', doublequote=True
        )
        try:
            for row in reader:
                rows.append(row)
        except csv.Error:
            pass
    stream.seek(0)
    for line in stream:
        value = line.strip()
        fields = re.split(
            r"""[,;\t|'"\r\n]|\s+(?=(?:[A-Za-z]:[\\/]|/|~[\\/]))""", value
        )
        rows.append([value, *fields])
    return BatchCSV([], rows, False)


def decode_vcf_cell(cell: str) -> list[str]:
    """Read JSON path lists and the legacy comma/semicolon-separated form."""
    if not cell:
        return []
    try:
        decoded = json.loads(cell)
    except ValueError:
        decoded = None
    if isinstance(decoded, list) and all(isinstance(path, str) for path in decoded):
        return decoded
    return [path.strip() for path in cell.replace(",", ";").split(";") if path.strip()]
