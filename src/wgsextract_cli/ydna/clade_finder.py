# SPDX-License-Identifier: GPL-3.0-or-later
"""Independent Clade Finder-style scoring on native Yleaf tree/evidence.

Score = terminal positives - all negatives on the root-to-terminal path.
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


def rank(tree: Tree, evidence: Haplotypes) -> list[Candidate]:
    """Return every maximum-scoring positive terminal, in name order.

    Ancestor positives do not contribute. Missing calls contribute zero and
    never justify descending to an untested clade. Scores may be negative.
    Child evidence describes the immediate children, not a separate basal check.
    """

    def branch(name: str) -> BranchEvidence:
        calls = evidence.get(name)
        return BranchEvidence(
            name, calls.nr_derived if calls else 0, calls.nr_ancestral if calls else 0
        )

    candidates: list[Candidate] = []
    for name in sorted(evidence):
        if evidence[name].nr_derived == 0:
            continue
        node = tree.get(name)
        path = [branch(parent.name) for parent in reversed(list(node.ancestors()))]
        path.append(branch(name))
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
                evidence[name].nr_derived - sum(item.negatives for item in path),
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
        "candidates": [asdict(candidate) for candidate in candidates],
    }
