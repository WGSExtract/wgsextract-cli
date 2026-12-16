"""Submission attribution and the opening note in a private job log."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from typing import TYPE_CHECKING, TextIO
from urllib.parse import unquote

from .job_paths import display_inputs
from .request_errors import RequestError

if TYPE_CHECKING:
    from .job_record import Job
    from .transport import JobOrigin

ORIGIN_HEADER = {
    "name": "X-WGSE-Origin",
    "in": "header",
    "description": "On authenticated loopback submissions, percent-encoded JSON with a surface and optional people.",
    "schema": {"type": "string", "maxLength": 2048},
}
AUTOMATIC = {
    "ref/status": "Reference status check",
    "ref/library-list": "Reference library refresh",
    "library/examples": "Example list refresh",
    "tools/list": "Installed programs check",
}


# Characters that would break or spoof a one-line log header. Unassigned
# code points (newer Unicode than this Python knows, such as recent emoji) are fine.
_UNSAFE_CATEGORIES = ("Cc", "Cs", "Co", "Zl", "Zp")
_BIDI_CONTROLS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def _displayable_name(person: object) -> bool:
    return (
        isinstance(person, str)
        and 0 < len(person) <= 96
        and bool(person.strip())
        and not any(
            char in _BIDI_CONTROLS or unicodedata.category(char) in _UNSAFE_CATEGORIES
            for char in person
        )
    )


def _is_automatic(op: str, params: Mapping[str, object] | None = None) -> bool:
    if op == "library/examples":
        if not params:
            return True
        return not (
            params.get("download") or params.get("install") or params.get("delete")
        )
    return op in AUTOMATIC


def submitted_origin(
    header: str | None,
    *,
    local: bool,
    op: str,
    params: Mapping[str, object] | None = None,
) -> JobOrigin | None:
    if not local:
        return None
    if _is_automatic(op, params):
        return {"surface": "automatic"}
    if not header:
        return {"surface": "api"}
    message = "Job origin must name a supported surface."
    try:
        if len(header) > 2048:
            raise ValueError
        value = json.loads(unquote(header, errors="strict"))
        if not isinstance(value, dict) or set(value) - {"surface", "people"}:
            raise ValueError
        surface = value.get("surface")
        people = value.get("people", [])
        if surface not in (
            "tools",
            "person",
            "library",
            "guided",
            "references",
            "batch",
        ) or not isinstance(people, list):
            raise ValueError
    except (ValueError, RecursionError):
        raise RequestError(400, "usage", message) from None
    origin: JobOrigin = {"surface": surface}
    # Names only label where a job came from: drop one that can't be shown
    # safely instead of refusing the job.
    names = [person.strip() for person in people if _displayable_name(person)]
    if names:
        origin["people"] = list(dict.fromkeys(names))[:4]
    return origin


def operation_label(op: str) -> str:
    labels = {
        "info/coverage-sample": "Quick coverage estimate",
        "info/calculate-coverage": "Full coverage",
        "ancestry/relate": "Relatedness",
        "lineage/y": "Y haplogroup",
        "lineage/mt": "mtDNA haplogroup",
        "microarray": "Microarray export",
        "reads/sort": "Sort alignment",
        "reads/index": "Index alignment",
        "vcf/sort": "Sort VCF",
    }
    return labels.get(op) or op.replace("/", " · ").replace("-", " ").capitalize()


def origin_label(job: Job) -> str:
    if job.rerun_of:
        return f"Run again of {job.rerun_of}"
    origin = job.origin
    if origin is None or origin["surface"] == "api":
        return "CLI/API client"
    if origin["surface"] == "automatic":
        return f"Automatic: {AUTOMATIC.get(job.op, operation_label(job.op))}"
    if origin["surface"] == "batch":
        if "position" in origin and "total" in origin:
            return f"Batch: Prepare a sample batch ({origin['position']} of {origin['total']})"
        return "Batch: Prepare a sample batch"
    source = {
        "tools": "Tasks",
        "person": f"{origin['people'][0]}'s page"
        if origin.get("people")
        else "Person page",
        "library": "Library",
        "guided": "Guided workflow",
        "references": "Reference data",
    }[origin["surface"]]
    return f"From {source} → {operation_label(job.op)}"


def log_line(value: str) -> str:
    return value.replace("\r", "\\r").replace("\n", "\\n")


def start_log(log: TextIO, job: Job, outdir: str) -> None:
    lines = [
        f"Job: {job.id}",
        f"Operation: {operation_label(job.op)}",
        f"Origin: {origin_label(job)}",
    ]
    if job.origin is not None:
        if people := job.origin.get("people"):
            lines.append(f"Library context: {', '.join(people)}")
        if inputs := display_inputs(job.op, job.params):
            lines.extend(f"Input: {path}" for path in inputs["paths"])
        if outdir:
            lines.append(f"Output folder: {outdir}")
    log.write("\n".join(map(log_line, lines)) + "\n")
    log.flush()
