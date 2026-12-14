"""Low-level access to the active command result, warnings, and argv redaction.

Kept free of ``CommandResult`` construction and artifact/lineage inspection so
infrastructure modules (logging, storage, aligner probes, progress) do not pull
``core.results`` -> ``core.artifacts`` -> ``core.ref_library.resolver`` into
every test and config import.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, overload

from wgsextract_cli.core import execution_context
from wgsextract_cli.core.docs_links import (
    DOCUMENTED_WARNINGS,
    diagnostic_url,
    with_doc_url,
)
from wgsextract_cli.core.result_warnings import Scalar

if TYPE_CHECKING:
    from wgsextract_cli.core.results import CommandResult

_SECRET_NAME = re.compile(r"token|secret|password|passwd|credential|api[_-]?key", re.I)


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_json_safe(v) for v in value]
        return sorted(items, key=str) if isinstance(value, (set, frozenset)) else items
    return str(value)


@overload
def _redact_strings(value: str) -> str: ...


@overload
def _redact_strings(value: object) -> object: ...


def _redact_strings(value: object) -> object:
    """Strip URL credentials and query strings from every string in ``value``."""
    from wgsextract_cli.core.download_progress import redact_urls

    if isinstance(value, str):
        return redact_urls(value) if "://" in value else value
    if isinstance(value, dict):
        return {k: _redact_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_strings(v) for v in value]
    return value


def redact_params(values: Mapping[str, object]) -> dict[str, object]:
    """Parameters safe to record: secret ones and URL credentials and
    queries hidden."""
    return {
        key: "<redacted>"
        if _SECRET_NAME.search(key)
        else _redact_strings(_json_safe(value))
        for key, value in sorted(values.items())
    }


def redact_argv(argv: Sequence[str]) -> list[str]:
    """A command line safe to record: secret options and URL credentials hidden."""
    redacted: list[str] = []
    hide_next = False
    for arg in argv:
        if hide_next:
            redacted.append("<redacted>")
            hide_next = False
            continue
        name, eq, _value = arg.partition("=")
        secret = name.startswith("-") and bool(_SECRET_NAME.search(name))
        if secret and eq:
            redacted.append(f"{name}=<redacted>")
            continue
        hide_next = secret
        redacted.append(_redact_strings(arg))
    return redacted


def active_result() -> CommandResult | None:
    """The running command's result, or None outside command dispatch."""
    return execution_context.current().result


def record_tool_command(command: Sequence[str]) -> None:
    active = execution_context.current().result
    if active is not None:
        active.record_tool_command(command)


def warn(code: str, message: str, **details: Scalar) -> None:
    """Log a warning and record it on the running command's result."""
    active = execution_context.current().result
    if active is None or active.warn(code, message, **details):
        url = diagnostic_url(code) if code in DOCUMENTED_WARNINGS else None
        logging.warning(with_doc_url(message, url))
