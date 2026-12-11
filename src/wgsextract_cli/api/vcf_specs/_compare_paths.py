"""Local input paths accepted by VCF comparison."""

import re
from pathlib import Path

from wgsextract_cli.core.utils import UsageError


def local_path(value: str | Path) -> Path:
    text = str(value)
    if (
        "://" in text
        or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+:/", text)
        or "##idx##" in text
        or text.startswith(("//", "\\\\"))
    ):
        raise UsageError("vcf compare accepts only ordinary local file paths.")
    return Path(value)
