"""Which reference builds a consumer microarray RAW file can be lifted to.

Builds are NCBI36 (hg18), GRCh37 (hg19), GRCh38 (hg38) and T2T CHM13 v2.0.
Each step is one pinned liftOver chain ``data get bootstrap`` installs: Ensembl's
between NCBI36, GRCh37 and GRCh38, and the T2T consortium's CHM13 v2.0 chains
(core/liftover_chains.py). A pair without a direct chain goes through GRCh37
(or GRCh38) when both steps exist. A chain is never inverted: the reverse
direction needs its own chain, so a target with none is not offered.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from wgsextract_cli.core.liftover_chains import (
    CHAINS,
    MISSING_CHAIN_HINT,
    ChainSource,
)
from wgsextract_cli.core.microarray.raw_parse import build_key
from wgsextract_cli.core.microarray.targets import installed_chain_copy
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.utils import UsageError

# Builds in the order they are offered, by build_key().
BUILDS = ("hg18", "hg19", "hg38", "t2t")
BUILD_NAMES = {
    "hg18": "Build 36 (NCBI36)",
    "hg19": "Build 37 (GRCh37)",
    "hg38": "Build 38 (GRCh38)",
    "t2t": "T2T CHM13 v2.0",
}
# The tag an output file name carries.
BUILD_TAGS = {"hg18": "NCBI36", "hg19": "GRCh37", "hg38": "GRCh38", "t2t": "CHM13v2"}

_HUBS = ("hg19", "hg38")


@dataclass(frozen=True)
class LiftStep:
    """One chain of a route: from one build to the next."""

    source: str
    target: str
    chain: ChainSource
    path: str | None  # the installed copy, or None while it is missing


@dataclass(frozen=True)
class TargetStatus:
    """Whether ``target`` can be reached from ``source`` with this library.

    ``state``: ``ready`` (every chain installed), ``missing`` (a chain is
    missing: the reference bootstrap needs installing or updating), ``same``
    (the file is already on it) or ``unavailable`` (no chain leads there)."""

    target: str
    state: str
    steps: tuple[LiftStep, ...] = ()

    @property
    def missing(self) -> tuple[ChainSource, ...]:
        return tuple(step.chain for step in self.steps if step.path is None)

    def to_dict(self) -> dict[str, object]:
        return {
            "build": BUILD_TAGS[self.target],
            "name": BUILD_NAMES[self.target],
            "state": self.state,
            "chains": [step.chain.name for step in self.steps],
            "missing": [chain.name for chain in self.missing],
        }


_ALIASES = {
    **dict.fromkeys(("36", "b36", "build36", "ncbi36", "hg18"), "hg18"),
    **dict.fromkeys(("37", "b37", "build37"), "hg19"),
    **dict.fromkeys(("38", "b38", "build38"), "hg38"),
    **dict.fromkeys(
        (
            "t2t",
            "chm13",
            "chm13v2",
            "chm13v2.0",
            "t2tchm13",
            "t2tchm13v2.0",
            "t2tv2",
            "t2tv2.0",
            "t2tv20",
            "hs1",
        ),
        "t2t",
    ),
}


def parse_build(text: str, flag: str) -> str:
    """A user's build name (36, 37, 38, GRCh38, hg19, t2t, CHM13, ...) as a build key.

    T2T means CHM13 v2.0, the only T2T build with chains; HG002 or PR1 are refused."""
    cleaned = text.strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    key = _ALIASES.get(cleaned)
    if key is None and (canonical := build_key(text)) in {"hg19", "hg38"}:
        key = canonical
    if key is None:
        raise UsageError(
            f"{flag} {text!r} is not a supported build; use 36, 37, 38 or t2t "
            "(T2T CHM13 v2.0)."
        )
    return key


def routes(source: str, target: str) -> list[tuple[tuple[str, str], ...]]:
    """Each way, as build pairs (one per chain), to lift source to target:
    the direct chain first, then through GRCh37, then through GRCh38."""
    found: list[tuple[tuple[str, str], ...]] = []
    if (source, target) in CHAINS:
        found.append(((source, target),))
    for hub in _HUBS:
        if (
            hub not in (source, target)
            and (source, hub) in CHAINS
            and (
                hub,
                target,
            )
            in CHAINS
        ):
            found.append(((source, hub), (hub, target)))
    return found


def chain_directories(reflib_dir: str | None, search: Sequence[str] = ()) -> list[str]:
    return [*search, *([reflib_dir] if reflib_dir else [])]


def target_status(
    source: str | None,
    target: str,
    directories: Sequence[str],
) -> TargetStatus:
    """How target can be reached from source (None: from any other build):
    the first route whose chains are all installed, else the first route."""
    if source == target:
        return TargetStatus(target, "same")
    sources = [source] if source else [b for b in BUILDS if b != target]
    first: TargetStatus | None = None
    for start in sources:
        for pairs in routes(start, target):
            steps = tuple(
                LiftStep(
                    a,
                    b,
                    CHAINS[(a, b)],
                    str(found)
                    if (found := installed_chain_copy(CHAINS[(a, b)], directories))
                    else None,
                )
                for a, b in pairs
            )
            if all(step.path for step in steps):
                return TargetStatus(target, "ready", steps)
            first = first or TargetStatus(target, "missing", steps)
    return first or TargetStatus(target, "unavailable")


@local_reads_only()
def all_target_statuses(
    source: str | None, directories: Sequence[str]
) -> list[TargetStatus]:
    return [target_status(source, target, directories) for target in BUILDS]


def missing_chains_message(status: TargetStatus, source: str) -> str:
    names = ", ".join(chain.name for chain in status.missing)
    return (
        f"Lifting {BUILD_NAMES[source]} to {BUILD_NAMES[status.target]} needs "
        f"liftOver chain(s) not in the reference library: {names}. "
        f"{MISSING_CHAIN_HINT}"
    )


def unavailable_message(source: str, target: str) -> str:
    return (
        f"No liftOver chain leads from {BUILD_NAMES[source]} to "
        f"{BUILD_NAMES[target]}, so this file can't be lifted there. Reachable "
        "pairs: NCBI36, GRCh37 and GRCh38 to and from each other, GRCh37 and "
        "GRCh38 to and from T2T CHM13 v2.0, and NCBI36 and T2T through GRCh37."
    )
