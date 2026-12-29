"""Entry-local read explanations; never persist or repair a choice."""

from __future__ import annotations

from pathlib import Path
from typing import NotRequired, TypedDict

from wgsextract_cli.core.read_names import read_name
from wgsextract_cli.core.read_set import (
    ReadCandidate,
    ReadSetResolution,
    other_read_sets,
)
from wgsextract_cli.core.result_warnings import ResultWarning, Scalar


class ReadDiagnostics(TypedDict):
    status: str
    selected: list[str]
    alternative_sets: int
    choice: str
    warnings: list[str]
    pacbio_ambiguity: NotRequired[bool]


def read_diagnostics(
    candidates: tuple[ReadCandidate, ...],
    result: ReadSetResolution,
    choice: str = "default",
) -> ReadDiagnostics | None:
    if result.status == "none":
        return None
    selected = result.selected
    diagnostic: ReadDiagnostics = {
        "status": result.status,
        "selected": [f.path for f in (selected.r1, selected.r2) if f]
        if selected
        else [],
        "alternative_sets": other_read_sets(candidates, selected) if selected else 0,
        "choice": choice,
        "warnings": list(result.warnings),
    }
    if (
        selected is None
        and result.candidates
        and all(c.r1 and c.r1.role == "pacbio_reads" for c in result.candidates)
    ):
        diagnostic["pacbio_ambiguity"] = True
    return diagnostic


def read_warnings(diagnostic: ReadDiagnostics | None) -> list[ResultWarning]:
    if not diagnostic:
        return []
    change = "Choose another with 'wgsextract library set ENTRY --r1 PATH --r2 PATH' for a pair, or 'wgsextract library set ENTRY --primary PATH' to choose by one file."
    if diagnostic.get("pacbio_ambiguity"):
        change = "To choose a PacBio read BAM, edit fastq_r1 in genome-config.toml."
    elif any(
        read_name(Path(path))[0] == "pacbio_reads" for path in diagnostic["selected"]
    ):
        change = (
            "To choose another PacBio read BAM, edit fastq_r1 in genome-config.toml."
        )
    selected = " + ".join(diagnostic["selected"])
    messages: list[ResultWarning] = []
    paths = diagnostic["selected"]
    details: dict[str, Scalar] = {
        "read_status": diagnostic["status"],
        "read_choice": diagnostic["choice"],
        "read_r1": paths[0] if paths else "",
        "read_r2": paths[1] if len(paths) > 1 else "",
        "alternative_sets": diagnostic["alternative_sets"],
    }
    count = diagnostic["alternative_sets"]
    alternatives = (
        f"{count} other read {'set is' if count == 1 else 'sets are'} available."
    )
    status = diagnostic["status"]
    if status not in {"complete_pair", "single_end"}:
        explanation = {
            "ambiguous": "More than one read set matches; choose the files to use.",
            "missing_mate": "The read set is incomplete; choose a matching Read 1 file.",
            "unavailable": "Could not confirm that the selected read files are available; check their location.",
            "invalid": "The selected read files cannot be used together; choose another read set.",
        }[status]
        messages.append(
            ResultWarning(
                "read_selection",
                f"{explanation} {selected}. {alternatives if count else ''} {change}"
                if selected
                else f"{explanation} {change}",
                details,
            )
        )
    elif diagnostic["alternative_sets"]:
        label = {
            "automatic": "Automatically picked read set",
            "saved": "Saved read set",
            "default": "Default read set",
        }[diagnostic["choice"]]
        messages.append(
            ResultWarning(
                "read_selection",
                f"{label}: {selected}. {alternatives} {change}",
                details,
            )
        )
    if "names_unverified" in diagnostic["warnings"]:
        messages.append(
            ResultWarning(
                "read_names_unverified",
                "The selected filenames do not identify a matching read pair; check that these files belong together.",
                details,
            )
        )
    if "identity_unverified" in diagnostic["warnings"]:
        messages.append(
            ResultWarning(
                "read_identity_unverified",
                "Could not verify that the selected read files are distinct.",
                details,
            )
        )
    return messages


def read_messages(diagnostic: ReadDiagnostics | None) -> list[str]:
    return [warning.message for warning in read_warnings(diagnostic)]
