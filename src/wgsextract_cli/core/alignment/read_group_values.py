"""Validation shared by read-group parameters and SAM header writers."""

import re

from wgsextract_cli.core.utils import UsageError

_UNSAFE = re.compile(r"[\\\x00-\x1f\x7f-\x9f\u2028\u2029]")


def validate_read_group_value(label: str, value: str | None) -> None:
    if value is not None and _UNSAFE.search(value):
        raise UsageError(
            f"{label} cannot contain control characters, line breaks or "
            f"backslashes: {value!r}."
        )
