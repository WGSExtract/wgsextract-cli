"""VCF path cells shared by workflow execution and issue-report redaction."""

from __future__ import annotations

import json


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
