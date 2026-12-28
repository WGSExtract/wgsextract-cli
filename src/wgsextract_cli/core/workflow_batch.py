"""Batch CSV parsing shared by workflow execution and issue-report redaction."""

from __future__ import annotations

import csv
import itertools
import json
import re
from dataclasses import dataclass
from typing import TextIO


@dataclass(frozen=True)
class BatchCSV:
    headers: list[str]
    rows: list[list[str]]
    confident: bool


def _valid_header(headers: list[str]) -> bool:
    names = [name.strip().lower() for name in headers]
    return (
        bool(names)
        and len(set(names)) == len(names)
        and all(re.fullmatch(r"[\w -]+", name) for name in names)
        and any(
            name in {"name", "sample", "id", "input", "bam", "cram"} or "vcf" in name
            for name in names
        )
    )


def read_batch_csv(stream: TextIO, *, max_rows: int | None = None) -> BatchCSV:
    """Read comma/tab batches with fixed quoting and a validated header.

    Uncertain input retains all candidate fields, including physical lines
    when quoting is broken. Execution rejects it; redaction uses every field.
    """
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
            headers = next(csv.reader([header_line], delimiter=delimiter, strict=True))
            if not _valid_header(headers):
                continue
            stream.seek(0)
            reader = csv.reader(
                stream,
                delimiter=delimiter,
                quotechar='"',
                doublequote=True,
                strict=True,
            )
            next(reader)
            rows = list(itertools.islice((row for row in reader if row), max_rows))
            if all(len(row) == len(headers) for row in rows):
                return BatchCSV([name.strip() for name in headers], rows, True)
        except csv.Error:
            continue
    rows = []
    for delimiter in (",", "\t"):
        stream.seek(0)
        reader = csv.reader(
            stream, delimiter=delimiter, quotechar='"', doublequote=True
        )
        try:
            for row in itertools.islice(reader, max_rows):
                rows.append(row)
        except csv.Error:
            pass
    stream.seek(0)
    rows.extend([line.strip()] for line in itertools.islice(stream, max_rows))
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
