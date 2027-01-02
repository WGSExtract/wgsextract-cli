"""Pure read-set selection over an observed inventory; no filesystem or config I/O.

Adapters supply a family key retaining sample/run/lane/chunk tokens, folder
identity, recognised read-file extension and optional same-file identity. Paths keep their original
spelling. Availability includes streams; it does not imply a regular file.
Read consumers use this contract for identity checks; library discovery and
persistence use it to resolve coupled choices.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from wgsextract_cli.core.read_names import ReadRole, numeric_repeat

Availability = Literal["available", "missing", "online_only", "unknown"]
ChoiceOrigin = Literal["explicit_run", "saved_legacy", "explicit_default", "inferred"]
ReadSetWarning = Literal["identity_unverified", "names_unverified"]
ReadSetStatus = Literal[
    "complete_pair",
    "single_end",
    "missing_mate",
    "ambiguous",
    "unavailable",
    "invalid",
    "none",
]


@dataclass(frozen=True)
class ReadCandidate:
    path: str
    role: ReadRole
    family: str
    folder: str
    extension: str
    origin: Literal["lab", "generated"] = "lab"
    availability: Availability = "available"
    identity: str | None = None
    size: int = 0


@dataclass(frozen=True)
class ReadChoice:
    r1: ReadCandidate | None = None
    r2: ReadCandidate | None = None
    origin: ChoiceOrigin = "saved_legacy"


@dataclass(frozen=True)
class ReadSetRequest:
    candidates: tuple[ReadCandidate, ...] = ()
    saved: ReadChoice | None = None
    explicit: ReadChoice | None = None
    excluded: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ReadSetResolution:
    status: ReadSetStatus
    selected: ReadChoice | None = None
    candidates: tuple[ReadChoice, ...] = ()
    suggestions: tuple[ReadChoice, ...] = ()
    reason: str = ""
    warnings: tuple[ReadSetWarning, ...] = ()


def _same_file(a: ReadCandidate | None, b: ReadCandidate | None) -> bool:
    if a is None or b is None:
        return a is b
    return a.path == b.path or (a.identity is not None and a.identity == b.identity)


def _unique_choices(choices: list[ReadChoice]) -> tuple[ReadChoice, ...]:
    # Compare both files only after forming pairs; dropping aliases earlier can
    # remove a same-folder mate. Keep the first original spelling of each pair.
    unique: list[ReadChoice] = []
    for choice in choices:
        if not any(
            _same_file(choice.r1, old.r1) and _same_file(choice.r2, old.r2)
            for old in unique
        ):
            unique.append(choice)
    return tuple(unique)


def _check_choice(choice: ReadChoice, excluded: frozenset[str]) -> ReadSetResolution:
    files = tuple(f for f in (choice.r1, choice.r2) if f is not None)
    if not files:
        return ReadSetResolution("none")
    if choice.r1 is not None and choice.r1.path in excluded:
        return ReadSetResolution(
            "missing_mate", replace(choice, r1=None), reason="r1_excluded"
        )
    if choice.r2 is not None and choice.r2.path in excluded:
        # Removing R2 leaves R1-only: the catalogue mutation clears the saved R2
        # slot. A stale choice still naming excluded R2 remains unresolved here.
        return ReadSetResolution("missing_mate", choice, reason="r2_excluded")
    if any(f.availability != "available" for f in files):
        return ReadSetResolution("unavailable", choice, reason="input_unavailable")
    if choice.r1 is not None and choice.r2 is not None:
        if _same_file(choice.r1, choice.r2):
            return ReadSetResolution("invalid", choice, reason="same_file")
        if any(f.role in {"alignment", "pacbio_reads"} for f in files):
            return ReadSetResolution("invalid", choice, reason="paired_alignment_input")
        # Non-blocking diagnostics for a usable pair, in sorted code order.
        warnings: list[ReadSetWarning] = []
        if choice.r1.identity is None or choice.r2.identity is None:
            warnings.append("identity_unverified")
        if (
            choice.r1.family != choice.r2.family
            or choice.r1.role != "r1"
            or choice.r2.role != "r2"
        ):
            warnings.append("names_unverified")
        return ReadSetResolution("complete_pair", choice, warnings=tuple(warnings))
    if choice.r1 is not None:
        return ReadSetResolution("single_end", choice)
    return ReadSetResolution("missing_mate", choice, reason="r1_missing")


def _anchored(
    choice: ReadChoice, inventory: tuple[ReadCandidate, ...], excluded: frozenset[str]
) -> ReadSetResolution:
    checked = _check_choice(choice, excluded)
    if checked.reason == "r1_excluded":
        # Resolve the surviving R2 now, not only after saving the cleared slot.
        resolved = _anchored(replace(choice, r1=None), inventory, excluded)
        if resolved.reason == "r1_missing":
            return replace(resolved, reason="r1_excluded")
        return resolved
    if (
        checked.status not in {"single_end", "missing_mate"}
        or checked.reason == "r2_excluded"
    ):
        return checked
    anchor = choice.r1 or choice.r2
    expected_role = "r1" if choice.r1 is not None else "r2"
    if anchor is None or anchor.role != expected_role:
        return checked
    role = "r2" if choice.r1 is not None else "r1"
    matches = [f for f in inventory if f.role == role and f.family == anchor.family]

    def paired(mate: ReadCandidate) -> ReadChoice:
        return (
            ReadChoice(anchor, mate, choice.origin)
            if choice.r1
            else ReadChoice(mate, anchor, choice.origin)
        )

    local = [f for f in matches if f.folder == anchor.folder]
    if not local:
        suggestions = _unique_choices([paired(f) for f in matches])
        if suggestions:
            return replace(
                checked,
                suggestions=suggestions,
                reason="confirm_cross_folder"
                if checked.status == "missing_mate"
                else checked.reason,
            )
        return checked
    same_extension = [f for f in local if f.extension == anchor.extension]
    pairs = _unique_choices([paired(f) for f in (same_extension or local)])
    if len(pairs) != 1:
        return ReadSetResolution("ambiguous", candidates=pairs, reason="multiple_mates")
    return _check_choice(pairs[0], excluded)


def _numeric_repeat_mates(
    inventory: tuple[ReadCandidate, ...],
) -> dict[ReadCandidate, ReadCandidate]:
    # Count the entire family before pairing. A mismatched repeat may be a
    # literal sample number, so neither it nor a duplicate can be discarded.
    groups: dict[tuple[str, str], list[tuple[ReadCandidate, ReadRole]]] = {}
    for file in inventory:
        if file.role not in {"r1", "r2"} or not file.extension:
            continue
        repeat = numeric_repeat(file.family)
        if repeat:
            family, original = repeat
            groups.setdefault((file.folder, family), []).append((file, original))
    mates = {}
    for group in groups.values():
        if len(group) != 2 or any(file.role != original for file, original in group):
            continue
        (first, _), (second, _) = group
        if first.role != second.role and first.extension == second.extension:
            if first.role == "r2":
                first, second = second, first
            mates[first] = second
    return mates


def resolve_read_set(request: ReadSetRequest) -> ReadSetResolution:
    """Resolve a coupled choice without reading files or proposing config writes.

    Explicit and saved choices outrank discovery tiers. A single explicit flag
    never borrows an unrelated saved slot. Cross-folder inference only suggests
    a pair; an explicitly supplied two-file choice does not need matching names.
    """
    inventory = tuple(
        sorted(
            (f for f in request.candidates if f.path not in request.excluded),
            key=lambda f: f.path,
        )
    )
    if request.explicit is not None:
        # Exclusions constrain discovered mates, not files named by the user.
        # The inventory above is filtered even for this explicit-anchor path.
        return _anchored(request.explicit, inventory, frozenset())
    if request.saved is not None and any(
        file is not None and file.path not in request.excluded
        for file in (request.saved.r1, request.saved.r2)
    ):
        return _anchored(request.saved, inventory, request.excluded)
    # An empty or fully excluded saved choice no longer selects any input.
    # Discover again rather than retaining an excluded ownership claim.
    # Missing candidates cannot be silently replaced by generated candidates.
    lab = tuple(f for f in inventory if f.origin == "lab")
    inventory = lab or inventory
    if not inventory:
        return ReadSetResolution("none")
    repeats = _numeric_repeat_mates(inventory)
    resolutions = [
        _anchored(
            ReadChoice(f, repeats.get(f), "inferred"), inventory, request.excluded
        )
        for f in inventory
        if f.role != "r2"
    ]
    pairs = [
        c
        for r in resolutions
        for c in (r.candidates or ((r.selected,) if r.selected else ()))
        if c.r1 is not None and c.r2 is not None
    ]
    paired_r1 = [c.r1 for c in pairs]
    # A different spelling of an already paired R1 is not another read set.
    # Suppress only partial alias choices, after two-file choices are formed, including unavailable or ambiguous ones.
    resolutions = [
        result
        for result in resolutions
        if not (
            result.selected is not None
            and result.selected.r1 is not None
            and result.selected.r2 is None
            and any(_same_file(result.selected.r1, mate) for mate in paired_r1)
        )
    ]
    paired_r2 = [c.r2 for c in pairs]
    for f in inventory:
        if f.role == "r2" and not any(_same_file(f, mate) for mate in paired_r2):
            resolutions.append(
                _check_choice(ReadChoice(None, f, "inferred"), request.excluded)
            )
    choices = _unique_choices(
        [
            c
            for r in resolutions
            for c in (r.candidates or ((r.selected,) if r.selected else ()))
        ]
    )
    if len(choices) != 1 or any(r.status == "ambiguous" for r in resolutions):
        return ReadSetResolution(
            "ambiguous",
            candidates=choices,
            suggestions=_unique_choices(
                [
                    suggestion
                    for result in resolutions
                    for suggestion in result.suggestions
                ]
            ),
            reason="multiple_sets",
        )
    # Keep the selected resolution's diagnostics when equivalent alias choices
    # collapse into one.
    for result in resolutions:
        if result.selected == choices[0]:
            return result
    return _check_choice(choices[0], request.excluded)


def usable_read_sets(candidates: tuple[ReadCandidate, ...]) -> tuple[ReadChoice, ...]:
    """List usable choices in every origin tier, without selecting a new default."""
    choices: list[ReadChoice] = []
    for origin in ("lab", "generated"):
        result = resolve_read_set(
            ReadSetRequest(tuple(f for f in candidates if f.origin == origin))
        )
        for choice in result.candidates or (
            (result.selected,) if result.selected else ()
        ):
            if _check_choice(choice, frozenset()).status in {
                "complete_pair",
                "single_end",
            }:
                choices.append(choice)
    return _unique_choices(choices)


def other_read_sets(candidates: tuple[ReadCandidate, ...], selected: ReadChoice) -> int:
    """Count choices containing a file outside the selected set, regardless of slots."""
    return sum(
        any(
            file is not None
            and not any(
                _same_file(file, chosen) for chosen in (selected.r1, selected.r2)
            )
            for file in (choice.r1, choice.r2)
        )
        for choice in usable_read_sets(candidates)
    )
