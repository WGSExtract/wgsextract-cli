"""Terminal styling, help JSON formatting and deprecation notices (no parser/registry imports)."""

from __future__ import annotations

import json
import os
import sys
from typing import IO, Any

from wgsextract_cli.commands._registry_metadata import Deprecation

from .stdio import enable_windows_vt as _enable_windows_vt

HELP_SCHEMA = "wgsextract.help/1"
_WINDOWS = os.name == "nt"


def use_color(stream: IO[str] | None = None) -> bool:
    """Colour only for a terminal, and never with NO_COLOR or TERM=dumb. On
    Windows, only if the console accepts ANSI codes (legacy conhost would
    print them raw)."""
    stream = sys.stdout if stream is None else stream
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        if not stream.isatty():
            return False
        return not _WINDOWS or _enable_windows_vt(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return False


def _style(text: str, code: str, color: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if color else text


def _heading(text: str, color: bool) -> str:
    return _style(text, "1", color)


def _name(text: str, color: bool) -> str:
    return _style(text, "36", color)


def deprecation_message(deprecation: Deprecation) -> str:
    """The warning a deprecated command prints when it runs."""
    subject = f"'wgsextract {deprecation.path}'"
    if deprecation.bare:
        subject = f"Running {subject} without a subcommand"
    text = (
        f"{subject} is deprecated and will be removed in "
        f"{deprecation.remove_in}; use 'wgsextract {deprecation.replacement}'."
    )
    return text + (" Its subcommands are not affected." if deprecation.bare else "")


def dump_json(document: dict[str, Any]) -> str:
    """Compact JSON with each item of a top-level list on its own line: few
    tokens for an agent, and still greppable ('grep "path":"call small"')."""

    def compact(value: Any) -> str:
        return json.dumps(value, separators=(",", ":"))

    fields = []
    for key, value in document.items():
        if isinstance(value, list) and value:
            value_text = "[\n" + ",\n".join(compact(item) for item in value) + "\n]"
        else:
            value_text = compact(value)
        fields.append(f"{compact(key)}:{value_text}")
    return "{" + ",\n".join(fields) + "}\n"
