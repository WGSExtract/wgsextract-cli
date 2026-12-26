# SPDX-License-Identifier: GPL-3.0-or-later
"""Independent Clade Finder-style scoring on native Yleaf tree/evidence.

Score = all positives - all negatives on the root-to-terminal path. Counting
positives at the terminal alone favours whichever ancestor has the most known
SNPs: it placed HG002 (haplogroup J) at A0-T.
This follows the documented Clade Finder method, not YSEQ code or data;
it makes no parity claim with YSEQ's tool. See docs/lineage.md.
"""

from dataclasses import asdict, dataclass
from typing import Any

from .yleaf_native.predict import Haplotypes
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


def rank(tree: Tree, evidence: Haplotypes) -> list[Candidate]:
    """Return every maximum-scoring positive terminal, in name order.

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
    if not candidates:
        return []
    maximum = max(candidate.score for candidate in candidates)
    return [candidate for candidate in candidates if candidate.score == maximum]


def _common_ancestor(candidates: list[Candidate]) -> str:
    """The deepest clade every candidate belongs to; a candidate if ties nest."""
    paths = [[item.haplogroup for item in c.path] for c in candidates]
    return [name for name in paths[0] if all(name in path for path in paths)][-1]


def prediction(tree: Tree, evidence: Haplotypes) -> dict[str, Any]:
    candidates = rank(tree, evidence)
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
    }
