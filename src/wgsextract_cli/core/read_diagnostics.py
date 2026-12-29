"""Entry-local read explanations; never persist or repair a choice."""

from __future__ import annotations

from typing import TypedDict

from wgsextract_cli.core.read_set import (
    ReadCandidate,
    ReadSetResolution,
    other_read_sets,
)


class ReadDiagnostics(TypedDict):
    status: str
    selected: list[str]
    alternative_sets: int
    choice: str
    warnings: list[str]


def read_diagnostics(
    candidates: tuple[ReadCandidate, ...],
    result: ReadSetResolution,
    choice: str = "default",
) -> ReadDiagnostics | None:
    if result.status == "none":
        return None
    selected = result.selected
    return {
        "status": result.status,
        "selected": [f.path for f in (selected.r1, selected.r2) if f]
        if selected
        else [],
        "alternative_sets": other_read_sets(candidates, selected) if selected else 0,
        "choice": choice,
        "warnings": list(result.warnings),
    }


def read_messages(diagnostic: ReadDiagnostics | None) -> list[str]:
    if not diagnostic:
        return []
    change = "Choose another with 'wgsextract library set ENTRY --r1 PATH --r2 PATH' for a pair, or 'wgsextract library set ENTRY --primary PATH' to choose by one file."
    selected = " + ".join(diagnostic["selected"])
    messages = []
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
            f"{explanation} {selected}. {alternatives if count else ''} {change}"
            if selected
            else f"{explanation} {change}"
        )
    elif diagnostic["alternative_sets"]:
        label = {
            "automatic": "Automatically picked read set",
            "saved": "Saved read set",
            "default": "Default read set",
        }[diagnostic["choice"]]
        messages.append(f"{label}: {selected}. {alternatives} {change}")
    if "names_unverified" in diagnostic["warnings"]:
        messages.append(
            "The selected filenames do not identify a matching read pair; check that these files belong together."
        )
    if "identity_unverified" in diagnostic["warnings"]:
        messages.append("Could not verify that the selected read files are distinct.")
    return messages
