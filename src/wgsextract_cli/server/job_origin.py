"""Submission attribution and the opening note in a private job log."""

from __future__ import annotations

import json
import unicodedata
from typing import TYPE_CHECKING, TextIO
from urllib.parse import unquote

from .job_paths import display_inputs
from .operations import RequestError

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
    "example-genome/list": "Example list refresh",
    "deps/list": "Analysis tools check",
}


def submitted_origin(header: str | None, *, local: bool, op: str) -> JobOrigin | None:
    if not local:
        return None
    if op in AUTOMATIC:
        return {"surface": "automatic"}
    if not header:
        return {"surface": "api"}
    message = "Job origin must name a supported surface and up to four people."
    try:
        if len(header) > 2048:
            raise ValueError
        value = json.loads(unquote(header, errors="strict"))
        if not isinstance(value, dict) or set(value) - {"surface", "people"}:
            raise ValueError
        surface = value.get("surface")
        people = value.get("people", [])
        if (
            surface
            not in ("tools", "person", "library", "guided", "references", "batch")
            or not isinstance(people, list)
            or len(people) > 4
            or not all(
                isinstance(person, str)
                and 0 < len(person) <= 96
                and person.strip()
                and not any(
                    unicodedata.category(char).startswith("C") for char in person
                )
                for person in people
            )
        ):
            raise ValueError
    except (ValueError, RecursionError):
        raise RequestError(400, "usage", message) from None
    origin: JobOrigin = {"surface": surface}
    if people:
        origin["people"] = list(dict.fromkeys(person.strip() for person in people))
    return origin


def operation_label(op: str) -> str:
    labels = {
        "info/coverage-sample": "Quick coverage estimate",
        "info/calculate-coverage": "Full coverage",
        "qc/relate": "Relatedness",
        "lineage/y-haplogroup": "Y haplogroup",
        "lineage/mt-haplogroup": "mtDNA haplogroup",
        "microarray": "DNA-test export",
        "bam/sort": "Sort alignment",
        "bam/index": "Index alignment",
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
        "tools": "All tools",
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
