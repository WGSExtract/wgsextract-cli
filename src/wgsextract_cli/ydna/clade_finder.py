# SPDX-License-Identifier: GPL-3.0-or-later
"""Independent Clade Finder-style scoring on native Yleaf tree/evidence.

Score = all positives - all negatives on the root-to-terminal path. Counting
positives at the terminal alone favours whichever ancestor has the most known
SNPs: it placed HG002 (haplogroup J) at A0-T.
This follows the documented Clade Finder method, not YSEQ code or data;
it makes no parity claim with YSEQ's tool. See docs/lineage.md.
"""

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

from .yleaf_native.markers import Marker, Observation
from .yleaf_native.predict import Haplotypes, link_markers
from .yleaf_native.tree import Tree

CREDIT = (
    "Clade Finder-style scoring (independent implementation; formula documented here; "
    "not a parity claim with YSEQ's tool)"
)


@dataclass(frozen=True)
class BranchEvidence:
    haplogroup: str
    positives: int
    negatives: int


@dataclass(frozen=True)
class Candidate:
    haplogroup: str
    score: int
    derived_markers: list[str]
    path: list[BranchEvidence]
    conflicts: list[str]
    off_path_positives: list[str]
    child_evidence: list[BranchEvidence]
    stop_reason: str


def linked_evidence(
    tree: Tree, markers: Iterable[Marker], observations: Iterable[Observation]
) -> Haplotypes:
    """Evidence by clade, without any position the panel gives to several clades.

    Yleaf looks for recurrent positions among markers that match the observed
    allele, so one with a different derived allele per clade looks unique. With
    few calls that single match could decide the result.
    """
    clade_at: dict[int, str] = {}
    recurrent: set[int] = set()
    for marker in markers:
        if marker.haplogroup in tree.node_mapping and marker.haplogroup[-1] != "~":
            if clade_at.setdefault(marker.pos, marker.haplogroup) != marker.haplogroup:
                recurrent.add(marker.pos)
    return link_markers(
        (str(o.marker.pos), o.marker.name, o.marker.haplogroup, o.state)
        for o in observations
        if o.marker.pos not in recurrent and o.marker.haplogroup in tree.node_mapping
    )


class Lineages:
    """Root-to-clade paths through every parent a tree lists.

    ``Tree`` links a clade to one parent only. The FTDNA tree lists its major
    groups twice, under their real parent and under a backbone copy without
    markers (J-M304 under both IJ-P124 and CF), so that link alone can lose
    most of the path.
    """

    def __init__(self, tree: Tree) -> None:
        self._parents: dict[str, list[str]] = {}
        for node in tree.node_mapping.values():
            for child in node.children:
                self._parents.setdefault(child, []).append(node.name)
        self._levels: dict[str, int] = {}

    def _level(self, name: str) -> int:
        if name not in self._levels:
            parents = self._parents.get(name, [])
            self._levels[name] = 1 + max(map(self._level, parents), default=-1)
        return self._levels[name]

    def path(self, name: str) -> list[str]:
        found, pending = {name}, [name]
        while pending:
            for parent in self._parents.get(pending.pop(), []):
                if parent not in found:
                    found.add(parent)
                    pending.append(parent)
        return sorted(found, key=lambda item: (self._level(item), item))


def _best(candidates: list[Candidate]) -> list[Candidate]:
    maximum = max((candidate.score for candidate in candidates), default=0)
    return [candidate for candidate in candidates if candidate.score == maximum]


def rank(tree: Tree, evidence: Haplotypes) -> list[Candidate]:
    """Return every maximum-scoring positive terminal, in name order."""
    return _best(_score(tree, evidence))


