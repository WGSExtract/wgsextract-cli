"""'Next:' hints after a command succeeds, from commands/_next_steps.py.

They go to stderr, and only on a terminal: never with --json or --quiet, or
when stderr is piped, so scripts and agents see the same output as before.
"""

import argparse
import os
import re
import sys
from collections.abc import Iterable, Mapping
from typing import IO, Any

from wgsextract_cli.commands._next_steps import INSPECT_NEXT_STEPS, NEXT_STEPS
from wgsextract_cli.commands._next_steps import quote as quote
from wgsextract_cli.core.input_kinds import detect_input_kind
from wgsextract_cli.core.results import CommandResult, FileRecord

from . import argv
from ._style import _heading, use_color

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _fastq_align_values(details: Mapping[str, Any] | None) -> dict[str, str]:
    """Extract canonical R1/R2 or single-end FASTQ paths for ``reads align`` hints.

    Returns an empty mapping when the inspected set cannot be represented
    faithfully (multi-lane/chunk sets, R2-only, interleaved, or missing layout)."""
    if not isinstance(details, Mapping):
        return {}
    layout = details.get("layout")
    files = details.get("files")
    if not isinstance(files, list):
        return {}
    if layout == "single-end" and len(files) == 1:
        path = files[0].get("path") if isinstance(files[0], Mapping) else None
        if isinstance(path, str) and path:
            return {"fastq_single": _hint_word(_display_path(path))}
        return {}
    if layout == "paired (R1 and R2 files)" and len(files) == 2:
        r1 = next(
            (
                f.get("path")
                for f in files
                if isinstance(f, Mapping) and f.get("mate") == 1 and f.get("path")
            ),
            None,
        )
        r2 = next(
            (
                f.get("path")
                for f in files
                if isinstance(f, Mapping) and f.get("mate") == 2 and f.get("path")
            ),
            None,
        )
        if isinstance(r1, str) and isinstance(r2, str):
            return {
                "fastq_r1": _hint_word(_display_path(r1)),
                "fastq_r2": _hint_word(_display_path(r2)),
            }
    return {}


def next_steps(
    command: str,
    args: argparse.Namespace,
    outputs: Iterable[FileRecord],
    *,
    details: Mapping[str, Any] | None = None,
) -> list[str]:
    """The filled-in hints for a finished command; a hint whose placeholder
    this run can't fill is left out. An --input given with --genome, and an
    explicit --ref or --config, are kept."""
    try:
        return _filled_next_steps(command, args, outputs, details=details)
    except _UnquotableHint:
        return []


class _UnquotableHint(ValueError):
    """A hint cannot preserve one of this run's arguments in the current shell."""


def _hint_word(value: str) -> str:
    if argv._unquotable(value, argv.current_shell()):
        raise _UnquotableHint(value)
    return quote(value)


def _filled_next_steps(
    command: str,
    args: argparse.Namespace,
    outputs: Iterable[FileRecord],
    *,
    details: Mapping[str, Any] | None,
) -> list[str]:
    explicit: set[str] = getattr(args, "_explicit_dests", set())
    values: dict[str, str] = {}
    genome = getattr(args, "genome", None)
    source = getattr(args, "input", None)
    words = []
    if genome:
        words.append(f"--genome {_hint_word(str(genome))}")
    if source and (not genome or "input" in explicit):
        words.append(f"--input {_hint_word(str(source))}")
    if words:
        values["source"] = " ".join(words)
    if source:
        values["vcf_in"] = _hint_word(str(source))
    values.update(_fastq_align_values(details))
    # Settings the user chose for this run must carry over to the next.
    context = "".join(
        f" {flag} {_hint_word(str(getattr(args, dest)))}"
        for dest, flag in (("ref", "--ref"), ("config_path", "--config"))
        if dest in explicit and getattr(args, dest, None)
    )
    outputs = list(outputs)
    for name, kinds in (("bam", {"bam", "cram"}), ("vcf", {"vcf"})):
        found = next((o.path for o in outputs if o.kind in kinds), None)
        if found:
            values[name] = _hint_word(_display_path(found))
    if command == "inspect":
        recorded_kind = (
            details.get("inspect_kind") if isinstance(details, Mapping) else None
        )
        kind = (
            str(recorded_kind)
            if isinstance(recorded_kind, str) and recorded_kind
            else (detect_input_kind(source) if source else "alignment")
        )
        templates = INSPECT_NEXT_STEPS.get(kind or "alignment", ())
    else:
        templates = NEXT_STEPS.get(command, ())
    hints = []
    for template in templates:
        names = set(_PLACEHOLDER.findall(template))
        if names <= values.keys():
            hints.append(_PLACEHOLDER.sub(lambda m: values[m[1]], template) + context)
    return hints


def print_next_steps(
    args: argparse.Namespace, result: CommandResult, stream: IO[str] | None = None
) -> None:
    """Print 'Next:' hints for a successful run, if the user is at a terminal."""
    stream = sys.stderr if stream is None else stream
    if (
        result.exit_code
        or getattr(args, "json", False)
        or getattr(args, "quiet", False)
        or not _isatty(stream)
    ):
        return
    hints = next_steps(result.command, args, result.outputs, details=result.details)
    if not hints:
        return
    lines = [_heading("Next:", use_color(stream))]
    lines += [f"  {hint}" for hint in hints]
    stream.write("\n".join(lines) + "\n")


def _display_path(path: str) -> str:
    """path relative to the working directory when it's below it."""
    try:
        relative = os.path.relpath(path)
    except ValueError:  # another drive on Windows
        return path
    return path if relative.startswith("..") else relative


def _isatty(stream: IO[str]) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False