def _score(tree: Tree, evidence: Haplotypes) -> list[Candidate]:
    """Score every positive terminal, in name order.

    A terminal needs a positive of its own, so missing calls, which contribute
    zero, never justify descending to an untested clade. Scores may be negative.
    Child evidence describes the immediate children, not a separate basal check.
    """

    def branch(name: str) -> BranchEvidence:
        calls = evidence.get(name)
        return BranchEvidence(
            name, calls.nr_derived if calls else 0, calls.nr_ancestral if calls else 0
        )

    lineages = Lineages(tree)
    candidates: list[Candidate] = []
    for name in sorted(evidence):
        if evidence[name].nr_derived == 0:
            continue
        node = tree.get(name)
        path = [branch(item) for item in lineages.path(name)]
        children = [branch(child) for child in sorted(node.children)]
        if not children:
            reason = "no_children_in_tree"
        elif all(child.negatives and not child.positives for child in children):
            reason = "all_children_negative"
        elif not any(child.positives or child.negatives for child in children):
            reason = "no_tested_children"
        else:
            reason = "partial_or_conflicting_child_evidence"
        path_names = {item.haplogroup for item in path}
        candidates.append(
            Candidate(
                name,
                sum(item.positives - item.negatives for item in path),
                sorted(evidence[name].get_derived_markers()),
                path,
                [item.haplogroup for item in path if item.negatives],
                sorted(
                    hg
                    for hg, calls in evidence.items()
                    if calls.nr_derived and hg not in path_names
                ),
                children,
                reason,
            )
        )
    return candidates


def _common_ancestor(candidates: list[Candidate]) -> str:
    """The deepest clade every candidate belongs to; a candidate if ties nest."""
    paths = [[item.haplogroup for item in c.path] for c in candidates]
    return [name for name in paths[0] if all(name in path for path in paths)][-1]


def _alternatives(
    scored: list[Candidate], candidates: list[Candidate]
) -> list[dict[str, Any]]:
    """The best score off every candidate's line of descent: how close another
    branch comes, whether through recurrent SNPs, errors or a mixed sample."""
    names = {item.haplogroup for item in candidates}
    related = {branch.haplogroup for item in candidates for branch in item.path}
    others = [
        item
        for item in scored
        if item.haplogroup not in related
        and not any(branch.haplogroup in names for branch in item.path)
    ]
    return [{"haplogroup": c.haplogroup, "score": c.score} for c in _best(others)]


def prediction(tree: Tree, evidence: Haplotypes) -> dict[str, Any]:
    scored = _score(tree, evidence)
    candidates = _best(scored)
    return {
        "haplogroup": candidates[0].haplogroup if len(candidates) == 1 else "NA",
        "status": "called"
        if len(candidates) == 1
        else "tie"
        if candidates
        else "no_positive_evidence",
        "score": candidates[0].score if candidates else None,
        "common_ancestor": _common_ancestor(candidates) if candidates else None,
        "candidates": [asdict(candidate) for candidate in candidates],
        "alternatives": _alternatives(scored, candidates),
    }


def agreement(tree: Tree, yleaf: str, result: dict[str, Any]) -> dict[str, Any]:
    """How ``prediction`` relates to Yleaf's call on the same tree and evidence.

    ``compatible`` means every candidate lies on Yleaf's line of descent, above
    or below its call; ``mixed`` means only some tied candidates do.
    """
    relations: list[dict[str, str]] = []
    if yleaf in tree.node_mapping:
        lineages = Lineages(tree)
        above = lineages.path(yleaf)
        for candidate in result["candidates"]:
            name = candidate["haplogroup"]
            relation = (
                "same"
                if name == yleaf
                else "ancestor"
                if name in above
                else "descendant"
                if yleaf in lineages.path(name)
                else "other_branch"
            )
            relations.append({"haplogroup": name, "relation": relation})
    found = [item["relation"] for item in relations]
    other = found.count("other_branch")
    if not found:
        status = "not_compared"
    elif found == ["same"]:
        status = "agree"
    elif not other:
        status = "compatible"
    else:
        status = "disagree" if other == len(found) else "mixed"
    return {"status": status, "yleaf": yleaf, "clade_finder": relations}
